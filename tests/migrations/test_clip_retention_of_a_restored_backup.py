"""`e1b6d4f7a902` keeps the limit a restore has put in a backup from before the setting."""

from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

APP_DIR = Path(__file__).resolve().parents[2] / "app"


def test_the_limit_already_there_stays(tmp_path: Path) -> None:
    db_file = tmp_path / "timelapse.db"
    cfg = Config(str(APP_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(APP_DIR / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_file}")
    command.upgrade(cfg, "a4e7c2b91d35")
    engine = sa.create_engine(f"sqlite:///{db_file}")
    column = "ALTER TABLE fetch_settings ADD COLUMN clip_retention_days INTEGER"
    with engine.begin() as conn:
        conn.execute(sa.text(f"{column} DEFAULT 365"))

    command.upgrade(cfg, "head")

    columns = {
        c["name"]: c["default"]
        for c in sa.inspect(engine).get_columns("fetch_settings")
    }
    assert columns["clip_retention_days"] == "365"
    engine.dispose()
