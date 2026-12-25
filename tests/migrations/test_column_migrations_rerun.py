"""A column migration that stopped before its revision was recorded can be run again.

SQLite commits each ALTER on its own. A container killed, or a lock taken, between the ALTER and the
revision's record leaves the column changed and the revision as it was.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import event
from sqlalchemy.engine import Engine

from tests.migrations.test_capture_totals_migration import _config

STEPS = [
    ("c9e2f7a4b6d1", "f4b8d2a6c913"),
    ("f4b8d2a6c913", "b6e3a9d05f72"),
    ("b6e3a9d05f72", "a7c1e5d92b48"),
]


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


def _state(db_file: Path) -> tuple[str, dict[str, list[tuple[object, ...]]]]:
    """The recorded revision, and each column's type, NOT NULL and default."""
    with closing(sqlite3.connect(db_file)) as conn:
        revision = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        return str(revision[0]), {
            table: sorted(
                row[1:5] for row in conn.execute(f"PRAGMA table_info({table})")
            )
            for table in ("cameras", "fetch_settings")
        }


@pytest.mark.parametrize(("before", "after"), STEPS)
@pytest.mark.parametrize("statement", ["UPDATE alembic_version", "ALTER TABLE"])
def test_a_stopped_upgrade_and_downgrade_run_again(
    tmp_path: Path, before: str, after: str, statement: str
) -> None:
    clean = tmp_path / "clean.db"
    command.upgrade(_config(clean), before)
    old = _state(clean)
    command.upgrade(_config(clean), after)
    new = _state(clean)
    db_file = tmp_path / "stopped.db"
    cfg = _config(db_file)
    command.upgrade(cfg, before)

    with _stopped_at(statement):
        command.upgrade(cfg, after)
    assert _state(db_file)[0] == before
    command.upgrade(cfg, after)
    assert _state(db_file) == new

    with _stopped_at(statement):
        command.downgrade(cfg, before)
    assert _state(db_file)[0] == after
    command.downgrade(cfg, before)
    assert _state(db_file) == old


def test_an_upgrade_stopped_halfway_through_its_columns_runs_again(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "timelapse.db"
    cfg = _config(db_file)
    command.upgrade(cfg, "f4b8d2a6c913")

    with _stopped_at("ALTER TABLE", 3):
        command.upgrade(cfg, "b6e3a9d05f72")
    command.upgrade(cfg, "b6e3a9d05f72")

    names = [column[0] for column in _state(db_file)[1]["cameras"]]
    assert {"capture_times", "capture_start", "minutes_after_sunset"} <= set(names)
