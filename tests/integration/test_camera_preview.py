"""The camera card says when capture is off, and its preview shows a picture and saves nothing."""

import base64
import functools
import tempfile
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.crud.user_crud import user_crud
from app.models import Activity, Camera, Capture
from app.web.main import app
from app.web.rate_limit import PREVIEWS_PER_MINUTE

CAMERA_ID = "preview-camera"
PICTURE = b"\xff\xd8" + b"p" * 2000
PASSWORD = "a-long-enough-password"
CAPTURING = "Connected, capturing"
OFF = "Connected, capture is off"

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


def _picture(content_type: str = "image/jpeg") -> httpx.Response:
    return httpx.Response(200, content=PICTURE, headers={"Content-Type": content_type})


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

    assert page.index('id="camera-card-Gate"') < page.index('id="camera-card-Attic"')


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
    asked = console(_picture())

    response = await auth_client.get(_url())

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
        (httpx.ConnectError("refused"), "Network error"),
        (httpx.ReadTimeout("slow"), "Timeout"),
        (httpx.Response(500, text="no"), "HTTP 500"),
        (httpx.Response(400, json={"message": "<b>busy</b>"}), "&lt;b&gt;busy"),
        (_picture("text/html"), "Invalid content type"),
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

    response = await auth_client.get(_url())

    assert response.status_code == 200
    assert said in response.text
    assert "<img" not in response.text


async def test_a_disconnected_camera_is_not_asked(
    auth_client: AsyncClient, db: AsyncSession, camera: Camera, console: Console
) -> None:
    camera.is_connected = False
    await db.flush()
    asked = console(_picture())

    assert "Camera not connected" in (await auth_client.get(_url())).text
    assert asked == []


async def test_an_unknown_camera_is_not_found(auth_client: AsyncClient) -> None:
    response = await auth_client.get(_url())

    assert response.status_code == 404
    assert "Camera not found" in response.text


async def test_previews_are_limited(
    auth_client: AsyncClient, camera: Camera, console: Console
) -> None:
    asked = console(_picture())
    for _ in range(PREVIEWS_PER_MINUTE):
        assert (await auth_client.get(_url())).status_code == 200

    refused = await auth_client.get(_url())

    assert refused.status_code == 429
    assert refused.headers["Retry-After"] == "60"
    assert 'id="lightbox-backdrop"' in refused.text
    assert "Too many previews" in refused.text
    assert len(asked) == PREVIEWS_PER_MINUTE


async def test_only_an_administrator_gets_a_preview(
    auth_client: AsyncClient, viewer: AsyncClient, camera: Camera, console: Console
) -> None:
    asked = console(_picture())

    assert (await viewer.get(_url())).status_code == 403
    assert asked == []
    assert _url() not in await _card(viewer)
    assert _url() in await _card(auth_client)
