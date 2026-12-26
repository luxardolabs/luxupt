"""Round three: ordinary saves over each stored kind, reactivation, health, viewers, the card."""

import re
from datetime import UTC, datetime, time, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.crud.user_crud import user_crud
from app.models.camera_model import Camera
from app.models.enum_model import CaptureTimesKind
from app.services.core.health_core_service import HealthCoreService
from app.utils.capture_times import CaptureTimes
from app.utils.timezones import to_display
from app.web.main import app
from app.workers.nightly_timelapse_service import NightlyTimelapseService
from tests.integration import test_nightly_attacks as nightly
from tests.integration.test_settings_save_validation import FETCH_FORM

K = CaptureTimesKind
protect = nightly.protect
encoder = nightly.encoder
FORM = {"capture_method": "auto", "rtsp_quality": "high", "is_active": "true"}
STORED = {
    "all-day": {},
    "fixed": {
        "capture_times": K.FIXED,
        "capture_start": time(8),
        "capture_end": time(17),
    },
    "solar": {"capture_times": K.SOLAR, "minutes_before_sunrise": 0},
    "fixed-incomplete": {"capture_times": K.FIXED, "capture_start": time(8)},
    "fixed-short": {
        "capture_times": K.FIXED,
        "capture_start": time(12, 5),
        "capture_end": time(12, 50),
        "enabled_intervals": [3600],
    },
}


async def _add(db: AsyncSession, name: str = "cam", **columns: object) -> Camera:
    row = Camera(
        **{
            "camera_id": name,
            "name": name,
            "safe_name": name,
            "is_active": True,
            "is_connected": True,
            "enabled_intervals": [60],
        }
        | columns
    )
    db.add(row)
    await db.flush()
    return row


async def _locate(db: AsyncSession) -> None:
    site = await fetch_settings_crud.get_settings(db)
    site.latitude, site.longitude = 41.88, -87.63
    await db.flush()


async def _save(client: AsyncClient, form: dict[str, str]) -> str:
    resp = await client.post(
        app.url_path_for("cameras.save_camera_settings", camera_id="cam"), data=form
    )
    assert resp.status_code == (200 if "Settings saved" in resp.text else 400)
    return resp.text


@pytest.mark.parametrize("kind", STORED)
@pytest.mark.parametrize("active", ["true", None])
async def test_the_method_and_the_toggle_save_over_each_stored_kind(
    auth_client: AsyncClient, db: AsyncSession, kind: str, active: str | None
) -> None:
    await _locate(db)
    camera = await _add(db, **STORED[kind])
    before = (camera.capture_times, camera.capture_start, camera.capture_end)
    minutes = camera.minutes_before_sunrise
    form = {
        "capture_method": "api",
        "rtsp_quality": "low",
        "enabled_intervals": "3600" if kind == "fixed-short" else "300",
        **({"is_active": active} if active else {}),
    }
    text = await _save(auth_client, form)
    await db.refresh(camera)
    assert (camera.capture_times, camera.capture_start, camera.capture_end) == before
    assert camera.minutes_before_sunrise == minutes
    if kind in ("fixed-incomplete", "fixed-short"):
        assert "Not saved" in text
        assert camera.is_active is True
        assert camera.capture_method == "auto"
    else:
        assert "Settings saved" in text
        assert camera.is_active is (active is not None)
        assert camera.enabled_intervals == [300]


@pytest.mark.parametrize("kind", STORED)
async def test_reactivation_keeps_the_times(
    auth_client: AsyncClient, db: AsyncSession, kind: str
) -> None:
    await _locate(db)
    camera = await _add(db, is_active=False, **STORED[kind])
    before = (camera.capture_times, camera.capture_start, camera.capture_end)
    resp = await auth_client.post(
        app.url_path_for("cameras.save_fetch_settings"),
        data={
            **FETCH_FORM,
            "latitude": "41.88",
            "longitude": "-87.63",
            "reactivate_cameras": "cam",
        },
    )
    assert "Settings saved" in resp.text
    await db.refresh(camera)
    assert camera.is_active is True
    assert (camera.capture_times, camera.capture_start, camera.capture_end) == before


@pytest.mark.parametrize("kind", ["fixed", " "], ids=["control", "blank-kind"])
async def test_a_blank_kind_does_not_skip_the_window_check(
    auth_client: AsyncClient, db: AsyncSession, kind: str
) -> None:
    """The stored kind is fixed, and a hand-made request sends a kind of spaces."""
    camera = await _add(db, **STORED["fixed"])
    await _save(
        auth_client,
        {
            **FORM,
            "enabled_intervals": "3600",
            "capture_times": kind,
            "capture_start": "12:05",
            "capture_end": "12:50",
        },
    )
    await db.refresh(camera)
    times = CaptureTimes.of(camera, latitude=None, longitude=None)
    first = int(datetime(2026, 6, 1, tzinfo=UTC).timestamp())
    assert camera.enabled_intervals is not None
    every = max(camera.enabled_intervals)
    assert times.due_count(first, first + 7 * 86400, every) > 0


@pytest.mark.parametrize("outside", [False, True], ids=["control", "outside"])
async def test_health_and_metrics_are_the_same_outside_every_window(
    client: AsyncClient, db: AsyncSession, outside: bool
) -> None:
    now = to_display(datetime.now(UTC))
    window = {
        "capture_times": K.FIXED,
        "capture_start": (now + timedelta(hours=2)).time(),
        "capture_end": (now + timedelta(hours=3)).time(),
    }
    for name in ("one", "two"):
        await _add(db, name, **(window if outside else {}))
    metrics = (await client.get("/metrics")).text
    for gauge in ("total", "active", "connected"):
        assert re.search(rf"^unifi_timelapse_cameras_{gauge} 2$", metrics, re.M)
    health = (await client.get("/health")).json()
    assert health["checks"]["database"]["status"] == "healthy"
    assert health["checks"]["nightly_timelapse"]["status"] == "healthy"
    assert (await client.get("/health/ready")).status_code == 200


@pytest.mark.parametrize("kind", STORED)
async def test_a_viewer_opens_every_camera_page(
    client: AsyncClient, db: AsyncSession, kind: str
) -> None:
    await _locate(db)
    await _add(db, **STORED[kind])
    await user_crud.create_user(
        db, username="viewer3", password="a-long-enough-password", is_admin=False
    )
    await db.flush()
    await client.post(
        "/login", data={"username": "viewer3", "password": "a-long-enough-password"}
    )
    for name, params in (
        ("cameras.cameras_page", {}),
        ("cameras.camera_list_partial", {}),
        ("cameras.camera_panel", {"camera_id": "cam"}),
        ("cameras.camera_card_partial", {"camera_safe_name": "cam"}),
    ):
        page = await client.get(app.url_path_for(name, **params))
        assert page.status_code == 200, name
        assert "cam" in page.text
        assert "41.88" not in page.text


@pytest.mark.parametrize("hours", [-1, 2], ids=["control-inside", "outside"])
async def test_a_camera_with_nothing_due_yet_is_not_shown_as_failing(
    auth_client: AsyncClient,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    hours: int,
) -> None:
    """Before today's window nothing is due: 0 of 0 is not a red 0.0%.

    Inside it (the control) a camera with no picture yet has every reason to look wrong.
    """
    behind = datetime.now(UTC).hour - 12
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", f"Etc/GMT{behind:+d}")
    now = to_display(datetime.now(UTC))
    await _add(
        db,
        capture_times=K.FIXED,
        capture_start=(now + timedelta(hours=hours)).time(),
        capture_end=(now + timedelta(hours=hours + 3)).time(),
    )
    page = (await auth_client.get(app.url_path_for("cameras.cameras_page"))).text
    assert ("Off until" in page) is (hours > 0)
    red = re.search(r'text-danger-400"?>\s*0\.0%', page) is not None
    assert red is (hours < 0)


@pytest.mark.parametrize("frames", [6, 1, 0], ids=["control", "one", "none"])
async def test_a_night_with_few_or_no_pictures_is_dealt_with_once(
    durable_db: nightly.Maker,
    protect: object,
    encoder: object,
    monkeypatch: pytest.MonkeyPatch,
    frames: int,
) -> None:
    monkeypatch.setattr(nightly, "FRAMES", frames)
    due = await nightly._setup(durable_db, captured=(1,) if frames else ())
    await nightly._all_ticks(NightlyTimelapseService())
    videos = await nightly._videos(durable_db)
    assert [text for _, text in videos] == ([f"{frames} frames"] if frames else [])
    # The set-up's run is an hour late, which is reported once whatever the frames
    errors = await nightly._errors(durable_db)
    assert len(errors) == 1
    assert "did not run or finish" in errors[0]
    assert await nightly._settled(durable_db) >= due
    async with durable_db() as db:
        check = await HealthCoreService().check_nightly_timelapse(db)
    assert check["status"] == "healthy"
