"""Database backup service for periodic SQLite backups."""

import asyncio
import logging
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from app.crud.backup_settings_crud import backup_settings_crud
from app.db.database import DATABASE_PATH, OUTPUT_DIR, get_db_context
from app.models.enum_model import JobStatus
from app.schemas.backup_run_schema import BackupRunRead

logger = logging.getLogger(__name__)

# How often the backup settings are looked at, and how soon a failed backup is tried again.
CHECK_SECONDS = 60
RETRY_SECONDS = 600

# The copy while it is being written, and what it is called once it is complete.
PARTIAL_NAME = "timelapse.partial"
_BACKUP_NAME = re.compile(r"timelapse_\d{8}_\d{6}\.db")

_OUTSIDE = (
    "The backup folder is outside the output folder, so nothing was written. "
    "Set another folder in the settings below."
)
_NOT_WRITTEN = (
    "The backup could not be written. Check that the output folder has free space and that "
    "LuxUPT may write to it. The container's log has the details."
)


class BackupRuns:
    """The process's one backup at a time: the schedule and the button share it."""

    task: asyncio.Task[Path | None] | None = None
    latest: BackupRunRead | None = None


backup_runs = BackupRuns()


def _inside_output_dir(backup_dir: str) -> Path | None:
    """The backup folder under OUTPUT_DIR, or None when the setting points anywhere else.

    A backup is a full copy of the database, credentials included, so it is never written (or
    pruned) outside the output directory, whatever the stored setting says.
    """
    base = OUTPUT_DIR.resolve()
    backup_path = (base / backup_dir).resolve()
    if not backup_path.is_relative_to(base):
        logger.error(
            "Backup directory is outside the output directory; no backup written",
            extra={"backup_dir": backup_dir},
        )
        return None
    return backup_path


class BackupCoreService:
    """Service for periodic database backups with retention management."""

    def __init__(self) -> None:
        self.running = False
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start the backup service loop."""
        self.running = True
        logger.info("BackupCoreService started")

        clock = asyncio.get_running_loop().time
        last: float | None = None
        failed = False
        while self.running:
            try:
                # Read at every check, so a save counts at once and not after the old interval
                async with get_db_context(read_only=True) as session:
                    settings = await backup_settings_crud.get_settings(session)

                # A failure (a network disk away for a moment, a full one) is tried again soon
                wait = (
                    min(settings.interval, RETRY_SECONDS)
                    if failed
                    else settings.interval
                )
                if settings.enabled and (last is None or clock() - last >= wait):
                    last = clock()
                    failed = await self.backup_now() is None

                await asyncio.sleep(CHECK_SECONDS)

            except asyncio.CancelledError:
                logger.info("BackupCoreService cancelled")
                break
            except Exception as e:
                logger.exception(
                    "BackupCoreService error", extra={"error_type": type(e).__name__}
                )
                # Wait before retrying on error
                await asyncio.sleep(CHECK_SECONDS)

    async def stop(self) -> None:
        """Stop the backup service."""
        self.running = False
        if self._task and not self._task.done():
            self._task.cancel()
        logger.info("BackupCoreService stopped")

    async def _run(self) -> Path | None:
        """Make one backup and prune, and keep how it ended for `latest_backup`."""
        run = BackupRunRead(status=JobStatus.FAILED, problem=_NOT_WRITTEN)
        backup_file = None
        try:
            async with get_db_context(read_only=True) as session:
                settings = await backup_settings_crud.get_settings(session)
            folder = _inside_output_dir(settings.backup_dir)
            if folder is None:
                run = BackupRunRead(status=JobStatus.FAILED, problem=_OUTSIDE)
                return None
            backup_file, size = await asyncio.to_thread(self._write_backup_sync, folder)
            run = BackupRunRead(
                status=JobStatus.COMPLETED,
                file=str(backup_file.relative_to(OUTPUT_DIR.resolve())),
                size=size,
            )
            logger.info(
                "Database backup created",
                extra={
                    "path": str(backup_file),
                    "size_mb": round(size / 1024 / 1024, 2),
                },
            )
            await self._prune_to_setting(backup_file)
        except Exception as e:
            logger.exception(
                "Database backup failed", extra={"error_type": type(e).__name__}
            )
        finally:
            backup_runs.latest = run
        return backup_file

    def _write_backup_sync(self, folder: Path) -> tuple[Path, int]:
        """Copy the database into `folder` with SQLite's backup API: (the file, its size).

        The copy is written under another name and renamed once it is complete, so a file with a
        backup's name is always a whole backup, even when the process is killed half way.
        """
        folder.mkdir(parents=True, exist_ok=True)
        partial = folder / PARTIAL_NAME
        # Filename/identifier stamp -- machine output, not display: filesystem-safe, sortable,
        # and kept on the line that names the extension so it reads as the filename it is
        # (fw.strftime_is_display_only explicitly exempts this shape).
        backup_file = folder / f"timelapse_{datetime.now(UTC):%Y%m%d_%H%M%S}.db"
        # What a killed process left: SQLite would replay an old journal onto the new copy.
        self._remove_partial(partial)
        try:
            self._backup_sync(DATABASE_PATH, partial)
            size = partial.stat().st_size
            partial.replace(backup_file)
        except BaseException:
            self._remove_partial(partial)
            raise
        return backup_file, size

    def _remove_partial(self, partial: Path) -> None:
        for name in (partial.name, f"{partial.name}-journal"):
            partial.with_name(name).unlink(missing_ok=True)

    def _backup_sync(self, source_path: Path, dest_path: Path) -> None:
        """Synchronous SQLite backup using the backup API."""
        # mode=rw: a database that is not there is an error, never an empty one to copy.
        source_uri = f"{source_path.resolve().as_uri()}?mode=rw"
        with (
            closing(sqlite3.connect(source_uri, uri=True)) as source,
            closing(sqlite3.connect(dest_path)) as dest,
        ):
            source.backup(dest)

    def _prune_backups_sync(self, made: Path, retention: int) -> None:
        """Keep `made` and the newest of the others, by the time in their names: `retention` in all.

        `made` stays whatever the names say: after the clock was set back, older ones look newer.
        A file with any other name is not a backup of ours, and stays.
        """
        others = sorted(
            (
                p
                for p in made.parent.iterdir()
                if p != made and _BACKUP_NAME.fullmatch(p.name)
            ),
            reverse=True,
        )

        for backup_file in others[max(retention - 1, 0) :]:
            try:
                backup_file.unlink()
                logger.info("Deleted old backup", extra={"path": str(backup_file)})
            except Exception as e:
                logger.warning(
                    "Failed to delete backup",
                    extra={"path": str(backup_file), "error_type": type(e).__name__},
                    exc_info=True,
                )

    async def _prune_to_setting(self, made: Path) -> None:
        """Delete the backups beside `made` beyond the number to keep, as it is stored now.

        A backup takes a while, and a save meanwhile that keeps more must not lose the older ones.
        With the schedule off nothing is deleted, and a number saved with another folder says
        nothing about this one. The new backup is good either way, so a failure
        here is only logged.
        """
        try:
            async with get_db_context(read_only=True) as session:
                settings = await backup_settings_crud.get_settings(session)
            if (
                settings.enabled
                and _inside_output_dir(settings.backup_dir) == made.parent
            ):
                await asyncio.to_thread(
                    self._prune_backups_sync, made, settings.retention
                )
        except Exception as e:
            logger.exception(
                "Could not delete old backups", extra={"error_type": type(e).__name__}
            )

    def start_backup(self) -> BackupRunRead:
        """Start a backup, unless one is already running, and return at once."""
        self._current_run()
        return BackupRunRead(status=JobStatus.RUNNING)

    def latest_backup(self) -> BackupRunRead | None:
        """The backup running now, else how the latest one of this process ended, if any did."""
        if backup_runs.task is not None and not backup_runs.task.done():
            return BackupRunRead(status=JobStatus.RUNNING)
        return backup_runs.latest

    async def backup_now(self) -> Path | None:
        """Make a backup and wait for it, joining the one that is already running.

        Returns the backup path on success, None on failure.
        """
        # shield: the caller may be cancelled, and another may be waiting for the same backup.
        return await asyncio.shield(self._current_run())

    def _current_run(self) -> asyncio.Task[Path | None]:
        """The backup running now, or a new one. Two never write at once: every start is here."""
        if backup_runs.task is None or backup_runs.task.done():
            backup_runs.task = asyncio.create_task(self._run(), name="database-backup")
        return backup_runs.task
