"""`d8f3a1c67e24` counts the captures already stored, and goes down and up again."""

import sqlite3
from contextlib import closing
from pathlib import Path

from alembic import command
from alembic.config import Config

from app.models import Activity, Capture

APP_DIR = Path(__file__).resolve().parents[2] / "app"
BEFORE = "c5a1e7d93b48"
REVISION = "d8f3a1c67e24"


def _objects(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE tbl_name IN ('captures', 'activities') "
            "AND type IN ('index', 'trigger')"
        )
    }


def _config(db_file: Path) -> Config:
    cfg = Config(str(APP_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(APP_DIR / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_file}")
    return cfg


def test_a_database_that_lacks_indexes_gets_every_one_the_models_name(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "timelapse.db"
    cfg = _config(db_file)
    command.upgrade(cfg, BEFORE)
    with closing(sqlite3.connect(db_file)) as conn, conn:
        for name in _objects(conn):
            conn.execute(f"DROP INDEX {name}")

    command.upgrade(cfg, REVISION)

    named = {i.name for model in (Capture, Activity) for i in model.__table__.indexes}
    with closing(sqlite3.connect(db_file)) as conn:
        assert {n for n in _objects(conn) if n.startswith("ix_")} == named


def test_an_upgrade_that_was_stopped_can_be_run_again(tmp_path: Path) -> None:
    db_file = tmp_path / "timelapse.db"
    cfg = _config(db_file)
    command.upgrade(cfg, BEFORE)
    with closing(sqlite3.connect(db_file)) as conn, conn:
        # What a stop during the count leaves: the table, some rows, one trigger and the new index.
        conn.execute("CREATE TABLE capture_totals (camera_id TEXT, captures INTEGER)")
        conn.execute("INSERT INTO capture_totals VALUES ('c', 99)")
        conn.execute(
            "CREATE TRIGGER tr_captures_total_insert AFTER INSERT ON captures "
            "BEGIN SELECT 1; END"
        )
        conn.execute(
            "CREATE INDEX ix_captures_camera_id_status_timestamp "
            "ON captures (camera_id, status, timestamp)"
        )

    command.upgrade(cfg, REVISION)

    with closing(sqlite3.connect(db_file)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM capture_totals").fetchone() == (0,)
        triggers = {n for n in _objects(conn) if n.startswith("tr_captures_total")}
        assert len(triggers) == 3


def test_existing_captures_are_counted_and_the_change_reverses(tmp_path: Path) -> None:
    db_file = tmp_path / "timelapse.db"
    cfg = _config(db_file)
    command.upgrade(cfg, BEFORE)
    with closing(sqlite3.connect(db_file)) as conn, conn:
        before = _objects(conn)
        # An install whose database lost one of the indexes still upgrades.
        conn.execute("DROP INDEX ix_captures_status")
        conn.executemany(
            "INSERT INTO captures (camera_id, camera_safe_name, timestamp, capture_datetime, "
            "capture_date, interval, status, file_size) "
            "VALUES ('c', 'n', ?, '2026-03-01 12:00:00', '2026-03-01', 60, ?, ?)",
            [(1, "success", 10), (2, "success", 5), (3, "failed", None)],
        )

    command.upgrade(cfg, REVISION)
    with closing(sqlite3.connect(db_file)) as conn, conn:
        totals = "SELECT status, captures, file_size, timestamp_sum FROM capture_totals ORDER BY 1"
        assert conn.execute(totals).fetchall() == [
            ("failed", 1, 0, 3),
            ("success", 2, 15, 3),
        ]
        conn.execute("DELETE FROM captures WHERE timestamp = 3")
        assert conn.execute(totals).fetchall() == [("success", 2, 15, 3)]
        assert sum(name.startswith("ix_captures") for name in _objects(conn)) == 7

    command.downgrade(cfg, BEFORE)
    with closing(sqlite3.connect(db_file)) as conn:
        assert _objects(conn) == before
        assert conn.execute("SELECT COUNT(*) FROM captures").fetchone() == (2,)

    command.upgrade(cfg, REVISION)
