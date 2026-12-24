"""A background service that ends on its own is reported, seen by /health and started again."""

import asyncio

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.workers.supervisor as supervisor_mod
from app.models import Activity
from app.models.enum_model import ActivityType
from app.web.main import app
from app.workers.nightly_timelapse_service import NightlyTimelapseService
from app.workers.supervisor import ServiceSupervisor

Maker = async_sessionmaker[AsyncSession]


class _Service:
    """Ends `failures` times, then runs until stopped."""

    def __init__(self, failures: int, *, raises: bool = True) -> None:
        self.failures = failures
        self.raises = raises
        self.starts = 0
        self.steady = asyncio.Event()
        self._stop = asyncio.Event()

    async def start(self) -> None:
        self.starts += 1
        if self.starts <= self.failures:
            if self.raises:
                raise RuntimeError("the service broke")
            return
        self.steady.set()
        self._stop.clear()
        await self._stop.wait()

    async def stop(self) -> None:
        self._stop.set()


@pytest.mark.parametrize("raises", [True, False])
async def test_a_service_that_ends_is_started_again_and_reported_once(
    durable_db: Maker, monkeypatch: pytest.MonkeyPatch, raises: bool
) -> None:
    monkeypatch.setattr(supervisor_mod, "RESTART_SECONDS", 0)
    services, service = ServiceSupervisor(), _Service(3, raises=raises)
    services.start("timelapse", service)
    await asyncio.wait_for(service.steady.wait(), 5)
    assert services.running == {"timelapse": True}

    await asyncio.wait_for(services.stop(), 5)
    assert service.starts == 4, "stopping does not start it again"
    async with durable_db() as db:
        messages = list(
            await db.scalars(
                select(Activity.message).where(
                    Activity.activity_type == ActivityType.ERROR
                )
            )
        )
    assert len(messages) == 1
    assert "timelapse" in messages[0]


async def test_health_names_a_service_that_is_not_running(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    services = ServiceSupervisor()
    services.running = {"fetch": True, "timelapse": False}
    monkeypatch.setattr(app.state, "services", services, raising=False)

    check = (await client.get("/health")).json()["checks"]["services"]

    assert check["status"] == "degraded"
    assert "timelapse" in check["message"]
    assert check["services"] == {"fetch": True, "timelapse": False, "web": True}


async def test_the_timelapse_service_can_be_started_again_after_it_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = NightlyTimelapseService()
    loops = 0

    async def broken() -> None:
        nonlocal loops
        loops += 1
        raise RuntimeError("the loop broke")

    monkeypatch.setattr(service, "_run_creation_loop", broken)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await service.start()
        await service.stop()
    assert loops == 2
