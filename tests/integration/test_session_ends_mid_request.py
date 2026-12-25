"""A password reset refuses the requests its old sessions already have open.

The session gate runs before a request's body arrives. A client may hold the body back across the
reset, and a complete request may wait for the write lock the reset holds.
"""

import asyncio
from collections.abc import AsyncIterator
from urllib.parse import urlencode

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.crud.user_crud import user_crud
from app.db.database import get_db_context
from app.models.api_key_model import ApiKey
from app.models.user_model import User
from app.services.core.admin_bootstrap_core_service import AdminBootstrapCoreService
from app.web.main import app
from app.web.rate_limit import limiter

PASSWORD = "a-long-enough-password"
NEW = "the-owners-own-password"
WRONG = "not-it-at-all-123"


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
            {
                "username": "intruder",
                "password": PASSWORD,
                "confirm_password": PASSWORD,
                "is_admin": "true",
            },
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
        assert answer != 401
        return
    assert answer == 401
    async with get_db_context(read_only=True) as db:
        assert await db.scalar(select(func.count()).select_from(User)) == 1
        assert await db.scalar(select(func.count()).select_from(ApiKey)) == 0
