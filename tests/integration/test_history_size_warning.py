"""A large database is reported while its history has no limit, and nothing is removed for it."""

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.services.core.retention_core_service as retention_mod
from app.core import config
from app.db.maintenance import used_bytes
from app.models.enum_model import HealthStatus
from app.services.core.health_core_service import HealthCoreService
from app.services.core.retention_core_service import RetentionCoreService


@pytest.fixture
def large(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test database counts as large."""
    monkeypatch.setattr(retention_mod, "LARGE_DATABASE_BYTES", 1)


@pytest.mark.parametrize(
    ("capture_days", "activity_days", "kept"),
    [
        (0, 0, "captures and activity log entries"),
        (0, 30, "captures"),
        (30, 0, "activity log entries"),
        (30, 30, ""),
    ],
)
async def test_the_warning_names_what_has_no_limit(
    db: AsyncSession,
    large: None,
    monkeypatch: pytest.MonkeyPatch,
    capture_days: int,
    activity_days: int,
    kept: str,
) -> None:
    monkeypatch.setattr(config, "CAPTURE_RETENTION_DAYS", capture_days)
    monkeypatch.setattr(config, "ACTIVITY_RETENTION_DAYS", activity_days)

    warning = await RetentionCoreService(db).size_warning()
    check = await HealthCoreService().check_database_size(db)

    if kept:
        assert warning.endswith(f"and its {kept} are never removed")
        assert (check["status"], check["message"]) == (HealthStatus.DEGRADED, warning)
    else:
        assert warning == ""
        assert check["status"] == HealthStatus.HEALTHY


async def test_a_large_unlimited_history_shows_on_the_system_page_and_in_health(
    auth_client: AsyncClient, large: None
) -> None:
    page = await auth_client.get("/system")
    health = await auth_client.get("/health")

    assert page.status_code == 200
    assert "The history keeps growing" in page.text
    assert health.json()["checks"]["database_size"]["status"] == "degraded"


async def test_a_small_database_is_not_reported(auth_client: AsyncClient) -> None:
    page = await auth_client.get("/system")
    health = await auth_client.get("/health")

    assert page.status_code == 200
    assert "The history keeps growing" not in page.text
    assert health.json()["checks"]["database_size"]["status"] == "healthy"


async def test_pages_a_removal_freed_do_not_count(
    durable_db: async_sessionmaker[AsyncSession],
) -> None:
    async with durable_db() as db:
        before = await used_bytes(db)
        await db.execute(text("CREATE TABLE filler (x BLOB)"))
        await db.execute(text("INSERT INTO filler VALUES (zeroblob(4000000))"))
        await db.commit()
        filled = await used_bytes(db)
        await db.execute(text("DROP TABLE filler"))
        await db.commit()
        after = await used_bytes(db)

    assert filled - before >= 4_000_000
    # In auto_vacuum mode, which init_db sets, SQLite keeps a map page for every 800 or so it had
    assert after - before < (filled - before) / 100
