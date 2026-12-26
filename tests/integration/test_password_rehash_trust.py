"""A sign-in that replaces an old hash keeps trusted browsers trusted, and never undoes a password
change made at the same time."""

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Any

import pytest
from argon2 import PasswordHasher
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.user_model import User
from app.services.core import admin_bootstrap_core_service as core
from app.utils.password_hash import hash_password, needs_rehash, verify_password
from app.web.main import app
from app.web.rate_limit import limiter

Maker = async_sessionmaker[AsyncSession]
PW = "a-long-enough-password"
NEW = "another-long-enough-password"
OLDER = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1)


@asynccontextmanager
async def browser(device: str | None = None) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as ac:
        if device:
            ac.cookies.set(core.DEVICE_COOKIE_NAME, device)
        yield ac


async def sign_in(client: AsyncClient, password: str, name: str = "carol") -> int:
    limiter.reset()
    got = await client.post("/login", data={"username": name, "password": password})
    return got.status_code


async def add(
    maker: Maker, name: str, stored: str, *, admin: bool = False, must: bool = False
) -> int:
    async with maker() as s:
        user = User(
            username=name,
            password_hash=stored,
            is_admin=admin,
            must_change_password=must,
        )
        s.add(user)
        await s.commit()
        return user.id


async def row(maker: Maker, user_id: int) -> User:
    async with maker() as s:
        return (await s.scalars(select(User).where(User.id == user_id))).one()


async def age_hash(maker: Maker, user_id: int, password: str) -> None:
    """The stored hash as an older release made it; nothing else about the row moves."""
    async with maker() as s:
        await s.execute(
            update(User)
            .where(User.id == user_id)
            .values(password_hash=OLDER.hash(password))
        )
        await s.commit()


async def lock_out(user_id: int) -> None:
    """What a stranger's 100 wrong guesses leave behind."""
    for n in range(core.SIGN_IN_ACCOUNT_MAX_FAILURES):
        await core.sign_in_count_failed(f"account:{user_id}", f"guess-{n}")


async def test_a_trusted_browser_stays_trusted_and_a_revoked_one_refused(
    durable_db: Maker,
) -> None:
    uid = await add(durable_db, "carol", hash_password(PW))
    try:
        async with browser() as a, browser() as b, browser() as c:
            assert await sign_in(a, PW) == 302
            revoked = a.cookies[core.DEVICE_COOKIE_NAME]
            changed = await a.post(
                "/account/password",
                data={
                    "current_password": PW,
                    "new_password": NEW,
                    "confirm_password": NEW,
                },
            )
            assert changed.status_code == 303
            before = a.cookies[core.DEVICE_COOKIE_NAME]
            assert before != revoked
            cut_off = (await row(durable_db, uid)).devices_valid_after

            await age_hash(durable_db, uid, NEW)
            assert await sign_in(b, NEW) == 302  # the rehash
            during = b.cookies[core.DEVICE_COOKIE_NAME]
            after = await row(durable_db, uid)
            assert not needs_rehash(after.password_hash)
            assert after.devices_valid_after == cut_off

            await lock_out(uid)
            assert await sign_in(c, NEW) == 400  # an unknown browser is locked out
        for cookie, answer in ((before, 302), (during, 302), (revoked, 400)):
            async with browser(cookie) as again:
                assert await sign_in(again, NEW) == answer
        # and a trusted browser's own sign-in may be the one that rehashes
        await age_hash(durable_db, uid, NEW)
        async with browser(before) as again:
            assert await sign_in(again, NEW) == 302
        assert not needs_rehash((await row(durable_db, uid)).password_hash)
        async with browser(revoked) as again:
            assert await sign_in(again, NEW) == 400
    finally:
        core.sign_in_count_forgotten(uid)


def during_the_rehash(
    monkeypatch: pytest.MonkeyPatch, work: Callable[[], Coroutine[Any, Any, Any]]
) -> list[Any]:
    """Start `work` while the sign-in computes its new hash, under the write lock."""
    loop = asyncio.get_running_loop()
    started: list[Any] = []

    def slow(password: str) -> str:
        if not started:
            started.append(asyncio.run_coroutine_threadsafe(work(), loop))
            time.sleep(0.4)
        return hash_password(password)

    monkeypatch.setattr(core, "get_password_hash", slow)
    return started


def before_the_lock(
    monkeypatch: pytest.MonkeyPatch, work: Callable[[], Coroutine[Any, Any, Any]]
) -> list[Any]:
    """Run `work` whole between the sign-in's password check and its locked read."""
    loop = asyncio.get_running_loop()
    done: list[Any] = []

    def checking(password: str, stored: str) -> bool:
        right = verify_password(password, stored)
        if not done:
            done.append(None)
            done[0] = asyncio.run_coroutine_threadsafe(work(), loop).result(20)
        return right

    monkeypatch.setattr(core, "verify_password", checking)
    return done


@pytest.mark.parametrize("when", ["during", "before"])
async def test_a_users_own_change_racing_a_rehash_wins(
    durable_db: Maker, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    uid = await add(durable_db, "carol", hash_password(PW), admin=True)
    async with browser() as mine, browser() as other:
        assert await sign_in(mine, PW) == 302
        await age_hash(durable_db, uid, PW)

        async def change() -> int:
            got = await mine.post(
                "/account/password",
                data={
                    "current_password": PW,
                    "new_password": NEW,
                    "confirm_password": NEW,
                },
            )
            return got.status_code

        with monkeypatch.context() as patch:
            if when == "during":
                started = during_the_rehash(patch, change)
                assert await sign_in(other, PW) == 302
                answer = await asyncio.wait_for(asyncio.wrap_future(started[0]), 20)
            else:
                done = before_the_lock(patch, change)
                assert await sign_in(other, PW) == 400
                answer = done[0]
        assert answer == 303
        assert verify_password(NEW, (await row(durable_db, uid)).password_hash)
        ended = await other.get("/cameras")
        assert ended.status_code == 302
        assert ended.headers["location"] == "/login"
        assert await sign_in(other, PW) == 400
        assert await sign_in(other, NEW) == 302
