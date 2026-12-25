"""A camera's model, firmware and address come from Protect's signed-in API, and only when it gives them."""

import asyncio
import functools
import json
import time
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.camera_manager import Camera as ApiCamera
from app.clients.camera_manager import CameraManager
from app.clients.protect_client import CameraDetails, ProtectClient
from app.core import config
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.crud.user_crud import user_crud
from app.models import Camera
from app.services.core.settings_core_service import SettingsCoreService
from app.web.main import app
from app.workers import fetch_service as fetch_module
from app.workers.fetch_service import FetchService

Details = tuple[str | None, str | None, str | None]
KNOWN = {
    "id": "gate",
    "marketName": "G5 Bullet",
    "firmwareVersion": "5.6.27",
    "host": "192.0.2.7",
}


class _Protect:
    """Protect's signed-in API: a login, and a bootstrap the test sets."""

    def __init__(self) -> None:
        self.login = 200
        self.bootstrap: httpx.Response | Exception = httpx.Response(
            200, json={"cameras": [KNOWN]}
        )
        self.asked: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request.url.path)
        if request.url.path == "/api/auth/login":
            sent = json.loads(request.content)
            assert sent == {"username": "u", "password": "secret-p"}
            return httpx.Response(self.login, json=sent)
        if isinstance(self.bootstrap, Exception):
            raise self.bootstrap
        return self.bootstrap


@pytest.fixture
def protect(monkeypatch: pytest.MonkeyPatch) -> _Protect:
    answers = _Protect()
    monkeypatch.setattr(
        "app.clients.protect_client.httpx.AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(answers)),
    )
    return answers


async def _install(
    durable_db: async_sessionmaker[AsyncSession],
    *,
    username: str | None = "u",
    password: str | None = "secret-p",
    verify_ssl: bool = False,
) -> FetchService:
    """A camera whose earlier details are stored, and the Protect login."""
    async with durable_db() as db:
        settings = await fetch_settings_crud.get_settings(db)
        settings.base_url = "https://console.invalid/v1"
        settings.username, settings.password = username, password
        settings.verify_ssl = verify_ssl
        db.add(
            Camera(
                camera_id="gate",
                name="Gate",
                safe_name="Gate",
                market_name="earlier",
                firmware_version="earlier",
                host="earlier",
            )
        )
        await db.commit()
    return FetchService()


async def _stored(durable_db: async_sessionmaker[AsyncSession]) -> list[Details]:
    async with durable_db() as db:
        rows = await db.execute(
            select(Camera.market_name, Camera.firmware_version, Camera.host)
        )
        return [(row[0], row[1], row[2]) for row in rows]


EARLIER: list[Details] = [("earlier", "earlier", "earlier")]


async def test_the_details_are_stored(
    durable_db: async_sessionmaker[AsyncSession], protect: _Protect
) -> None:
    service = await _install(durable_db)

    await service._update_camera_details()

    assert await _stored(durable_db) == [("G5 Bullet", "5.6.27", "192.0.2.7")]


@pytest.mark.parametrize(
    ("username", "password"), [(None, "secret-p"), ("u", None), (None, None)]
)
async def test_without_a_login_protect_is_not_asked_and_nothing_is_shown(
    durable_db: async_sessionmaker[AsyncSession],
    protect: _Protect,
    username: str | None,
    password: str | None,
) -> None:
    service = await _install(durable_db, username=username, password=password)

    await service._update_camera_details()

    assert protect.asked == []
    assert await _stored(durable_db) == [(None, None, None)]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ConnectError("down"),
        httpx.Response(500, text="no"),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, text="[" * 200_000),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={"cameras": None}),
        httpx.Response(200, json={"cameras": [None, {"id": 5}, {"marketName": "x"}]}),
    ],
)
async def test_a_bad_answer_changes_nothing(
    durable_db: async_sessionmaker[AsyncSession],
    protect: _Protect,
    answer: httpx.Response | Exception,
) -> None:
    protect.bootstrap = answer
    service = await _install(durable_db)

    await service._update_camera_details()

    assert await _stored(durable_db) == EARLIER


async def test_a_refused_login_changes_nothing(
    durable_db: async_sessionmaker[AsyncSession],
    protect: _Protect,
    caplog: pytest.LogCaptureFixture,
) -> None:
    protect.login = 401
    service = await _install(durable_db)

    await service._update_camera_details()

    assert await _stored(durable_db) == EARLIER
    assert protect.asked == ["/api/auth/login"]
    # The stand-in repeats what it was sent
    assert "secret-p" not in caplog.text


async def test_cameras_not_stored_here_are_passed_over(
    durable_db: async_sessionmaker[AsyncSession], protect: _Protect
) -> None:
    listed = [{"id": "\ud800"}, {"id": "other"}, KNOWN]
    protect.bootstrap = httpx.Response(200, content=json.dumps({"cameras": listed}))
    service = await _install(durable_db)

    await service._update_camera_details()

    assert await _stored(durable_db) == [("G5 Bullet", "5.6.27", "192.0.2.7")]


async def test_a_console_that_hangs_is_given_up_on(
    durable_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hang(_: ProtectClient) -> dict[str, CameraDetails]:
        await asyncio.sleep(60)
        return {}

    monkeypatch.setattr(ProtectClient, "get_camera_details", hang)
    monkeypatch.setattr(fetch_module, "DETAILS_TIMEOUT_SECONDS", 0.05)
    service = await _install(durable_db)
    started = time.monotonic()

    await service._update_camera_details()

    assert time.monotonic() - started < 10
    assert await _stored(durable_db) == EARLIER


@pytest.mark.parametrize("listed", [True, False])
async def test_saving_the_settings_asks_unless_the_console_is_down(
    durable_db: async_sessionmaker[AsyncSession],
    protect: _Protect,
    monkeypatch: pytest.MonkeyPatch,
    listed: bool,
) -> None:
    async def refresh(manager: CameraManager, force: bool = False) -> list[ApiCamera]:
        if not listed:
            raise httpx.ConnectError("down")
        camera = ApiCamera.from_api_response({"id": "gate", "name": "Gate"})
        assert camera is not None
        manager.cameras = [camera]
        return manager.cameras

    monkeypatch.setattr(CameraManager, "refresh_cameras", refresh)
    service = await _install(durable_db)

    assert await service.sync_cameras() == (1 if listed else -1)

    assert await _stored(durable_db) == (
        [("G5 Bullet", "5.6.27", "192.0.2.7")] if listed else EARLIER
    )


async def test_odd_details_are_left_out_or_cut_to_size(
    durable_db: async_sessionmaker[AsyncSession], protect: _Protect
) -> None:
    protect.bootstrap = httpx.Response(
        200,
        content=json.dumps(
            {
                "cameras": [
                    {
                        "id": "gate",
                        "marketName": "\ud800" + "m" * 99,
                        "firmwareVersion": 5,
                        "host": "",
                    }
                ]
            }
        ),
    )
    service = await _install(durable_db)

    await service._update_camera_details()

    assert await _stored(durable_db) == [("?" + "m" * 63, None, None)]


@pytest.mark.parametrize(
    ("since", "asks"),
    [(None, True), (60, False), (fetch_module.DETAILS_EVERY_SECONDS, True)],
)
async def test_protect_is_asked_at_the_start_and_once_an_hour(
    durable_db: async_sessionmaker[AsyncSession],
    protect: _Protect,
    monkeypatch: pytest.MonkeyPatch,
    since: int | None,
    asks: bool,
) -> None:
    service = await _install(durable_db)
    service._current_base_url = "https://console.invalid/v1"
    service._last_details = None if since is None else time.monotonic() - since

    async def then_stop() -> list[int]:
        service.running = False
        return service.intervals

    monkeypatch.setattr(config, "SETTINGS_RELOAD_INTERVAL", 0)
    monkeypatch.setattr(service, "_load_intervals_from_db", then_stop)
    service.running = True
    await service._monitor_interval_changes()

    assert bool(protect.asked) is asks
    protect.asked.clear()

    service.running = True
    await service._monitor_interval_changes()

    assert protect.asked == []


async def test_a_refused_login_is_not_repeated_on_the_next_check(
    durable_db: async_sessionmaker[AsyncSession],
    protect: _Protect,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    protect.login = 401
    service = await _install(durable_db)
    service._current_base_url = "https://console.invalid/v1"

    async def then_stop() -> list[int]:
        service.running = False
        return service.intervals

    monkeypatch.setattr(config, "SETTINGS_RELOAD_INTERVAL", 0)
    monkeypatch.setattr(service, "_load_intervals_from_db", then_stop)
    for _ in range(2):
        service.running = True
        await service._monitor_interval_changes()

    assert protect.asked == ["/api/auth/login"]


@pytest.mark.parametrize("verify_ssl", [True, False])
async def test_the_certificate_is_checked_as_the_settings_say(
    durable_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    verify_ssl: bool,
) -> None:
    asked_with: list[bool] = []

    async def details(client: ProtectClient) -> dict[str, CameraDetails]:
        asked_with.append(client.verify_ssl)
        return {}

    monkeypatch.setattr(ProtectClient, "get_camera_details", details)
    service = await _install(durable_db, verify_ssl=verify_ssl)

    await service._update_camera_details()

    assert asked_with == [verify_ssl]


async def test_a_database_failure_is_kept_in(
    durable_db: async_sessionmaker[AsyncSession],
    protect: _Protect,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail(*_: object) -> list[str]:
        raise OperationalError("select", {}, Exception("locked"))

    monkeypatch.setattr(fetch_module.camera_crud, "list_camera_ids", fail)
    service = await _install(durable_db)

    await service._update_camera_details()

    assert await _stored(durable_db) == EARLIER


@pytest.mark.parametrize(
    "removed",
    [
        {"username": None},
        {"password": None},
        {"base_url": None},
        {"username": None, "password": None, "api_key": None},
        {"username": None, "password": None, "base_url": None},
    ],
)
async def test_removing_the_login_clears_the_details_with_the_save(
    durable_db: async_sessionmaker[AsyncSession], removed: dict[str, Any]
) -> None:
    await _install(durable_db)

    async with durable_db() as db:
        await SettingsCoreService(db).save_fetch_settings_durable(removed)

    assert await _stored(durable_db) == [(None, None, None)]


async def test_a_save_that_keeps_the_login_keeps_the_details(
    durable_db: async_sessionmaker[AsyncSession],
) -> None:
    await _install(durable_db)

    async with durable_db() as db:
        await SettingsCoreService(db).save_fetch_settings_durable({"max_retries": 4})

    assert await _stored(durable_db) == EARLIER


async def test_a_login_in_the_environment_keeps_the_details(
    durable_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _install(durable_db, username=None, password=None)
    monkeypatch.setattr(config, "UNIFI_PROTECT_USERNAME", "u")
    monkeypatch.setattr(config, "UNIFI_PROTECT_PASSWORD", "secret-p")

    async with durable_db() as db:
        await SettingsCoreService(db).save_fetch_settings_durable({"max_retries": 4})

    assert await _stored(durable_db) == EARLIER


@pytest.mark.parametrize(
    ("change", "stored"),
    [
        ({"username": None, "password": None}, (None, None, None)),
        ({"username": "another"}, ("earlier", "earlier", "earlier")),
    ],
)
async def test_a_check_under_way_when_the_login_changes_writes_nothing(
    durable_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
    stored: Details,
) -> None:
    async def while_it_answers(_: ProtectClient) -> dict[str, CameraDetails]:
        async with durable_db() as db:
            await SettingsCoreService(db).save_fetch_settings_durable(change)
        return {"gate": CameraDetails("G5 Bullet", "5.6.27", "192.0.2.7")}

    monkeypatch.setattr(ProtectClient, "get_camera_details", while_it_answers)
    service = await _install(durable_db)

    await service._update_camera_details()

    assert await _stored(durable_db) == [stored]


async def test_a_login_added_while_the_details_are_being_cleared_keeps_them(
    durable_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    service = await _install(durable_db, username=None)
    read = SettingsCoreService.get_protect_credentials
    reads: list[object] = []

    async def added_after_the_first_read(
        settings: SettingsCoreService,
    ) -> tuple[str, str, str, bool]:
        found = await read(settings)
        reads.append(found)
        return found if len(reads) == 1 else (found[0], "u", *found[2:])

    monkeypatch.setattr(
        SettingsCoreService, "get_protect_credentials", added_after_the_first_read
    )

    await service._update_camera_details()

    assert await _stored(durable_db) == EARLIER


@pytest.mark.parametrize("known", [True, False])
async def test_the_pages_show_what_is_known(
    auth_client: AsyncClient, db: AsyncSession, known: bool
) -> None:
    details: dict[str, Any] = (
        {
            "market_name": "G5 Bullet",
            "firmware_version": "5.6.27",
            "host": "192.0.2.7",
        }
        if known
        else {}
    )
    db.add(Camera(camera_id="gate", name="Gate", safe_name="Gate", **details))
    await db.flush()

    page = (
        await auth_client.get(
            app.url_path_for("cameras.camera_detail_page", camera_safe_name="Gate")
        )
    ).text
    panels = [
        (await auth_client.get(app.url_path_for(name, camera_id="gate"))).text
        for name in ("cameras.camera_panel", "cameras.camera_settings_panel")
    ]

    assert ("G5 Bullet" in page) is known
    for panel in panels:
        for value, label in (
            ("G5 Bullet", "Model"),
            ("5.6.27", "Firmware"),
            ("192.0.2.7", "IP Address"),
        ):
            assert (value in panel) is known
            assert (label in panel) is known


async def test_the_address_is_for_administrators(
    client: AsyncClient, db: AsyncSession
) -> None:
    await user_crud.create_user(
        db, username="details-viewer", password="a-long-enough-password", is_admin=False
    )
    db.add(
        Camera(
            camera_id="gate",
            name="Gate",
            safe_name="Gate",
            market_name="G5 Bullet",
            host="192.0.2.7",
        )
    )
    await db.flush()
    await client.post(
        "/login",
        data={"username": "details-viewer", "password": "a-long-enough-password"},
    )

    panel = (
        await client.get(app.url_path_for("cameras.camera_panel", camera_id="gate"))
    ).text

    assert "G5 Bullet" in panel
    assert "192.0.2.7" not in panel
