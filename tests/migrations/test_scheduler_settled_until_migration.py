"""`a4e7c2b91d35` starts from the last nightly run, so nothing older is made up."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from app.models import SchedulerSettings

APP_DIR = Path(__file__).resolve().parents[2] / "app"


@pytest.mark.parametrize("last_run", [datetime(2026, 11, 9, 6, 16, tzinfo=UTC), None])
def test_it_starts_from_the_last_run(tmp_path: Path, last_run: datetime | None) -> None:
    db_file = tmp_path / "timelapse.db"
    cfg = Config(str(APP_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(APP_DIR / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_file}")
    command.upgrade(cfg, "d8f3a1c67e24")
    table = SchedulerSettings.__table__
    now = datetime.now(UTC)
    engine = sa.create_engine(f"sqlite:///{db_file}")
    with engine.begin() as conn:
        conn.execute(sa.delete(table))
        conn.execute(
            sa.insert(table).values(
                id=1, last_run_at=last_run, created_at=now, updated_at=now
            )
        )

    command.upgrade(cfg, "a4e7c2b91d35")
    with engine.connect() as conn:
        row = conn.execute(sa.select(table.c.settled_until, table.c.last_run_at)).one()
    assert row == (last_run, last_run)

    engine.dispose()
    command.downgrade(cfg, "d8f3a1c67e24")
    command.upgrade(cfg, "head")
