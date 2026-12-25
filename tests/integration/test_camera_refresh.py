"""The capture worker looks its cameras up again on the Camera Refresh setting."""

import asyncio
import functools
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.camera_manager import Camera as ApiCamera
from app.clients.camera_manager import CameraManager
from app.core import config
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.models import Activity, Camera
from app.workers.fetch_service import FetchService

REFRESH_SECONDS = 300
Row = tuple[str, bool, str]


async def _trickle() -> AsyncIterator[bytes]:
    for _ in range(100):
        yield b" "
        await asyncio.sleep(0.1)


class _Console:
    """A Protect console whose camera list the test changes."""

    def __init__(self) -> None:
        self.cameras: dict[str, str] = {}
        self.odd: list[dict[str, Any]] = []
        self.down = False
        self.trickles = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down")
        if not request.url.path.endswith("/cameras"):
            return httpx.Response(404, json={})
        if self.trickles:
            return httpx.Response(200, content=_trickle())
        return httpx.Response(
            200,
            json=[
                *self.odd,
                *(
                    {"id": name, "name": name, "state": state}
                    for name, state in self.cameras.items()
                ),
            ],
        )


@pytest.fixture
def console(monkeypatch: pytest.MonkeyPatch) -> _Console:
    answers = _Console()
    monkeypatch.setattr(
        "app.clients.camera_manager.httpx.AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(answers)),
    )
    monkeypatch.setattr(config, "SETTINGS_RELOAD_INTERVAL", 0)
    return answers


async def _started(
    durable_db: async_sessionmaker[AsyncSession], console: _Console
) -> FetchService:
    """A worker that has looked its cameras up once, as it does at start."""
    async with durable_db() as db:
        settings = await fetch_settings_crud.get_settings(db)
        settings.base_url = "https://console.invalid/v1"
        settings.api_key = "key"
        settings.camera_refresh_interval = REFRESH_SECONDS
        await db.commit()
    service = FetchService()
    cm_settings = await service._load_camera_manager_settings()
    service._current_base_url = cm_settings.base_url
    service._current_api_key = cm_settings.api_key
    service.camera_manager = await CameraManager(cm_settings).__aenter__()
    await service._sync_cameras_to_db()
    return service


async def _one_check(service: FetchService, monkeypatch: pytest.MonkeyPatch) -> None:
    """One turn of the loop that watches the settings."""

    async def then_stop() -> list[int]:
        service.running = False
        return service.intervals

    monkeypatch.setattr(service, "_load_intervals_from_db", then_stop)
    service.running = True
    await service._monitor_interval_changes()


async def _stored(durable_db: async_sessionmaker[AsyncSession]) -> list[Row]:
    async with durable_db() as db:
        rows = await db.execute(
            select(Camera.name, Camera.is_connected, Camera.state).order_by(Camera.name)
        )
        return [(row[0], row[1], row[2]) for row in rows]


def _captured_from(service: FetchService) -> set[str]:
    settings = {
        camera.id: {"is_active": True, "enabled_intervals": [60]}
        for camera in service.camera_manager.cameras
    }
    return {
        camera.name
        for camera in service._filter_cameras_for_interval(
            service.camera_manager.cameras, settings, 60
        )
        if camera.is_connected
    }


async def test_a_camera_that_comes_back_is_captured_without_a_restart(
    durable_db: async_sessionmaker[AsyncSession],
    console: _Console,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    console.cameras = {
        "Gate": "DISCONNECTED",
        "Porch": "CONNECTED",
        "Shed": "CONNECTED",
    }
    service = await _started(durable_db, console)
    assert _captured_from(service) == {"Porch", "Shed"}

    # Gate is back, Porch dropped off, Shed was removed from Protect
    console.cameras = {"Gate": "CONNECTED", "Porch": "DISCONNECTED"}
    service._last_camera_sync = time.monotonic() - REFRESH_SECONDS
    await _one_check(service, monkeypatch)

    assert _captured_from(service) == {"Gate"}
    assert await _stored(durable_db) == [
        ("Gate", True, "CONNECTED"),
        ("Porch", False, "DISCONNECTED"),
        ("Shed", False, "DISCONNECTED"),
    ]
    async with durable_db() as db:
        said = set((await db.scalars(select(Activity.message))).all())
    assert {
        "Gate came online",
        "Porch went offline",
        "Shed is no longer in UniFi Protect",
    } <= said


async def test_the_cameras_are_not_looked_up_before_the_time(
    durable_db: async_sessionmaker[AsyncSession],
    console: _Console,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    console.cameras = {"Gate": "CONNECTED"}
    service = await _started(durable_db, console)

    console.cameras = {"Gate": "DISCONNECTED"}
    await _one_check(service, monkeypatch)

    assert _captured_from(service) == {"Gate"}


@pytest.mark.parametrize("active", [True, False])
async def test_a_disconnected_camera_is_asked_about_on_every_check(
    durable_db: async_sessionmaker[AsyncSession],
    console: _Console,
    monkeypatch: pytest.MonkeyPatch,
    active: bool,
) -> None:
    console.cameras = {"Gate": "DISCONNECTED"}
    service = await _started(durable_db, console)
    async with durable_db() as db:
        await db.execute(update(Camera).values(is_active=active))
        await db.commit()

    console.cameras = {"Gate": "CONNECTED"}
    await _one_check(service, monkeypatch)

    # One whose capture is turned off is not waited for
    assert _captured_from(service) == ({"Gate"} if active else set())


@pytest.mark.parametrize("down", [True, False])
async def test_a_console_that_names_no_camera_changes_nothing(
    durable_db: async_sessionmaker[AsyncSession],
    console: _Console,
    monkeypatch: pytest.MonkeyPatch,
    down: bool,
) -> None:
    console.cameras = {"Gate": "CONNECTED"}
    service = await _started(durable_db, console)

    console.cameras, console.down = {}, down
    service._last_camera_sync = time.monotonic() - REFRESH_SECONDS
    await _one_check(service, monkeypatch)

    assert await _stored(durable_db) == [("Gate", True, "CONNECTED")]
    assert _captured_from(service) == {"Gate"}
    # Asked again when the time comes round, not on every check
    assert time.monotonic() - service._last_camera_sync < REFRESH_SECONDS


@pytest.mark.parametrize(
    ("odd", "stored"),
    [
        ({"id": "x", "name": None, "state": "CONNECTED"}, [("x", True, "CONNECTED")]),
        (
            {"id": "x", "name": "x", "state": "CONNECTED", "featureFlags": None},
            [("x", True, "CONNECTED")],
        ),
        ({"id": "", "name": "x", "state": "CONNECTED"}, []),
        ({"name": "x", "state": "CONNECTED"}, []),
    ],
)
async def test_an_odd_camera_does_not_stop_the_others(
    durable_db: async_sessionmaker[AsyncSession],
    console: _Console,
    odd: dict[str, Any],
    stored: list[Row],
) -> None:
    console.cameras, console.odd = {"Gate": "CONNECTED"}, [odd]

    service = await _started(durable_db, console)

    assert await _stored(durable_db) == [("Gate", True, "CONNECTED"), *stored]
    assert "Gate" in _captured_from(service)


async def test_a_list_that_trickles_in_ends_at_the_time_limit(
    durable_db: async_sessionmaker[AsyncSession], console: _Console
) -> None:
    console.cameras = {"Gate": "CONNECTED"}
    service = await _started(durable_db, console)

    console.trickles = True
    service.camera_manager.settings.request_timeout = 1
    started = time.monotonic()
    await service._sync_cameras_to_db()

    assert time.monotonic() - started < 5
    assert _captured_from(service) == {"Gate"}


async def test_a_camera_added_while_it_starts_is_probed_once_it_is_connected(
    durable_db: async_sessionmaker[AsyncSession],
    console: _Console,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probed: list[str] = []

    async def probe(_: CameraManager, camera: ApiCamera) -> dict[str, Any]:
        probed.append(camera.id)
        return {}

    monkeypatch.setattr(CameraManager, "detect_camera_capabilities", probe)
    console.cameras = {"Gate": "CONNECTING"}
    service = await _started(durable_db, console)
    assert probed == []

    console.cameras = {"Gate": "CONNECTED"}
    for _ in range(2):
        await service._sync_cameras_to_db()

    assert probed == ["Gate"]
