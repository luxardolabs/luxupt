"""The camera card says when capture is off, and its preview shows a picture and saves nothing."""

import asyncio
import base64
import functools
import io
import re
import tempfile
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.camera_manager import Camera as ApiCamera
from app.clients.camera_manager import (
    CameraManager,
    CameraManagerSettings,
    CaptureResult,
)
from app.core import config
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.crud.user_crud import user_crud
from app.models import Activity, Camera, Capture
from app.utils.timezones import business_day
from app.web.main import app
from app.web.rate_limit import PREVIEWS_PER_MINUTE, preview_allowed

CAMERA_ID = "preview-camera"
HX = {"HX-Request": "true"}
PASSWORD = "a-long-enough-password"
CAPTURING = "Connected, capturing"
OFF = "Connected, capture is off"


def _jpeg(width: int, height: int) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), "green").save(out, "JPEG")
    return out.getvalue()


PICTURE = _jpeg(1280, 720)
SMALL = _jpeg(640, 360)
FRAME = _jpeg(2688, 1512)


def _answer(content: bytes) -> httpx.Response:
    return httpx.Response(200, content=content, headers={"Content-Type": "image/jpeg"})


Console = Callable[[httpx.Response | Exception], list[httpx.Request]]


@pytest.fixture
async def camera(db: AsyncSession) -> Camera:
    row = Camera(
        camera_id=CAMERA_ID,
        name="Gate",
        safe_name="Gate",
        state="CONNECTED",
        is_connected=True,
        is_active=True,
        enabled_intervals=[60],
        supports_full_hd_snapshot=True,
    )
    db.add(row)
    settings = await fetch_settings_crud.get_settings(db)
    settings.enabled = True
    settings.intervals = [15, 60]
    settings.base_url = "https://console.invalid/proxy/protect/integration/v1"
    settings.api_key = "key"
    await db.flush()
    return row


@pytest.fixture
def console(monkeypatch: pytest.MonkeyPatch) -> Console:
    """Set what the Protect console answers; gives the requests it gets."""

    def answers(answer: httpx.Response | Exception) -> list[httpx.Request]:
        asked: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            asked.append(request)
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(
            "app.clients.camera_manager.httpx.AsyncClient",
            functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
        )
        return asked

    return answers


@pytest.fixture
async def viewer(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    await user_crud.create_user(
        db, username="preview-viewer", password=PASSWORD, is_admin=False
    )
    async with AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        await client.post(
            "/login", data={"username": "preview-viewer", "password": PASSWORD}
        )
        yield client


def _url() -> str:
    return str(app.url_path_for("cameras.camera_preview", camera_id=CAMERA_ID))


def _names_in(folder: Path) -> list[str]:
    return [path.name for path in folder.iterdir()]


async def _card(client: AsyncClient) -> str:
    path = app.url_path_for("cameras.camera_card_partial", camera_safe_name="Gate")
    return (await client.get(path)).text


async def test_a_camera_being_captured_pulses_green(
    auth_client: AsyncClient, camera: Camera
) -> None:
    card = await _card(auth_client)

    assert f'aria-label="{CAPTURING}"' in card
    assert "animate-ping" in card
    assert "Capture off" not in card


@pytest.mark.parametrize(
    "off", ["everywhere", "camera", "no interval", "other", "none"]
)
async def test_capture_turned_off_is_a_still_amber_dot(
    auth_client: AsyncClient, db: AsyncSession, camera: Camera, off: str
) -> None:
    if off == "everywhere":
        (await fetch_settings_crud.get_settings(db)).enabled = False
    elif off == "camera":
        camera.is_active = False
    else:
        # 300 is an interval that is not captured for any camera
        camera.enabled_intervals = {"no interval": [], "other": [300], "none": None}[
            off
        ]
    await db.flush()

    card = await _card(auth_client)

    assert f'aria-label="{OFF}"' in card
    assert "bg-warning-500" in card
    assert "animate-ping" not in card
    assert "Capture off" in card


Stream = Callable[[bytes | None], list[ApiCamera]]


@pytest.fixture
def stream(monkeypatch: pytest.MonkeyPatch) -> Stream:
    """Set the frame ffmpeg writes, None when it fails; gives the cameras it was started for."""

    def gives(frame: bytes | None) -> list[ApiCamera]:
        started: list[ApiCamera] = []

        async def capture(
            _: CameraManager,
            camera: ApiCamera,
            path: str,
            *args: int,
            **options: object,
        ) -> CaptureResult:
            started.append(camera)
            assert options["quality"] == "high"
            assert options["output_format"] == "jpg"
            if frame is not None:
                await asyncio.to_thread(Path(path).write_bytes, frame)
            return CaptureResult(
                success=frame is not None,
                camera_id=camera.id,
                camera_safe_name=camera.safe_name,
                timestamp=0,
                interval=0,
            )

        monkeypatch.setattr(CameraManager, "capture_snapshot_rtsp", capture)
        return started

    return gives


def _shown(picture: bytes) -> str:
    return f"data:image/jpeg;base64,{base64.b64encode(picture).decode()}"


async def test_a_small_snapshot_gives_way_to_a_frame_of_the_stream(
    auth_client: AsyncClient,
    db: AsyncSession,
    camera: Camera,
    console: Console,
    stream: Stream,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The stored state may be behind: the snapshot has just answered
    camera.is_connected = False
    await db.flush()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    console(_answer(SMALL))
    started = stream(FRAME)

    page = (await auth_client.get(_url(), headers=HX)).text

    assert _shown(FRAME) in page
    assert "2688 × 1512" in page
    assert "small snapshot" not in page
    assert [c.is_connected for c in started] == [True]
    assert _names_in(tmp_path) == []


async def test_a_large_snapshot_is_shown_at_once(
    auth_client: AsyncClient, camera: Camera, console: Console, stream: Stream
) -> None:
    console(_answer(PICTURE))
    started = stream(FRAME)

    page = (await auth_client.get(_url(), headers=HX)).text

    assert _shown(PICTURE) in page
    assert "1280 × 720" in page
    assert started == []


@pytest.mark.parametrize("frame", [None, b"not a picture"])
async def test_without_a_frame_the_small_snapshot_is_shown_and_says_so(
    auth_client: AsyncClient,
    camera: Camera,
    console: Console,
    stream: Stream,
    frame: bytes | None,
) -> None:
    console(_answer(SMALL))
    stream(frame)

    page = (await auth_client.get(_url(), headers=HX)).text

    assert _shown(SMALL) in page
    assert "640 × 360" in page
    assert "small snapshot" in page


async def test_without_a_temporary_folder_the_small_snapshot_is_shown(
    auth_client: AsyncClient,
    camera: Camera,
    console: Console,
    stream: Stream,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing"))
    console(_answer(SMALL))
    started = stream(FRAME)

    assert _shown(SMALL) in (await auth_client.get(_url(), headers=HX)).text
    assert started == []


async def test_a_frame_no_larger_than_the_snapshot_is_not_used(
    auth_client: AsyncClient, camera: Camera, console: Console, stream: Stream
) -> None:
    console(_answer(SMALL))
    stream(_jpeg(320, 180))

    page = (await auth_client.get(_url(), headers=HX)).text

    assert _shown(SMALL) in page
    assert "small snapshot" not in page


async def test_a_disconnected_camera_is_red_whatever_its_capture(
    auth_client: AsyncClient, db: AsyncSession, camera: Camera
) -> None:
    camera.is_connected = False
    camera.is_active = False
    await db.flush()

    card = await _card(auth_client)

    assert 'aria-label="Disconnected"' in card
    assert "bg-danger-500" in card


@pytest.mark.parametrize("route", ["cameras_page", "camera_list_partial"])
async def test_a_camera_turned_off_stays_on_the_page_after_the_others(
    auth_client: AsyncClient, db: AsyncSession, camera: Camera, route: str
) -> None:
    db.add(Camera(camera_id="a", name="Attic", safe_name="Attic", is_active=False))
    await db.flush()

    page = (await auth_client.get(app.url_path_for(f"cameras.{route}"))).text

    assert page.index(f'id="camera-card-{CAMERA_ID}"') < page.index(
        'id="camera-card-a"'
    )


@pytest.mark.parametrize("active", [True, False])
async def test_a_preview_shows_the_picture_and_saves_nothing(
    auth_client: AsyncClient,
    db: AsyncSession,
    camera: Camera,
    console: Console,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    active: bool,
) -> None:
    monkeypatch.setattr(config, "IMAGE_OUTPUT_PATH", tmp_path / "images")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    camera.is_active = active
    await db.flush()
    asked = console(_answer(PICTURE))

    response = await auth_client.get(_url(), headers=HX)

    assert response.status_code == 200
    assert f"data:image/jpeg;base64,{base64.b64encode(PICTURE).decode()}" in (
        response.text
    )
    assert response.headers["Cache-Control"] == "no-store"
    assert [r.url.path.rpartition("/v1")[2] for r in asked] == [
        f"/cameras/{CAMERA_ID}/snapshot"
    ]
    assert _names_in(tmp_path) == []
    for table in (Capture, Activity):
        rows = select(func.count()).select_from(table)
        if table is Activity:
            rows = rows.where(Activity.camera_id == CAMERA_ID)
        assert await db.scalar(rows) == 0


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (httpx.ConnectError("refused"), "could not be reached"),
        (httpx.ReadTimeout("slow"), "did not answer in time"),
        (httpx.Response(500, text="no"), "HTTP 500"),
        (httpx.Response(500, json=["no"]), "HTTP 500"),
        (httpx.Response(500, json={"message": None}), "HTTP 500"),
        (httpx.Response(400, json={"message": "<b>busy</b>"}), "&lt;b&gt;busy"),
        (_answer(b"<html>" * 500), "did not send a picture"),
        (_answer(PICTURE[: len(PICTURE) // 4]), "did not send a picture"),
        (_answer(PICTURE + b"p" * (20 * 1024 * 1024)), "too large"),
    ],
)
async def test_a_preview_that_fails_says_why(
    auth_client: AsyncClient,
    camera: Camera,
    console: Console,
    answer: httpx.Response | Exception,
    said: str,
) -> None:
    console(answer)

    response = await auth_client.get(_url(), headers=HX)

    assert response.status_code == 200
    assert said in response.text
    assert "<img" not in response.text


async def test_a_camera_last_seen_disconnected_is_asked_all_the_same(
    auth_client: AsyncClient, db: AsyncSession, camera: Camera, console: Console
) -> None:
    camera.is_connected = False
    await db.flush()
    asked = console(_answer(PICTURE))

    assert "data:image/jpeg" in (await auth_client.get(_url(), headers=HX)).text
    assert len(asked) == 1


async def test_an_answer_that_trickles_in_ends_at_the_time_limit(
    auth_client: AsyncClient,
    db: AsyncSession,
    camera: Camera,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def trickle() -> AsyncIterator[bytes]:
        for _ in range(100):
            yield b"p"
            await asyncio.sleep(0.1)

    (await fetch_settings_crud.get_settings(db)).request_timeout = 1
    await db.flush()
    monkeypatch.setattr(
        "app.clients.camera_manager.httpx.AsyncClient",
        functools.partial(
            httpx.AsyncClient,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, content=trickle())
            ),
        ),
    )

    started = time.monotonic()
    response = await auth_client.get(_url(), headers=HX)

    assert "did not answer in time" in response.text
    assert time.monotonic() - started < 5


async def test_a_key_with_an_impossible_character_says_so(
    auth_client: AsyncClient, db: AsyncSession, camera: Camera, console: Console
) -> None:
    (await fetch_settings_crud.get_settings(db)).api_key = "ke\u200by"
    await db.flush()
    console(_answer(PICTURE))

    response = await auth_client.get(_url(), headers=HX)

    assert response.status_code == 200
    assert "the saved API key has a character no key can have" in response.text


async def test_a_link_on_another_site_uses_up_no_preview(
    auth_client: AsyncClient, camera: Camera, console: Console
) -> None:
    asked = console(_answer(PICTURE))
    for _ in range(PREVIEWS_PER_MINUTE):
        followed = await auth_client.get(_url())
        assert followed.status_code == 303
        assert followed.headers["Location"] == app.url_path_for("cameras.cameras_page")
    assert asked == []

    assert (await auth_client.get(_url(), headers=HX)).status_code == 200


async def test_an_unknown_camera_is_not_found(auth_client: AsyncClient) -> None:
    response = await auth_client.get(_url(), headers=HX)

    assert response.status_code == 404
    assert "Camera not found" in response.text


async def test_previews_are_limited(
    auth_client: AsyncClient, camera: Camera, console: Console
) -> None:
    asked = console(_answer(PICTURE))
    for _ in range(PREVIEWS_PER_MINUTE):
        assert (await auth_client.get(_url(), headers=HX)).status_code == 200

    refused = await auth_client.get(_url(), headers=HX)

    assert refused.status_code == 429
    assert refused.headers["Retry-After"] == "60"
    assert 'id="lightbox-backdrop"' in refused.text
    assert "Too many previews" in refused.text
    assert len(asked) == PREVIEWS_PER_MINUTE
    # Another account has its own
    assert preview_allowed("someone-else")


async def test_only_an_administrator_gets_a_preview(
    auth_client: AsyncClient, viewer: AsyncClient, camera: Camera, console: Console
) -> None:
    asked = console(_answer(PICTURE))

    assert (await viewer.get(_url(), headers=HX)).status_code == 403
    assert asked == []
    assert _url() not in await _card(viewer)
    assert _url() in await _card(auth_client)


async def test_a_camera_that_is_off_shows_the_pictures_it_took_today(
    auth_client: AsyncClient, db: AsyncSession, camera: Camera
) -> None:
    camera.is_active = False
    now = datetime.now(UTC)
    for n, status in enumerate(["success", "success", "failed", "failed", "failed"]):
        db.add(
            Capture(
                camera_id=CAMERA_ID,
                camera_safe_name="Gate",
                timestamp=int(now.timestamp()) - n,
                capture_datetime=now,
                capture_date=business_day(now),
                interval=60,
                status=status,
                capture_method="api",
            )
        )
    await db.flush()

    page = (await auth_client.get(app.url_path_for("cameras.camera_list_partial"))).text

    today = page.split("<span>Today</span>")[1].split("</div>")[0]
    assert re.findall(r">\s*(\d+)\s*<", today) == ["2"]


@pytest.mark.parametrize("key", ["key ", "key\n", " key"])
def test_a_pasted_key_loses_its_space(key: str) -> None:
    settings = CameraManagerSettings(
        base_url="",
        api_key=key,
        verify_ssl=True,
        request_timeout=1,
        rate_limit=1,
        rate_limit_buffer=1,
        min_offset_seconds=0,
        max_offset_seconds=0,
        camera_refresh_interval=60,
    )

    assert settings.get_image_headers()["x-api-key"] == "key"
