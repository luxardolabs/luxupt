"""`d3f7a1b8c5e2` leaves no stored past image error that can name the console."""

from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

APP_DIR = Path(__file__).resolve().parents[2] / "app"
INSERT = sa.text("""
INSERT INTO captures (camera_id, camera_safe_name, timestamp, capture_datetime, capture_date,
    interval, status, capture_method, error_message)
VALUES ('yard', 'yard', :number, '2026-10-01', '2026-10-01', 60, :status, :method, :error)
""")
ROWS = [
    ("failed", "protect_historical", "ConnectError: not valid for 'console.home'"),
    ("failed", "protect_historical", "HTTP 404 - console.home: Recording not found"),
    ("failed", "rtsp", "FFmpeg error: Conversion failed!"),
    ("success", "protect_historical", None),
]


def test_only_past_image_errors_are_put_in_plain_words(tmp_path: Path) -> None:
    db_file = tmp_path / "timelapse.db"
    cfg = Config(str(APP_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(APP_DIR / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_file}")
    command.upgrade(cfg, "e5c9b2d7a814")
    engine = sa.create_engine(f"sqlite:///{db_file}")
    with engine.begin() as conn:
        for number, (status, method, error) in enumerate(ROWS):
            conn.execute(
                INSERT,
                {"number": number, "status": status, "method": method, "error": error},
            )

    command.upgrade(cfg, "d3f7a1b8c5e2")

    with engine.connect() as conn:
        said = conn.execute(
            sa.text("SELECT error_message FROM captures ORDER BY timestamp")
        )
        assert [row[0] for row in said] == [
            "Protect did not give the image",
            "Recording not found",
            "FFmpeg error: Conversion failed!",
            None,
        ]
    engine.dispose()
