"""`b6e3a9d05f72` leaves every camera already stored captured all day."""

from datetime import UTC, datetime
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from app.models import Camera, FetchSettings

APP_DIR = Path(__file__).resolve().parents[2] / "app"
NEW = {
    "capture_times",
    "capture_start",
    "capture_end",
    "minutes_before_sunrise",
    "minutes_after_sunset",
}


def test_stored_cameras_are_captured_all_day(tmp_path: Path) -> None:
    db_file = tmp_path / "timelapse.db"
    cfg = Config(str(APP_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(APP_DIR / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_file}")
    command.upgrade(cfg, "f4b8d2a6c913")
    now = datetime.now(UTC)
    # The table as that revision has it: the model's own insert would name the new columns
    before = sa.table(
        "cameras",
        *(sa.column(c.name, c.type) for c in Camera.__table__.c if c.name not in NEW),
    )
    engine = sa.create_engine(f"sqlite:///{db_file}")
    row = {
        "camera_id": "old",
        "name": "Old",
        "safe_name": "old",
        "model_key": "camera",
        "video_mode": "default",
        "hdr_type": "auto",
        "is_connected": True,
        "is_recording": True,
        "is_active": True,
        "supports_full_hd_snapshot": False,
        "has_hdr": False,
        "has_mic": False,
        "has_speaker": False,
        "state": "CONNECTED",
        "capture_method": "auto",
        "rtsp_quality": "high",
        "enabled_intervals": [60],
        "created_at": now,
        "updated_at": now,
    }
    with engine.begin() as conn:
        conn.execute(sa.insert(before).values(row))

    command.upgrade(cfg, "b6e3a9d05f72")
    cameras, site = Camera.__table__.c, FetchSettings.__table__.c
    with engine.connect() as conn:
        assert conn.execute(
            sa.select(
                cameras.name,
                cameras.enabled_intervals,
                cameras.capture_times,
                cameras.capture_start,
                cameras.capture_end,
                cameras.minutes_before_sunrise,
                cameras.minutes_after_sunset,
            )
        ).one() == ("Old", [60], "all_day", None, None, 30, 30)
        assert set(conn.execute(sa.select(site.latitude, site.longitude))) <= {
            (None, None)
        }

    engine.dispose()
    command.downgrade(cfg, "f4b8d2a6c913")
    command.upgrade(cfg, "head")
