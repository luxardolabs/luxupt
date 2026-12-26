"""`e5c9b2d7a814` adds `timelapses.image_timestamps`, unknown for the videos there were."""

from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

APP_DIR = Path(__file__).resolve().parents[2] / "app"
VIDEO = """
INSERT INTO timelapses (camera_id, camera_safe_name, timelapse_date, interval, frame_count,
    frame_rate, duration_seconds, status, created_at, updated_at)
VALUES ('yard', 'yard', '2026-10-01', 60, 1440, 30, 48.0, 'completed', '2026-10-02', '2026-10-02')
"""


def _videos(engine: sa.Engine, column: str) -> list[tuple[object, ...]]:
    query = sa.select(sa.text("camera_id"), sa.text("frame_count"), sa.text(column))
    with engine.connect() as conn:
        rows = conn.execute(query.select_from(sa.text("timelapses")))
        return [tuple(row) for row in rows]


def test_the_videos_stay_and_what_is_not_known_is_null(tmp_path: Path) -> None:
    db_file = tmp_path / "timelapse.db"
    cfg = Config(str(APP_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(APP_DIR / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_file}")
    command.upgrade(cfg, "a7c1e5d92b48")
    engine = sa.create_engine(f"sqlite:///{db_file}")
    with engine.begin() as conn:
        conn.execute(sa.text(VIDEO))

    command.upgrade(cfg, "e5c9b2d7a814")
    assert _videos(engine, "image_timestamps") == [("yard", 1440, None)]

    # A run stopped before the revision was recorded is run again.
    with engine.begin() as conn:
        conn.execute(sa.text("UPDATE alembic_version SET version_num = 'a7c1e5d92b48'"))
    command.upgrade(cfg, "e5c9b2d7a814")
    assert _videos(engine, "image_timestamps") == [("yard", 1440, None)]

    command.downgrade(cfg, "a7c1e5d92b48")
    columns = {c["name"] for c in sa.inspect(engine).get_columns("timelapses")}
    assert "image_timestamps" not in columns
    assert _videos(engine, "interval") == [("yard", 1440, 60)]
    engine.dispose()
