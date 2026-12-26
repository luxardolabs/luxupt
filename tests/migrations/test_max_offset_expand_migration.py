"""`c2e8f4a6b013` gives `fetch_settings.max_offset_seconds` a default and changes nothing else.

The build that is running while a deploy migrates still reads the column, and the new build inserts
its settings row without it.
"""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from tests.migrations.test_capture_totals_migration import _config
from tests.migrations.test_column_migrations_rerun import _stopped_at

BEFORE = "d3f7a1b8c5e2"
AFTER = "c2e8f4a6b013"
COLUMN = "max_offset_seconds"


def _read(db_file: Path) -> tuple[dict[str, tuple[object, ...]], list[sqlite3.Row]]:
    """Each column's (place, type, not null, default, key), and the stored rows."""
    with closing(sqlite3.connect(db_file)) as conn:
        info = conn.execute("PRAGMA table_info(fetch_settings)").fetchall()
        rows = conn.execute("SELECT * FROM fetch_settings").fetchall()
    return {row[1]: (row[0], *row[2:]) for row in info}, rows


def _insert_without_the_column(db_file: Path) -> int:
    """A second row holding every column the new build's insert names."""
    columns = [name for name in _read(db_file)[0] if name not in (COLUMN, "id")]
    names = ", ".join(columns)
    with closing(sqlite3.connect(db_file)) as conn, conn:
        conn.execute(
            f"INSERT INTO fetch_settings (id, {names}) SELECT 2, {names} FROM fetch_settings"
        )
        row = conn.execute(f"SELECT {COLUMN} FROM fetch_settings WHERE id = 2")
        return int(row.fetchone()[0])


@pytest.fixture
def stored(tmp_path: Path) -> tuple[Config, Path]:
    """A database at the revision before, with settings that are not the defaults."""
    db_file = tmp_path / "timelapse.db"
    cfg = _config(db_file)
    command.upgrade(cfg, BEFORE)
    with closing(sqlite3.connect(db_file)) as conn, conn:
        given: dict[str, object] = {
            "id": 1,
            "min_offset_seconds": 3,
            COLUMN: 40,
            "api_key": "kept-key",
            "intervals": "[60]",
        }
        for _, name, kind, required, default, _key in conn.execute(
            "PRAGMA table_info(fetch_settings)"
        ).fetchall():
            if required and default is None:
                given.setdefault(name, 1 if kind != "DATETIME" else "2026-12-26")
        conn.execute(
            f"INSERT INTO fetch_settings ({', '.join(given)}) "
            f"VALUES ({', '.join('?' * len(given))})",
            tuple(given.values()),
        )
    return cfg, db_file


def test_only_the_default_changes_and_an_insert_may_leave_the_column_out(
    stored: tuple[Config, Path],
) -> None:
    cfg, db_file = stored
    columns, rows = _read(db_file)
    with pytest.raises(sqlite3.IntegrityError, match=COLUMN):
        _insert_without_the_column(db_file)

    command.upgrade(cfg, AFTER)

    place, kind, required, _, key = columns[COLUMN]
    changed = {**columns, COLUMN: (place, kind, required, "15", key)}
    assert _read(db_file) == (changed, rows)
    assert _insert_without_the_column(db_file) == 15

    with closing(sqlite3.connect(db_file)) as conn, conn:
        conn.execute("DELETE FROM fetch_settings WHERE id = 2")
    command.downgrade(cfg, BEFORE)
    assert _read(db_file) == (columns, rows)


@pytest.mark.parametrize("statement", ["INSERT INTO _alembic", "\nDROP TABLE", "ALTER"])
def test_a_run_that_stops_halfway_keeps_the_settings_and_can_run_again(
    stored: tuple[Config, Path], statement: str
) -> None:
    cfg, db_file = stored
    before = _read(db_file)

    with _stopped_at(statement):
        command.upgrade(cfg, AFTER)
    assert _read(db_file) == before

    command.upgrade(cfg, AFTER)
    columns, rows = _read(db_file)
    assert rows == before[1]
    assert columns[COLUMN][3] == "15"
