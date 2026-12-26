"""Put a backup in the database's place, with LuxUPT stopped.

The backup is copied and checked beside the database first, so a restore that fails for any reason
leaves the database as it was. The database it replaces is kept.
"""

import fcntl
import logging
import shutil
import signal
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from app.db.database import is_a_known_revision

logger = logging.getLogger(__name__)

COPY_NAME = "timelapse.db.restoring"
_ENDED = "LuxUPT was restored from a backup made while this job was waiting or running"


class RestoreRefusedError(Exception):
    """The restore did not happen, and the database is as it was. The text says why."""


@contextmanager
def _luxupt_stopped(lock_path: Path) -> Iterator[None]:
    """Hold the lock a running LuxUPT holds, or refuse: it would go on writing the old file."""
    with lock_path.open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            raise RestoreRefusedError("LuxUPT is running. Stop it first") from e
        except OSError as e:
            logger.warning(
                "This disk has no file locks, so make sure LuxUPT is stopped",
                extra={"error_type": type(e).__name__},
            )
        yield


def _open_backup(backup: Path) -> sqlite3.Connection:
    """The backup, for reading only. A file with no log beside it is whole by itself, and is read
    without making one, so its folder may be read-only."""
    log = backup.with_name(f"{backup.name}-wal")
    whole = not log.exists() or log.stat().st_size == 0
    mode = "immutable=1" if whole else "mode=ro"
    return sqlite3.connect(f"{backup.resolve().as_uri()}?{mode}", uri=True)


def _check(source: sqlite3.Connection) -> None:
    """Refuse a file that is damaged, is not LuxUPT's, or is from a newer LuxUPT."""
    if source.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise RestoreRefusedError("The backup is damaged")
    names = {row[0] for row in source.execute("SELECT name FROM sqlite_master")}
    if not {"alembic_version", "jobs", "captures", "timelapses"} <= names:
        raise RestoreRefusedError("That file is not a LuxUPT database")
    row = source.execute("SELECT version_num FROM alembic_version").fetchone()
    if row is None or not is_a_known_revision(row[0]):
        raise RestoreRefusedError(
            "The backup was made by a newer LuxUPT. Restore it with that version"
        )


def _end_live_jobs(copy: sqlite3.Connection) -> None:
    """End the jobs the backup shows as live. They ended long since, and one that LuxUPT found
    live at its start would have the video it finished removed as a leftover."""
    copy.execute(
        "UPDATE jobs SET status = 'failed', error = ?, pid = NULL, "
        "completed_at = strftime('%Y-%m-%d %H:%M:%f000', 'now') "
        "WHERE status IN ('pending', 'running')",
        (_ENDED,),
    )
    copy.commit()


def _files_of(database: Path) -> list[Path]:
    """The database file and what SQLite keeps beside it, the file itself last."""
    return [
        database.with_name(f"{database.name}{end}")
        for end in ("-wal", "-shm", "-journal", "")
    ]


def _fold_in_the_log(database: Path) -> None:
    """Have the whole database in its one file. A damaged one is kept with its log."""
    try:
        with closing(sqlite3.connect(database)) as live:
            live.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.DatabaseError as e:
        logger.warning(
            "The present database is damaged; it is kept all the same",
            extra={"error_type": type(e).__name__},
        )


def restore_database(backup: Path, database: Path, lock_path: Path) -> Path | None:
    """Replace `database` with a copy of `backup`. Returns where the replaced one is kept.

    Ctrl-C is ignored once the files are being moved; the caller puts its own handler back.
    """
    if not backup.is_file():
        raise RestoreRefusedError(f"There is no file {backup}")
    if database.exists() and backup.samefile(database):
        raise RestoreRefusedError("That is the database itself, not a backup")
    try:
        with _luxupt_stopped(lock_path):
            return _replace(database, backup)
    except sqlite3.DatabaseError as e:
        raise RestoreRefusedError(f"The backup could not be copied: {e}") from e
    except OSError as e:
        raise RestoreRefusedError(
            f"The files could not be written: {e.strerror or type(e).__name__}"
        ) from e


def _swap(copy_path: Path, database: Path) -> Path | None:
    """Move the database and all SQLite keeps beside it away, and the copy into its place.

    A log is moved also when its database is gone: SQLite would read it into the copy. When a
    move fails, those before it are undone.
    """
    kept = database.with_name(
        f"timelapse_replaced_{datetime.now(UTC):%Y%m%d_%H%M%S_%f}.db"
    )
    moved: list[tuple[Path, Path]] = []
    try:
        for old, new in zip(_files_of(database), _files_of(kept), strict=True):
            if old.exists():
                old.rename(new)
                moved.append((old, new))
        copy_path.rename(database)
    except OSError:
        for old, new in reversed(moved):
            new.rename(old)
        raise
    return kept if kept.exists() else None


def _replace(database: Path, backup: Path) -> Path | None:
    copy_path = database.with_name(COPY_NAME)
    try:
        for path in _files_of(copy_path):
            path.unlink(missing_ok=True)
        with (
            closing(_open_backup(backup)) as source,
            closing(sqlite3.connect(copy_path)) as copy,
        ):
            _check(source)
            source.backup(copy)
            copy.execute("PRAGMA journal_mode = DELETE")
            _end_live_jobs(copy)
        if database.exists():
            shutil.copymode(database, copy_path)
            _fold_in_the_log(database)
        # From here the restore is finished, whatever is pressed: stopped halfway, it would leave
        # no database, and stopped just after, it would be said not to have happened
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        return _swap(copy_path, database)
    finally:
        for path in _files_of(copy_path):
            path.unlink(missing_ok=True)
