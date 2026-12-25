"""`b6e3a9d05f72` down and up on a database with captures, totals and triggers."""

import sqlite3
from contextlib import closing
from pathlib import Path

from alembic import command

from tests.migrations.test_capture_totals_migration import _config, _objects


def test_down_and_up_keep_captures_totals_and_triggers(tmp_path: Path) -> None:
    db_file = tmp_path / "t.db"
    cfg = _config(db_file)
    command.upgrade(cfg, "b6e3a9d05f72")
    insert = (
        "INSERT INTO captures (camera_id, camera_safe_name, timestamp, capture_datetime, "
        "capture_date, interval, status, file_size) "
        "VALUES ('c', 'n', ?, '2026-03-01 12:00:00', '2026-03-01', 60, 'success', 1)"
    )
    with closing(sqlite3.connect(db_file)) as conn, conn:
        conn.executemany(insert, [(n,) for n in range(1, 501)])
        before = _objects(conn)
    command.downgrade(cfg, "f4b8d2a6c913")
    command.upgrade(cfg, "head")
    with closing(sqlite3.connect(db_file)) as conn, conn:
        assert _objects(conn) == before
        conn.execute(insert, (501,))
        assert conn.execute("SELECT SUM(captures) FROM capture_totals").fetchone() == (
            501,
        )
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
