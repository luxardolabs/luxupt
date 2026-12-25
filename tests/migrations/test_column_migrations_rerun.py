"""A column migration that stopped before its revision was recorded can be run again.

SQLite commits each ALTER on its own. A container killed, or a lock taken, between the ALTER and the
revision's record leaves the column changed and the revision as it was.
"""

import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import event
from sqlalchemy.engine import Engine

from tests.migrations.test_capture_totals_migration import _config

START = "e1b6d4f7a902"
BEFORE_DROP = "b6e3a9d05f72"
END = "a7c1e5d92b48"
RECORD = "UPDATE alembic_version"
# Between START and END: 11 columns change, and 4 revisions are recorded
STOPS = [("ALTER TABLE", n) for n in range(11)] + [(RECORD, n) for n in range(4)]


class _StoppedError(Exception):
    """The container was killed here."""


@contextmanager
def _stopped_at(prefix: str, skip: int = 0) -> Iterator[None]:
    """Stop as the statement after `skip` others that start with `prefix` is about to run."""
    seen = 0

    def stop(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        nonlocal seen
        if statement.startswith(prefix):
            seen += 1
            if seen > skip:
                raise _StoppedError

    event.listen(Engine, "before_cursor_execute", stop)
    try:
        with pytest.raises(_StoppedError):
            yield
    finally:
        event.remove(Engine, "before_cursor_execute", stop)


def _state(db_file: Path) -> tuple[object, ...]:
    """The revision, every object's SQL, the columns in order, and the stored cameras."""
    with closing(sqlite3.connect(db_file)) as conn:
        return tuple(
            conn.execute(statement).fetchall()
            for statement in (
                "SELECT version_num FROM alembic_version",
                "SELECT type, name, sql FROM sqlite_master ORDER BY type, name",
                "PRAGMA table_info(cameras)",
                "PRAGMA table_info(fetch_settings)",
                "SELECT * FROM cameras",
            )
        )


def _columns(db_file: Path) -> set[str]:
    with closing(sqlite3.connect(db_file)) as conn:
        return {row[1] for row in conn.execute("PRAGMA table_info(cameras)")}


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Databases holding one camera, never stopped: at START, taken to END, and brought back."""
    folder = tmp_path_factory.mktemp("built")
    paths = {name: folder / f"{name}.db" for name in ("start", "end", "back")}
    command.upgrade(_config(paths["start"]), START)
    with closing(sqlite3.connect(paths["start"])) as conn, conn:
        needed = {
            row[1]: "1"
            for row in conn.execute("PRAGMA table_info(cameras)")
            if row[3] and row[4] is None and not row[5]
        }
        conn.execute(
            f"INSERT INTO cameras ({', '.join(needed)}) "
            f"VALUES ({', '.join('?' * len(needed))})",
            list(needed.values()),
        )
    shutil.copy(paths["start"], paths["end"])
    command.upgrade(_config(paths["end"]), END)
    shutil.copy(paths["end"], paths["back"])
    command.downgrade(_config(paths["back"]), START)
    return paths


@pytest.mark.parametrize(("statement", "skip"), STOPS)
def test_an_upgrade_stopped_anywhere_runs_again(
    tmp_path: Path, built: dict[str, Path], statement: str, skip: int
) -> None:
    db_file = Path(shutil.copy(built["start"], tmp_path / "stopped.db"))

    with _stopped_at(statement, skip):
        command.upgrade(_config(db_file), END)
    assert _state(db_file) != _state(built["end"])
    command.upgrade(_config(db_file), END)

    assert _state(db_file) == _state(built["end"])


@pytest.mark.parametrize(("statement", "skip"), STOPS)
def test_a_downgrade_stopped_anywhere_runs_again(
    tmp_path: Path, built: dict[str, Path], statement: str, skip: int
) -> None:
    db_file = Path(shutil.copy(built["end"], tmp_path / "stopped.db"))

    with _stopped_at(statement, skip):
        command.downgrade(_config(db_file), START)
    assert _state(db_file) != _state(built["back"])
    command.downgrade(_config(db_file), START)

    assert _state(db_file) == _state(built["back"])


@pytest.mark.parametrize("target", [BEFORE_DROP, START])
def test_a_rollback_after_a_stopped_upgrade_works_once_that_is_finished(
    tmp_path: Path, built: dict[str, Path], target: str
) -> None:
    """Finish the upgrade, then downgrade: every older version still names the column."""
    db_file = Path(shutil.copy(built["start"], tmp_path / "timelapse.db"))
    cfg = _config(db_file)
    command.upgrade(cfg, BEFORE_DROP)
    with _stopped_at(RECORD):
        command.upgrade(cfg, END)
    assert "last_capture_at" not in _columns(db_file)

    command.upgrade(cfg, END)
    command.downgrade(cfg, target)

    assert "last_capture_at" in _columns(db_file)
