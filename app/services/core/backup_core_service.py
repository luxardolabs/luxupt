"""Database backup service for periodic SQLite backups."""

import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from app.crud.backup_settings_crud import backup_settings_crud
from app.db.database import DATABASE_PATH, OUTPUT_DIR, get_db_context
from app.utils import async_fs

logger = logging.getLogger(__name__)

# How often the backup settings are looked at.
CHECK_SECONDS = 60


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
        logger.info("BackupCoreService initialized")

    async def start(self) -> None:
        """Start the backup service loop."""
        self.running = True
        logger.info("BackupCoreService started")

        clock = asyncio.get_running_loop().time
        last: float | None = None
        while self.running:
            try:
                # Read at every check, so a save counts at once and not after the old interval
                async with get_db_context(read_only=True) as session:
                    settings = await backup_settings_crud.get_settings(session)

                if settings.enabled and (
                    last is None or clock() - last >= settings.interval
                ):
                    started = clock()
                    made = await self._create_backup(settings.backup_dir)
                    # A folder that could not be reached raises above, and is tried again soon
                    last = started
                    if made:
                        await self._prune_to_setting(settings.backup_dir)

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

    async def _create_backup(self, backup_dir: str) -> Path | None:
        """Create a database backup using SQLite's backup API.

        Returns the backup path on success, None on failure.
        """
        backup_path = _inside_output_dir(backup_dir)
        if backup_path is None:
            return None
        await async_fs.path_mkdir(backup_path, parents=True, exist_ok=True)

        # Filename/identifier stamp -- machine output, not display: filesystem-safe, sortable,
        # and kept on the line that names the extension so it reads as the filename it is
        # (fw.strftime_is_display_only explicitly exempts this shape).
        backup_file = backup_path / f"timelapse_{datetime.now(UTC):%Y%m%d_%H%M%S}.db"

        try:
            # Use SQLite's backup API (hot backup, works while DB is in use)
            # Run in thread pool to not block event loop
            await asyncio.to_thread(
                self._backup_sync, str(DATABASE_PATH), str(backup_file)
            )

            # Get file size for logging
            stat_result = await async_fs.path_stat(backup_file)
            file_size = stat_result.st_size
            file_size_mb = round(file_size / 1024 / 1024, 2)

            logger.info(
                "Database backup created",
                extra={"path": str(backup_file), "size_mb": file_size_mb},
            )
            return backup_file

        except Exception as e:
            logger.exception(
                "Database backup failed", extra={"error_type": type(e).__name__}
            )
            return None

    def _backup_sync(self, source_path: str, dest_path: str) -> None:
        """Synchronous SQLite backup using the backup API."""
        # Under another name until it is whole: a part of one would count as a backup to keep
        part = Path(f"{dest_path}.part")
        for left in part.parent.glob("timelapse_*.db.part*"):
            left.unlink(missing_ok=True)  # by a backup that was killed
        try:
            with (
                closing(sqlite3.connect(source_path)) as source,
                closing(sqlite3.connect(part)) as dest,
            ):
                source.backup(dest)
            part.replace(dest_path)
        finally:
            part.unlink(missing_ok=True)

    def _prune_backups_sync(self, backup_dir: str, retention: int) -> None:
        """Synchronous prune logic — runs in thread pool."""
        backup_path = _inside_output_dir(backup_dir)
        if backup_path is None or not backup_path.exists():
            return

        backups = sorted(
            backup_path.glob("timelapse_*.db"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )

        for backup_file in backups[retention:]:
            try:
                backup_file.unlink()
                logger.info("Deleted old backup", extra={"path": str(backup_file)})
            except Exception as e:
                logger.warning(
                    "Failed to delete backup",
                    extra={"path": str(backup_file), "error_type": type(e).__name__},
                    exc_info=True,
                )

    async def _prune_to_setting(self, backup_dir: str) -> None:
        """Delete the backups beyond the number to keep, as it is stored now.

        A backup takes a while, and a save meanwhile that keeps more must not lose the older ones.
        One that names another folder says nothing about this one.
        """
        async with get_db_context(read_only=True) as session:
            settings = await backup_settings_crud.get_settings(session)
        if settings.enabled and settings.backup_dir == backup_dir:
            await self._prune_backups(backup_dir, settings.retention)

    async def _prune_backups(self, backup_dir: str, retention: int) -> None:
        """Delete old backups beyond retention limit."""
        await asyncio.to_thread(self._prune_backups_sync, backup_dir, retention)

    async def backup_now(self) -> Path | None:
        """Trigger an immediate backup (for manual/API use).

        Returns the backup path on success, None on failure.
        """
        async with get_db_context(read_only=True) as session:
            settings = await backup_settings_crud.get_settings(session)

        backup_path = await self._create_backup(settings.backup_dir)

        if backup_path:
            await self._prune_to_setting(settings.backup_dir)

        return backup_path
