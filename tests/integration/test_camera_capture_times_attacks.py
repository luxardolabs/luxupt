"""What the two saves and the card do around capture times, for a hostile or careless user."""

import importlib
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.crud.user_crud import user_crud
from app.models.camera_model import Camera
from app.models.enum_model import CaptureTimesKind
from app.utils.capture_times import CaptureTimes
from app.web.main import app
from tests.integration.test_settings_save_validation import FETCH_FORM

HOSTILE = "<img src=x onerror=alert(1)>"


@pytest.fixture
async def cameras(db: AsyncSession) -> tuple[Camera, Camera]:
    site = await fetch_settings_crud.get_settings(db)
    site.latitude, site.longitude = 41.88, -87.63
    solar = Camera(
        camera_id="solar",
        name=HOSTILE,
        safe_name="solar",
        is_active=True,
        is_connected=True,
        enabled_intervals=[60],
        capture_times=CaptureTimesKind.SOLAR,
        minutes_before_sunrise=0,
        minutes_after_sunset=0,
    )
    off = Camera(
        camera_id="off",
        name="Off Cam",
        safe_name="off",
        is_active=False,
        is_connected=True,
        enabled_intervals=[60],
    )
    db.add_all([solar, off])
    await db.flush()
    return solar, off


async def _clear_location(client: AsyncClient, **more: str) -> str:
    resp = await client.post(
        app.url_path_for("cameras.save_fetch_settings"),
        data={**FETCH_FORM, "latitude": "", "longitude": "", **more},
    )
    assert resp.status_code == (200 if "Settings saved" in resp.text else 400)
    return resp.text


async def test_control_the_refusal_escapes_the_camera_name(
    auth_client: AsyncClient, cameras: tuple[Camera, Camera]
) -> None:
    text = await _clear_location(auth_client)
    assert "Settings not saved" in text
    assert HOSTILE not in text
    assert "&lt;img" in text


async def test_a_refused_save_changes_nothing(
    auth_client: AsyncClient, db: AsyncSession, cameras: tuple[Camera, Camera]
) -> None:
    text = await _clear_location(auth_client, reactivate_cameras="off")
    assert "Settings not saved" in text
    await db.refresh(cameras[1])
    assert cameras[1].is_active is False


@pytest.mark.parametrize("day", [13, 14])
async def test_the_card_is_off_at_night(
    auth_client: AsyncClient,
    cameras: tuple[Camera, Camera],
    monkeypatch: pytest.MonkeyPatch,
    day: int,
) -> None:
    """21:00 in Chicago, two hours after sunset. The 13th is the control."""
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", "America/Chicago")

    class Night(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return datetime(2026, 9, day + 1, 2, tzinfo=UTC)

    monkeypatch.setattr(
        importlib.import_module("app.services.views.cameras_view_service"),
        "datetime",
        Night,
    )
    card = await auth_client.get(
        app.url_path_for("cameras.camera_card_partial", camera_safe_name="solar")
    )
    assert "Off until" in card.text


async def test_control_a_viewer_neither_sees_nor_changes_the_times_or_the_place(
    client: AsyncClient, db: AsyncSession, cameras: tuple[Camera, Camera]
) -> None:
    await user_crud.create_user(
        db, username="times-viewer", password="a-long-enough-password", is_admin=False
    )
    await db.flush()
    await client.post(
        "/login",
        data={"username": "times-viewer", "password": "a-long-enough-password"},
    )
    saved = await client.post(
        app.url_path_for("cameras.save_camera_settings", camera_id="solar"),
        data={"capture_times": "all_day"},
    )
    assert saved.status_code == 403
    placed = await client.post(
        app.url_path_for("cameras.save_fetch_settings"),
        data={**FETCH_FORM, "latitude": "1", "longitude": "1"},
    )
    assert placed.status_code == 403
    for name, params in (
        ("cameras.cameras_page", {}),
        ("cameras.camera_panel", {"camera_id": "solar"}),
        ("cameras.camera_card_partial", {"camera_safe_name": "solar"}),
        ("cameras.camera_settings_panel", {"camera_id": "solar"}),
        ("cameras.fetch_settings_panel", {}),
        ("system.system_page", {}),
    ):
        page = await client.get(app.url_path_for(name, **params))
        assert "41.88" not in page.text, name
        assert "87.63" not in page.text, name


async def _save_times(client: AsyncClient, start: str, end: str, every: str) -> str:
    resp = await client.post(
        app.url_path_for("cameras.save_camera_settings", camera_id="solar"),
        data={
            "is_active": "true",
            "enabled_intervals": every,
            "capture_times": "fixed",
            "capture_start": start,
            "capture_end": end,
        },
    )
    return resp.text


@pytest.mark.parametrize("every", ["60", "3600"])
async def test_saved_times_take_at_least_one_picture_a_day(
    auth_client: AsyncClient,
    db: AsyncSession,
    cameras: tuple[Camera, Camera],
    every: str,
) -> None:
    """12:05 to 12:50, every minute (control) and every hour: no hour starts in it."""
    text = await _save_times(auth_client, "12:05", "12:50", every)
    if every == "3600":
        assert "longest interval (3600 seconds)" in text
        await db.refresh(cameras[0])
        assert cameras[0].capture_times is CaptureTimesKind.SOLAR
        return
    assert "Settings saved" in text
    await db.refresh(cameras[0])
    times = CaptureTimes.of(cameras[0], latitude=None, longitude=None)
    first = int(datetime(2026, 6, 1, tzinfo=UTC).timestamp())
    assert times.due_count(first, first + 7 * 86400, int(every)) > 0
