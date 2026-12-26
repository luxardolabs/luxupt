"""A password reset refuses the requests its old sessions already have open.

The session gate runs before a request's body arrives. A client may hold the body back across the
reset, and a complete request may wait for the write lock the reset holds. A request the app refuses
anyway never waits for that lock.
"""

import asyncio
from collections.abc import AsyncIterator, Iterable, Iterator
from urllib.parse import urlencode

import pytest
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.crud.camera_crud import camera_crud
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.crud.user_crud import user_crud
from app.db.database import get_db_context
from app.models.api_key_model import ApiKey
from app.models.camera_model import Camera
from app.models.user_model import User
from app.services.core.admin_bootstrap_core_service import AdminBootstrapCoreService
from app.web.auth import require_admin, require_admin_locked
from app.web.main import app
from app.web.rate_limit import limiter
from app.workers.fetch_service import FetchService

PASSWORD = "a-long-enough-password"
NEW = "the-owners-own-password"
WRONG = "not-it-at-all-123"
NEW_ADMIN = {
    "username": "intruder",
    "password": PASSWORD,
    "confirm_password": PASSWORD,
    "is_admin": "true",
    "current_password": PASSWORD,
}


def _form(current: str) -> dict[str, str]:
    return {"current_password": current, "new_password": NEW, "confirm_password": NEW}


async def _login(client: AsyncClient, password: str) -> None:
    limiter.reset()
    answer = await client.post(
        "/login", data={"username": "owner", "password": password}
    )
    assert answer.status_code == 302, answer.text[:300]


async def _change(client: AsyncClient, current: str) -> int:
    limiter.reset()
    return (await client.post("/account/password", data=_form(current))).status_code


async def _signed_in_owner(client: AsyncClient, *, forced: bool) -> None:
    async with get_db_context() as db:
        await user_crud.create_user(
            db,
            username="owner",
            password=PASSWORD,
            is_admin=True,
            must_change_password=forced,
        )
    await _login(client, PASSWORD)


async def _reset() -> str:
    """What `python -m app.cli reset-password owner` runs, in its own transaction."""
    async with get_db_context() as db:
        return await AdminBootstrapCoreService().reset_password(db, "owner")


def _copy_of(client: AsyncClient) -> AsyncClient:
    other = AsyncClient(transport=ASGITransport(app=app), base_url="https://test")
    other.cookies.update(client.cookies)
    return other


class _Held:
    """Requests past the session gate, their bodies waiting for `send`."""

    def __init__(self, client: AsyncClient, path: str, form: dict[str, str]) -> None:
        self.client, self.path = client, path
        self.body = urlencode(form).encode()
        self.release = asyncio.Event()
        self.tasks: list[asyncio.Task[Response]] = []

    async def open(self, count: int) -> None:
        for _ in range(count):
            reading = asyncio.Event()
            self.tasks.append(asyncio.create_task(self._post(reading)))
            # the app is asking for the body
            await asyncio.wait_for(reading.wait(), 10)

    async def _post(self, reading: asyncio.Event) -> Response:
        async def body() -> AsyncIterator[bytes]:
            reading.set()
            await self.release.wait()
            yield self.body

        return await self.client.post(
            self.path,
            content=body(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

    async def send(self) -> list[int]:
        limiter.reset()
        self.release.set()
        return [answer.status_code for answer in await asyncio.gather(*self.tasks)]


async def test_guesses_held_open_across_a_reset_do_not_lock_the_new_password(
    client: AsyncClient, real_commits: None
) -> None:
    await _signed_in_owner(client, forced=True)
    async with _copy_of(client) as other:
        held = _Held(other, "/account/password", _form(WRONG))
        await held.open(5)
        temporary = await _reset()
        await _login(client, temporary)

        assert await held.send() == [401] * 5

    assert await _change(client, temporary) == 303


async def test_guesses_that_wait_for_the_resets_lock_do_not_lock_the_new_password(
    client: AsyncClient, durable_db: async_sessionmaker[AsyncSession]
) -> None:
    await _signed_in_owner(client, forced=True)
    limiter.reset()
    async with _copy_of(client) as other:
        async with durable_db() as db:
            temporary = await AdminBootstrapCoreService().reset_password(db, "owner")
            guesses = [
                asyncio.create_task(other.post("/account/password", data=_form(WRONG)))
                for _ in range(5)
            ]
            await asyncio.sleep(1)
            assert not any(guess.done() for guess in guesses)
            await db.commit()
        sent = [answer.status_code for answer in await asyncio.gather(*guesses)]

    assert sent == [401] * 5
    await _login(client, temporary)
    assert await _change(client, temporary) == 303


@pytest.mark.parametrize(
    ("path", "form"),
    [
        (
            "/system/users",
            NEW_ADMIN,
        ),
        ("/system/api-keys", {"name": "theirs", "all_cameras": "true"}),
        # a route that changes no credential
        ("/clips/settings", {"clip_retention_days": "1"}),
    ],
)
@pytest.mark.parametrize("reset", [False, True])
async def test_an_admin_request_held_open_across_a_reset_is_refused(
    client: AsyncClient,
    real_commits: None,
    path: str,
    form: dict[str, str],
    *,
    reset: bool,
) -> None:
    await _signed_in_owner(client, forced=False)
    async with _copy_of(client) as other:
        held = _Held(other, path, form)
        await held.open(1)
        if reset:
            await _reset()
        [answer] = await held.send()

    if not reset:
        assert answer == 200
        return
    assert answer == 401
    async with get_db_context(read_only=True) as db:
        assert await db.scalar(select(func.count()).select_from(User)) == 1
        assert await db.scalar(select(func.count()).select_from(ApiKey)) == 0


async def _viewer(client: AsyncClient) -> None:
    async with get_db_context() as db:
        await user_crud.create_user(
            db, username="owner", password=PASSWORD, is_admin=False
        )
    await _login(client, PASSWORD)


@pytest.mark.parametrize("reset", [False, True])
@pytest.mark.parametrize(
    ("path", "form"),
    [
        ("/system/users", NEW_ADMIN),
        ("/clips/settings", {"clip_retention_days": "1", "confirmed_days": "1"}),
        # saves in a transaction of its own
        (
            "/cameras/fetch-settings",
            {
                "username": "intruder",
                "password": "intruders-protect-password",
                "rtsp_output_format": "png",
            },
        ),
    ],
)
async def test_an_admin_save_that_waits_for_the_resets_lock_is_refused(
    client: AsyncClient,
    durable_db: async_sessionmaker[AsyncSession],
    path: str,
    form: dict[str, str],
    *,
    reset: bool,
) -> None:
    await _signed_in_owner(client, forced=False)
    async with durable_db() as db:
        if reset:
            await AdminBootstrapCoreService().reset_password(db, "owner")
        else:
            await user_crud.create_user(db, username="other", password=PASSWORD)
        save = asyncio.create_task(client.post(path, data=form))
        await asyncio.sleep(1)
        assert not save.done()
        await db.commit()
    answer = await save

    async with get_db_context(read_only=True) as db:
        settings = await fetch_settings_crud.get_settings(db)
        saved = (
            await user_crud.get_by_username(db, "intruder") is not None
            or settings.clip_retention_days == 1
            or settings.password == "intruders-protect-password"
        )
    assert (answer.status_code, saved) == ((401, False) if reset else (200, True))


async def test_capture_settings_write_nothing_after_the_console_call(
    client: AsyncClient, real_commits: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _signed_in_owner(client, forced=False)
    async with get_db_context() as db:
        db.add(
            Camera(camera_id="cam-1", name="Yard", safe_name="yard", is_active=False)
        )
    active_during_the_call: list[bool] = []

    async def console(_self: FetchService) -> int:
        async with get_db_context(read_only=True) as db:
            camera = await camera_crud.get_by_camera_id(db, "cam-1")
            assert camera is not None
            active_during_the_call.append(camera.is_active)
        return 1

    monkeypatch.setattr(FetchService, "sync_cameras", console)

    saved = await client.post(
        "/cameras/fetch-settings",
        data={
            "base_url": "https://console.invalid",
            "api_key": "a-key",
            "reactivate_cameras": "cam-1",
            "rtsp_output_format": "png",
        },
    )

    assert saved.status_code == 200
    assert active_during_the_call == [True]


async def test_a_read_only_user_is_refused_without_waiting_for_the_lock(
    client: AsyncClient, durable_db: async_sessionmaker[AsyncSession]
) -> None:
    await _viewer(client)
    async with durable_db() as db:
        await user_crud.create_user(db, username="other", password=PASSWORD)
        refused = await asyncio.wait_for(
            client.post("/system/users", data=NEW_ADMIN), 10
        )
        await db.commit()

    assert refused.status_code == 403


async def test_a_rate_limited_change_is_refused_without_waiting_for_the_lock(
    client: AsyncClient, durable_db: async_sessionmaker[AsyncSession]
) -> None:
    await _viewer(client)
    limiter.reset()
    for _ in range(5):
        await client.post("/account/password", data=_form(NEW))
    async with durable_db() as db:
        await user_crud.create_user(db, username="other", password=PASSWORD)
        refused = await asyncio.wait_for(
            client.post("/account/password", data=_form(NEW)), 10
        )
        await db.commit()

    assert refused.status_code == 429


@pytest.mark.parametrize("path", ["/system/users", "/cameras/fetch-settings"])
async def test_an_admin_demoted_while_the_body_is_held_is_forbidden(
    client: AsyncClient, real_commits: None, path: str
) -> None:
    await _signed_in_owner(client, forced=False)
    held = _Held(client, path, {**NEW_ADMIN, "rtsp_output_format": "png"})
    await held.open(1)
    async with get_db_context() as db:
        owner = await user_crud.get_by_username(db, "owner")
        assert owner is not None
        await user_crud.update_user(db, owner, is_admin=False)

    assert await held.send() == [403]


# These write in transactions of their own, or write nothing.
OWN_TRANSACTION = {
    "cameras.save_fetch_settings",
    "cameras.test_protect_connection",
    "cameras.detect_camera_capabilities",
    "system.start_backup",
}


def _routes(routes: Iterable[object]) -> Iterator[APIRoute]:
    # An included router sits in app.routes as one entry that holds its routes.
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        included = getattr(route, "original_router", None)
        if included is not None:
            yield from _routes(included.routes)


def _calls(dependant: Dependant) -> set[object]:
    return {dependant.call}.union(*(_calls(d) for d in dependant.dependencies))


def test_every_other_admin_change_reads_the_session_under_the_lock() -> None:
    changes = {
        route.name: _calls(route.dependant)
        for route in _routes(app.routes)
        if route.methods - {"GET", "HEAD"}
    }
    unlocked = {name for name, calls in changes.items() if require_admin in calls}
    locked = {name for name, calls in changes.items() if require_admin_locked in calls}

    assert unlocked == OWN_TRANSACTION
    assert {"system.create_user", "clips.delete_clip"} <= locked
