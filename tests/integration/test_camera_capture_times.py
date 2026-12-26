"""Capture times per camera: the settings, the worker, the day's count and the card."""

import importlib
from datetime import UTC, datetime, time, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.camera_manager import Camera as ApiCamera
from app.core import config
from app.crud.camera_crud import camera_crud
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.models.camera_model import Camera
from app.models.capture_model import Capture
from app.models.enum_model import CaptureStatus, CaptureTimesKind
from app.models.fetch_settings_model import FetchSettings
from app.utils.timezones import business_day, to_display
from app.web.main import app
from app.workers.fetch_service import FetchService
from tests.integration.test_settings_save_validation import FETCH_FORM

CAMERA_ID = "capture-times-cam"
FORM = {
    "capture_method": "auto",
    "rtsp_quality": "high",
    "enabled_intervals": "60",
    "is_active": "true",
}
FIXED = {"capture_times": "fixed", "capture_start": "08:00", "capture_end": "17:30"}
SOLAR = {
    "capture_times": "solar",
    "minutes_before_sunrise": "15",
    "minutes_after_sunset": "0",
}
LOCATION = {"latitude": "51.48", "longitude": "0"}


@pytest.fixture
async def camera(db: AsyncSession) -> Camera:
    row = Camera(
        camera_id=CAMERA_ID,
        name="Times Cam",
        safe_name="times_cam",
        is_active=True,
        is_connected=True,
        enabled_intervals=[60],
    )
    db.add(row)
    await db.flush()
    return row


async def _save(client: AsyncClient, form: dict[str, str]) -> str:
    resp = await client.post(
        app.url_path_for("cameras.save_camera_settings", camera_id=CAMERA_ID),
        data={**FORM, **form},
    )
    assert resp.status_code == (200 if "Settings saved" in resp.text else 400)
    return resp.text


async def _save_global(client: AsyncClient, form: dict[str, str]) -> str:
    resp = await client.post(
        app.url_path_for("cameras.save_fetch_settings"), data={**FETCH_FORM, **form}
    )
    assert resp.status_code == (200 if "Settings saved" in resp.text else 400)
    return resp.text


async def _panel(client: AsyncClient) -> str:
    resp = await client.get(
        app.url_path_for("cameras.camera_settings_panel", camera_id=CAMERA_ID)
    )
    assert resp.status_code == 200
    return resp.text


async def test_a_new_camera_is_captured_all_day(camera: Camera) -> None:
    assert camera.capture_times is CaptureTimesKind.ALL_DAY


async def test_fixed_times_are_saved_and_shown(
    auth_client: AsyncClient, db: AsyncSession, camera: Camera
) -> None:
    assert "Settings saved" in await _save(auth_client, FIXED)
    await db.refresh(camera)
    assert camera.capture_times is CaptureTimesKind.FIXED
    assert (camera.capture_start, camera.capture_end) == (time(8), time(17, 30))
    panel = await _panel(auth_client)
    assert 'value="08:00"' in panel
    assert 'value="17:30"' in panel
    # A save that says nothing about them keeps them
    await _save(auth_client, {})
    await db.refresh(camera)
    assert camera.capture_times is CaptureTimesKind.FIXED
    # All day keeps the times for the next time
    await _save(auth_client, {"capture_times": "all_day"})
    await db.refresh(camera)
    assert camera.capture_times is CaptureTimesKind.ALL_DAY
    assert camera.capture_start == time(8)


@pytest.mark.parametrize(
    ("form", "why"),
    [
        ({**FIXED, "capture_end": ""}, "choose both a start and an end time"),
        ({**FIXED, "capture_end": "08:00"}, "choose All day"),
        ({**FIXED, "capture_start": "25:00"}, "capture start"),
        ({"capture_times": "dusk"}, "capture times"),
        ({**SOLAR, "minutes_after_sunset": "181"}, "minutes after sunset"),
        ({**SOLAR, "minutes_after_sunset": "-1"}, "minutes after sunset"),
        (SOLAR, "set the location in Capture Settings first"),
    ],
)
async def test_times_that_cannot_work_are_refused(
    auth_client: AsyncClient,
    db: AsyncSession,
    camera: Camera,
    form: dict[str, str],
    why: str,
) -> None:
    text = await _save(auth_client, form)
    assert why in text
    await db.refresh(camera)
    assert camera.capture_times is CaptureTimesKind.ALL_DAY


async def test_sunrise_to_sunset_needs_the_location_and_keeps_it(
    auth_client: AsyncClient, db: AsyncSession, camera: Camera
) -> None:
    assert "Set the location in Capture Settings first" in await _panel(auth_client)
    assert "Settings saved" in await _save_global(auth_client, LOCATION)
    assert "Settings saved" in await _save(auth_client, SOLAR)
    await db.refresh(camera)
    assert camera.capture_times is CaptureTimesKind.SOLAR
    assert camera.minutes_before_sunrise == 15
    assert camera.minutes_after_sunset == 0
    panel = await _panel(auth_client)
    assert "Today the sun rises at" in panel
    assert "Set the location" not in panel

    refused = await _save_global(auth_client, {"latitude": "", "longitude": ""})
    assert "Settings not saved" in refused
    assert "Times Cam" in refused
    site = (
        await db.scalars(
            select(FetchSettings).execution_options(populate_existing=True)
        )
    ).one()
    assert (site.latitude, site.longitude) == (51.48, 0.0)

    await _save(auth_client, {"capture_times": "all_day"})
    await _save_global(auth_client, {"latitude": "", "longitude": ""})
    await db.refresh(site)
    assert (site.latitude, site.longitude) == (None, None)


@pytest.mark.parametrize(
    ("form", "why"),
    [
        ({"latitude": "51.48"}, "enter both the latitude and the longitude"),
        ({"latitude": "91", "longitude": "0"}, "latitude"),
        ({"latitude": "0", "longitude": "-181"}, "longitude"),
        ({"latitude": "nan", "longitude": "0"}, "latitude"),
    ],
)
async def test_half_a_location_or_a_place_off_the_map_is_refused(
    auth_client: AsyncClient, db: AsyncSession, form: dict[str, str], why: str
) -> None:
    assert why in await _save_global(auth_client, form)
    assert (await fetch_settings_crud.get_settings(db)).latitude is None


async def test_the_location_is_shown_to_administrators_as_saved(
    auth_client: AsyncClient,
) -> None:
    await _save_global(auth_client, LOCATION)
    panel = await auth_client.get(app.url_path_for("cameras.fetch_settings_panel"))
    assert 'value="51.48"' in panel.text
    # The equator and the prime meridian are places, not an empty field
    assert 'value="0.0"' in panel.text


def _api_camera(camera_id: str) -> ApiCamera:
    return ApiCamera(
        id=camera_id,
        name=camera_id,
        state="CONNECTED",
        mac="",
        is_connected=True,
        is_recording=True,
    )


async def test_the_worker_skips_a_camera_outside_its_times(
    durable_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", "America/Chicago")
    async with durable_db() as db:
        site = await fetch_settings_crud.get_settings(db)
        site.latitude, site.longitude = 41.88, -87.63
        for name, columns in {
            "all-day": {},
            "fixed": {
                "capture_times": CaptureTimesKind.FIXED,
                "capture_start": time(22),
                "capture_end": time(6),
            },
            "solar": {"capture_times": CaptureTimesKind.SOLAR},
        }.items():
            db.add(
                Camera(
                    camera_id=name,
                    name=name,
                    safe_name=name,
                    is_active=True,
                    enabled_intervals=[60],
                    **columns,
                )
            )
        await db.commit()
    worker = FetchService()
    settings = await worker._load_camera_settings()
    listed = [_api_camera(n) for n in ("all-day", "fixed", "solar")]

    def captured(at: str | None) -> list[str]:
        when = None if at is None else int(datetime.fromisoformat(at).timestamp())
        return [
            c.id
            for c in worker._filter_cameras_for_interval(listed, settings, 60, when)
        ]

    assert captured("2026-12-25T12:00:00-06:00") == ["all-day", "solar"]
    assert captured("2026-12-25T23:00:00-06:00") == ["all-day", "fixed"]
    assert captured("2026-12-25T20:00:00-06:00") == ["all-day"]
    # The connectivity test asks every camera, whatever the hour
    assert captured(None) == ["all-day", "fixed", "solar"]


class _Noon(datetime):
    """The clock at 14:00 of the site's day today."""

    @classmethod
    def now(cls, tz: object = None) -> datetime:
        local = to_display(datetime.now(UTC))
        return local.replace(hour=14, minute=0, second=0, microsecond=0).astimezone(UTC)


async def test_only_the_pictures_due_in_the_window_are_expected(
    auth_client: AsyncClient,
    db: AsyncSession,
    camera: Camera,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        importlib.import_module("app.crud.camera_crud"), "datetime", _Noon
    )
    camera.capture_times = CaptureTimesKind.FIXED
    camera.capture_start, camera.capture_end = time(8), time(10)
    eight = _Noon.now(UTC) - timedelta(hours=6)
    for minute in range(120):
        at = eight + timedelta(minutes=minute)
        db.add(
            Capture(
                camera_id=CAMERA_ID,
                camera_safe_name="times_cam",
                timestamp=int(at.timestamp()),
                capture_datetime=at,
                capture_date=business_day(at),
                interval=60,
                status=CaptureStatus.SUCCESS,
            )
        )
    await db.flush()
    stats = await camera_crud.get_camera_stats(db, CAMERA_ID)
    assert stats["today_summary"] == {
        "success": 120,
        "failed": 0,
        "expected": 120,
        "rate": 100.0,
    }
    # Narrowed after the pictures were taken: never more taken than expected
    camera.capture_end = time(9)
    await db.flush()
    stats = await camera_crud.get_camera_stats(db, CAMERA_ID)
    assert stats["today_summary"]["rate"] == 100.0
    # All day, the four hours since count as missed
    camera.capture_times = CaptureTimesKind.ALL_DAY
    await db.flush()
    stats = await camera_crud.get_camera_stats(db, CAMERA_ID)
    assert stats["today_summary"]["expected"] == 361


async def test_the_card_says_when_capture_starts_again(
    auth_client: AsyncClient, db: AsyncSession, camera: Camera
) -> None:
    now = to_display(datetime.now(UTC))
    camera.capture_times = CaptureTimesKind.FIXED
    camera.capture_start = (now + timedelta(hours=2)).time().replace(second=0)
    camera.capture_end = (now + timedelta(hours=3)).time().replace(second=0)
    await db.flush()
    for name, params in (
        ("cameras.cameras_page", {}),
        ("cameras.camera_list_partial", {}),
        ("cameras.camera_card_partial", {"camera_safe_name": "times_cam"}),
    ):
        card = (await auth_client.get(app.url_path_for(name, **params))).text
        assert "Off until" in card, name
        assert "Connected, outside its capture times" in card, name
        assert "Connected, capturing" not in card, name
        assert "Capture off" not in card, name

    camera.capture_start = (now - timedelta(hours=1)).time()
    await db.flush()
    card = (await auth_client.get(app.url_path_for("cameras.cameras_page"))).text
    assert "Off until" not in card
    assert "Connected, capturing" in card

    camera.is_active = False
    await db.flush()
    card = (await auth_client.get(app.url_path_for("cameras.cameras_page"))).text
    assert "Capture off" in card
