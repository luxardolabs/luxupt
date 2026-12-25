"""A camera's model, firmware and address come from Protect's signed-in API, and only when it gives them."""

import functools
import json
import time
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import config
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.models import Camera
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
            assert json.loads(request.content) == {"username": "u", "password": "p"}
            return httpx.Response(self.login, json={})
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
    durable_db: async_sessionmaker[AsyncSession], *, username: str | None = "u"
) -> FetchService:
    """A camera whose earlier details are stored, and the Protect login."""
    async with durable_db() as db:
        settings = await fetch_settings_crud.get_settings(db)
        settings.base_url = "https://console.invalid/v1"
        settings.username, settings.password = username, "p"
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


async def test_without_a_login_protect_is_not_asked(
    durable_db: async_sessionmaker[AsyncSession], protect: _Protect
) -> None:
    service = await _install(durable_db, username=None)

    await service._update_camera_details()

    assert protect.asked == []


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ConnectError("down"),
        httpx.Response(500, text="no"),
        httpx.Response(200, text="<html>"),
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
    durable_db: async_sessionmaker[AsyncSession], protect: _Protect
) -> None:
    protect.login = 401
    service = await _install(durable_db)

    await service._update_camera_details()

    assert await _stored(durable_db) == EARLIER
    assert protect.asked == ["/api/auth/login"]


async def test_odd_details_are_left_out_or_cut_to_size(
    durable_db: async_sessionmaker[AsyncSession], protect: _Protect
) -> None:
    protect.bootstrap = httpx.Response(
        200,
        json={
            "cameras": [
                {"id": "gate", "marketName": "m" * 99, "firmwareVersion": 5, "host": ""}
            ]
        },
    )
    service = await _install(durable_db)

    await service._update_camera_details()

    assert await _stored(durable_db) == [("m" * 64, None, None)]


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
