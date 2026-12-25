"""`a7c1e5d92b48` drops `cameras.last_capture_at` and keeps every camera; the downgrade restores it."""

from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from app.models import Camera

APP_DIR = Path(__file__).resolve().parents[2] / "app"


def _cameras(engine: sa.Engine) -> tuple[set[str], list[tuple[str, str]]]:
    """The table's columns, and each stored camera's id and capture times."""
    columns = {c["name"] for c in sa.inspect(engine).get_columns("cameras")}
    table = Camera.__table__
    with engine.connect() as conn:
        rows = conn.execute(sa.select(table.c.camera_id, table.c.capture_times))
        return columns, [(row[0], str(row[1])) for row in rows]


def test_the_column_goes_and_the_cameras_stay(tmp_path: Path) -> None:
    db_file = tmp_path / "timelapse.db"
    cfg = Config(str(APP_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(APP_DIR / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_file}")
    command.upgrade(cfg, "b6e3a9d05f72")
    engine = sa.create_engine(f"sqlite:///{db_file}")
    with engine.begin() as conn:
        conn.execute(
            sa.insert(Camera.__table__).values(
                camera_id="yard", name="Yard", safe_name="yard"
            )
        )
    before, stored = _cameras(engine)
    assert "last_capture_at" in before
    assert [camera_id for camera_id, _ in stored] == ["yard"]

    command.upgrade(cfg, "a7c1e5d92b48")
    assert _cameras(engine) == (before - {"last_capture_at"}, stored)

    command.downgrade(cfg, "b6e3a9d05f72")
    assert _cameras(engine) == (before, stored)
    engine.dispose()
