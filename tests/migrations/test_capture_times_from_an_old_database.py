"""Round three: a populated database from the oldest supported revision, up, down and up."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from alembic import command

from tests.migrations.test_capture_totals_migration import _config

BASELINE = "a2d380f58938"
VALUES = {
    "camera_id": "cam",
    "name": "Cam",
    "safe_name": "cam",
    "camera_safe_name": "cam",
    "enabled_intervals": "[60, 300]",
    "intervals": "[60, 300]",
    "capture_method": "rtsp",
    "default_capture_method": "rtsp",
    "rtsp_quality": "low",
    "default_rtsp_quality": "low",
    "rtsp_output_format": "png",
    "status": "success",
    "capture_date": "2026-03-01",
    "capture_datetime": "2026-03-01 12:00:00",
    "created_at": "2026-03-01 12:00:00",
    "updated_at": "2026-03-01 12:00:00",
    "is_active": 0,
}


def _fill(conn: sqlite3.Connection, table: str) -> None:
    """One row with every NOT NULL column set."""
    columns = [
        r[1]
        for r in conn.execute(f"PRAGMA table_info({table})")
        if r[3] or r[1] in VALUES
    ]
    conn.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' * len(columns))})",
        [VALUES.get(c, 1) for c in columns],
    )


def test_an_old_populated_database_goes_up_down_and_up(tmp_path: Path) -> None:
    db_file = tmp_path / "t.db"
    cfg = _config(db_file)
    command.upgrade(cfg, BASELINE)
    with closing(sqlite3.connect(db_file)) as conn, conn:
        for table in ("cameras", "fetch_settings", "captures"):
            _fill(conn, table)

    def check() -> None:
        with closing(sqlite3.connect(db_file)) as conn:
            row = conn.execute(
                "SELECT capture_times, capture_start, capture_end, minutes_before_sunrise, "
                "minutes_after_sunset, enabled_intervals, is_active, rtsp_quality FROM cameras"
            ).fetchall()
            assert [(*r[:5], json.loads(r[5]), *r[6:]) for r in row] == [
                ("all_day", None, None, 30, 30, [60, 300], 0, "low")
            ]
            assert conn.execute(
                "SELECT latitude, longitude, default_rtsp_quality FROM fetch_settings"
            ).fetchall() == [(None, None, "low")]
            assert conn.execute("SELECT COUNT(*) FROM captures").fetchone() == (1,)
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)

    command.upgrade(cfg, "head")
    check()
    with closing(sqlite3.connect(db_file)) as conn, conn:
        conn.execute("UPDATE cameras SET capture_times='solar', capture_start='08:00'")
        conn.execute("UPDATE fetch_settings SET latitude=41.0, longitude=-87.0")
    command.downgrade(cfg, "f4b8d2a6c913")
    command.upgrade(cfg, "head")
    check()
