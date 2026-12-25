"""Round two: partial saves, crafted times and two saves at once."""

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.crud.fetch_settings_crud import fetch_settings_crud
from app.db.database import seed_singleton_settings
from app.models.camera_model import Camera
from app.services.core.camera_core_service import CameraCoreService
from app.utils.capture_times import CaptureTimes
from app.web.main import app
from tests.integration.test_settings_save_validation import FETCH_FORM
from tests.integration.test_slow_calls_hold_no_write_lock import _sign_in

FORM = {"capture_method": "auto", "rtsp_quality": "high", "is_active": "true"}
FIXED = {"capture_times": "fixed", "capture_start": "12:05", "capture_end": "12:50"}


def _camera(name: str) -> Camera:
    return Camera(
        camera_id=name,
        name=name,
        safe_name=name,
        is_active=True,
        is_connected=True,
        enabled_intervals=[60],
    )


async def _save(client: AsyncClient, form: dict[str, str]) -> str:
    resp = await client.post(
        app.url_path_for("cameras.save_camera_settings", camera_id="cam"),
        data={**FORM, **form},
    )
    return resp.text


@pytest.fixture
async def camera(db: AsyncSession) -> Camera:
    row = _camera("cam")
    db.add(row)
    await db.flush()
    return row


@pytest.mark.parametrize("sent", [FIXED, {}], ids=["control-all-fields", "times-kept"])
async def test_a_longer_interval_is_checked_against_the_window_it_joins(
    auth_client: AsyncClient, db: AsyncSession, camera: Camera, sent: dict[str, str]
) -> None:
    assert "Settings saved" in await _save(
        auth_client, {**FIXED, "enabled_intervals": "60"}
    )
    await _save(auth_client, {**sent, "enabled_intervals": "3600"})
    await db.refresh(camera)
    times = CaptureTimes.of(camera, latitude=None, longitude=None)
    first = int(datetime(2026, 6, 1, tzinfo=UTC).timestamp())
    assert camera.enabled_intervals is not None
    every = max(camera.enabled_intervals)
    assert times.due_count(first, first + 7 * 86400, every) > 0


@pytest.mark.parametrize(
    "sent",
    [
        {**FIXED, "capture_end": "12:05"},
        {**FIXED, "capture_end": "12:05Z"},
        {"capture_end": "12:05"},
    ],
    ids=["control", "control-one-with-a-zone", "end-alone"],
)
async def test_a_fixed_window_is_never_stored_with_one_time_twice(
    auth_client: AsyncClient, db: AsyncSession, camera: Camera, sent: dict[str, str]
) -> None:
    await _save(auth_client, {**FIXED, "enabled_intervals": "60"})
    await _save(auth_client, {**sent, "enabled_intervals": "60"})
    await db.refresh(camera)
    assert camera.capture_start != camera.capture_end


@pytest.mark.parametrize("first", ["camera", "location"])
async def test_no_camera_is_left_without_its_sunrise_by_two_saves_at_once(
    client: AsyncClient,
    durable_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    first: str,
) -> None:
    await seed_singleton_settings()
    async with durable_db() as db:
        site = await fetch_settings_crud.get_settings(db)
        site.latitude, site.longitude = 41.88, -87.63
        db.add(_camera("cam"))
        await db.commit()
    await _sign_in(client, durable_db)
    real = CameraCoreService.update_settings
    reached = asyncio.Event()

    async def slow(self: CameraCoreService, *args: Any) -> Any:
        reached.set()  # the location was read; the write comes later
        await asyncio.sleep(0.5)
        return await real(self, *args)

    monkeypatch.setattr(CameraCoreService, "update_settings", slow)

    async def clear() -> str:
        if first == "camera":
            await reached.wait()
        resp = await client.post(
            app.url_path_for("cameras.save_fetch_settings"),
            data={**FETCH_FORM, "latitude": "", "longitude": ""},
        )
        return resp.text

    async def solar() -> str:
        if first == "location":
            await asyncio.sleep(0.02)
        return await _save(
            client, {"capture_times": "solar", "enabled_intervals": "60"}
        )

    cleared, saved = await asyncio.gather(clear(), solar())
    async with durable_db() as db:
        latitude = (await fetch_settings_crud.get_settings(db)).latitude
        kind = (await db.execute(text("SELECT capture_times FROM cameras"))).scalar()
    # Exactly one of the two saves wins, and the other is told
    assert (latitude is None) is (kind == "all_day")
    assert ("not saved" in cleared) is (kind == "solar")
    assert ("Not saved" in saved) is (latitude is None)
