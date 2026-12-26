"""Round 2 attacks on the kept session secret, the device-cookie cut-off and the documented proxy.

Each `test_*` states what should hold; a `test_control_*` is the same attack where it does hold.
"""

import os
import secrets
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.core import config, session_secret
from app.crud.user_crud import user_crud
from app.db.database import get_db_context
from app.services.core import admin_bootstrap_core_service as core
from app.services.core.admin_bootstrap_core_service import AdminBootstrapCoreService
from app.services.core.user_core_service import UserCoreService
from app.utils.password_hash import hash_password
from app.web import auth
from app.web.main import app
from app.web.rate_limit import limiter
from tests.user_form import user_fingerprint

PASSWORD = "the-owners-long-password"
TEMPORARY = "an-admin-chosen-password"


class Clock:
    """The throttle's clock, moved by the test."""

    def __init__(self) -> None:
        self.now = time.monotonic()
        self.waits: list[float] = []

    def monotonic(self) -> float:
        return self.now

    @staticmethod
    def time() -> float:
        return time.time()


async def _forget_expired(fake: Clock, db: AsyncSession) -> None:
    """Move past every count's window, so the store drops them all as it takes the next one."""
    fake.now += 2 * core.SIGN_IN_ACCOUNT_WINDOW_SECONDS
    await core.sign_in_reserve(db, "sweep")
    await core.sign_in_cleared(db, "sweep")
    if await core.sign_in_count_reserve("sweep", "sweep"):
        await core.sign_in_count_released("sweep", "sweep")


async def locked(user_id: int) -> bool:
    """Whether the account takes no attempt now."""
    key = f"account:{user_id}"
    if await core.sign_in_count_reserve(key, "probe"):
        await core.sign_in_count_released(key, "probe")
        return False
    return True


async def account_id(username: str) -> int:
    async with get_db_context() as session:
        user = await user_crud.get_by_username(session, username)
    assert user
    return user.id


@pytest.fixture
async def clock(
    monkeypatch: pytest.MonkeyPatch, db: AsyncSession
) -> AsyncIterator[Clock]:
    fake = Clock()

    async def waited(
        self: AdminBootstrapCoreService, db: AsyncSession, key: str, wait: float
    ) -> bool:
        fake.waits.append(wait)
        return wait <= core.SIGN_IN_MAX_DELAY_SECONDS

    monkeypatch.setattr(core, "time", fake)
    monkeypatch.setattr(AdminBootstrapCoreService, "_waited", waited)
    await _forget_expired(fake, db)
    yield fake
    await _forget_expired(fake, db)


def as_site(monkeypatch: pytest.MonkeyPatch, port: int, secret: str) -> None:
    """Answer as the site on `port`. The cookie's name is made at import, so it is made again here
    from the app's own: a name without the port stays the same for both sites."""
    name = core.DEVICE_COOKIE_NAME.replace(str(config.WEB_PORT), str(port))
    monkeypatch.setattr(core, "DEVICE_COOKIE_NAME", name)
    monkeypatch.setattr(auth, "DEVICE_COOKIE_NAME", name)
    monkeypatch.setattr(config, "WEB_PORT", port)
    monkeypatch.setattr(config, "WEB_SESSION_SECRET", secret)


@asynccontextmanager
async def browser(peer: str) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app, client=(peer, 40000)),
        base_url="https://test",
        headers={"X-Real-IP": peer},
    ) as client:
        yield client


async def sign_in(
    client: AsyncClient, username: str, password: str, origin: str = ""
) -> int:
    limiter.reset()
    resp = await client.post(
        f"{origin}/login", data={"username": username, "password": password}
    )
    return resp.status_code


async def stranger_locks(clock: Clock, username: str) -> None:
    """One visitor, one address, five guesses a minute, until the account's lockout starts."""
    user_id = await account_id(username)
    async with browser("203.0.113.9") as attacker:
        for _ in range(1000):
            await sign_in(attacker, username, "wrong-guess")
            clock.now += 12
            if await locked(user_id):
                clock.now += 3600  # an hour after the guessing stopped
                return
    pytest.fail("the lockout never started")


# ── 1. a stranger locking a user out ─────────────────────────────────────────────────────────────
async def test_two_instances_on_one_host_keep_each_others_trusted_browser(
    clock: Clock, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """docs/configuration.md's multi-site install: one host, two ports, two data folders.
    Cookies ignore the port, so each site's device cookie carries it in its name."""
    home, office = "h" * 43, "o" * 43
    await user_crud.create_user(db, username="b2-sites", password=PASSWORD)
    await db.commit()
    async with browser("198.51.100.40") as owner:
        as_site(monkeypatch, 8081, home)
        assert await sign_in(owner, "b2-sites", PASSWORD, "https://test:8081") == 302
        as_site(monkeypatch, 8082, office)
        assert await sign_in(owner, "b2-sites", PASSWORD, "https://test:8082") == 302

        as_site(monkeypatch, 8081, home)
        await stranger_locks(clock, "b2-sites")

        assert await sign_in(owner, "b2-sites", PASSWORD, "https://test:8081") == 302, (
            "signing in to the second instance erased the first one's trusted browser"
        )


async def test_control_one_instance_keeps_the_trusted_browser(
    clock: Clock, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "WEB_SESSION_SECRET", "h" * 43)
    await user_crud.create_user(db, username="b2-one-site", password=PASSWORD)
    await db.commit()
    async with browser("198.51.100.41") as owner:
        for _ in range(2):
            assert (
                await sign_in(owner, "b2-one-site", PASSWORD, "https://test:8081")
                == 302
            )
        await stranger_locks(clock, "b2-one-site")

        assert await sign_in(owner, "b2-one-site", PASSWORD, "https://test:8081") == 302


async def test_an_admins_reset_lets_the_user_in_during_a_strangers_lockout(
    clock: Clock, auth_client: AsyncClient, db: AsyncSession
) -> None:
    user = await user_crud.create_user(db, username="b2-reset", password=PASSWORD)
    await db.commit()
    async with browser("198.51.100.42") as own:
        assert await sign_in(own, "b2-reset", PASSWORD) == 302
        await stranger_locks(clock, "b2-reset")
        # The control: before the reset the trusted browser passes the lockout.
        assert await sign_in(own, "b2-reset", PASSWORD) == 302

        reset = await auth_client.post(
            str(app.url_path_for("system.update_user", user_id=user.id)),
            data={
                "username": "b2-reset",
                "user_fingerprint": user_fingerprint(user),
                "password": TEMPORARY,
                "confirm_password": TEMPORARY,
                "current_password": "test-password-123",
            },
        )
        assert reset.status_code == 200, reset.text[:300]

        assert await sign_in(own, "b2-reset", TEMPORARY) == 302, (
            "the admin's new password is refused from the browser that worked before the reset"
        )


async def test_control_the_recovery_reset_lets_the_user_in_during_the_lockout(
    clock: Clock, db: AsyncSession
) -> None:
    await user_crud.create_user(db, username="b2-recover", password=PASSWORD)
    await db.commit()
    await stranger_locks(clock, "b2-recover")
    temporary = await AdminBootstrapCoreService().reset_password(db, "b2-recover")
    await db.commit()

    async with browser("198.51.100.43") as own:
        assert await sign_in(own, "b2-recover", temporary) == 302


async def test_a_new_user_does_not_inherit_a_deleted_users_lockout(
    clock: Clock, db: AsyncSession
) -> None:
    """The admin's other remedy: delete the locked-out user and make them again."""
    old = await user_crud.create_user(db, username="b2-again", password=PASSWORD)
    old_id = old.id
    await db.commit()
    await stranger_locks(clock, "b2-again")
    await UserCoreService(db).delete(old_id)
    await db.commit()
    new = await UserCoreService(db).create("b2-again", TEMPORARY)
    new_id = new.id
    await db.commit()

    async with browser("198.51.100.44") as own:
        assert await sign_in(own, "b2-again", TEMPORARY) == 302, (
            f"the new user (id {new_id}) is refused for the deleted one's lockout (id {old_id})"
        )


async def test_control_a_new_user_with_no_lockout_signs_in(
    clock: Clock, db: AsyncSession
) -> None:
    await user_crud.create_user(db, username="b2-fresh", password=PASSWORD)
    await db.commit()
    async with browser("198.51.100.45") as own:
        assert await sign_in(own, "b2-fresh", PASSWORD) == 302


async def test_one_instances_device_cookie_is_not_trusted_by_another(
    clock: Clock, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two instances given one WEB_SESSION_SECRET: user N of one is trusted as user N of the other."""
    as_site(monkeypatch, 8081, "s" * 43)
    user = await user_crud.create_user(db, username="b2-visitor", password=PASSWORD)
    await db.commit()
    async with browser("198.51.100.46") as visitor:
        assert await sign_in(visitor, "b2-visitor", PASSWORD) == 302
        # The second instance's row with the same id: another person, made earlier.
        user.username = "b2-other-owner"
        user.password_hash = hash_password(TEMPORARY)
        db.add(user)
        await db.commit()
        # The visitor carries the first site's cookie over under the second's name.
        cookie = visitor.cookies[core.DEVICE_COOKIE_NAME]
        as_site(monkeypatch, 8082, "s" * 43)
        visitor.cookies.set(core.DEVICE_COOKIE_NAME, cookie)
        clock.waits.clear()
        for _ in range(12):
            assert await sign_in(visitor, "b2-other-owner", "wrong-guess") == 400

    assert max(clock.waits) > 0


# ── 2. a clock that moves ────────────────────────────────────────────────────────────────────────
# ── 3. the kept secret's file ────────────────────────────────────────────────────────────────────
@pytest.fixture
def kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("DATABASE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "WEB_SESSION_SECRET", "")
    monkeypatch.setattr(session_secret, "unsaved", [])
    return tmp_path / session_secret.KEPT_IN


def test_a_file_a_power_cut_left_zero_filled_is_replaced(kept: Path) -> None:
    kept.write_bytes(b"\0" * 43)

    assert session_secret.session_secret() != "\0" * 43


def test_a_file_that_is_not_text_does_not_stop_the_start(kept: Path) -> None:
    kept.write_bytes(b"\xff\xfe" * 20)

    assert len(session_secret.session_secret()) >= 32


def test_a_replaced_file_is_private(kept: Path) -> None:
    kept.write_text("")
    kept.chmod(0o644)

    session_secret.session_secret()

    assert kept.stat().st_mode & 0o077 == 0


def test_two_first_starts_agree_on_the_secret(
    kept: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second process starts between the first one's create and its write."""
    make = secrets.token_urlsafe
    second: list[str] = []

    def made(size: int) -> str:
        if not second:
            second.append("")
            second[0] = session_secret.session_secret()
        return make(size)

    monkeypatch.setattr(secrets, "token_urlsafe", made)

    first = session_secret.session_secret()

    assert first == second[0]


def test_control_the_migrate_command_makes_no_secret(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k != "WEB_SESSION_SECRET"}
    run = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "app/alembic.ini", "upgrade", "head"],
        env={**env, "DATABASE_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert run.returncode == 0, run.stderr[-2000:]
    assert (tmp_path / "timelapse.db").exists()
    assert not (tmp_path / session_secret.KEPT_IN).exists()


# ── 4. the documented proxy ──────────────────────────────────────────────────────────────────────
async def test_control_the_recipe_shows_the_visitor_and_not_a_forged_address() -> None:
    seen = FastAPI()

    @seen.get("/")
    async def who(request: Request) -> str:
        return request.client.host if request.client else ""

    # What uvicorn wraps the app in, with the recipe's FORWARDED_ALLOW_IPS.
    behind = ProxyHeadersMiddleware(seen, trusted_hosts="172.30.88.1")

    async def client_seen(peer: str, forwarded: str) -> str:
        async with AsyncClient(
            transport=ASGITransport(app=behind, client=(peer, 40000)),
            base_url="http://test",
        ) as client:
            resp = await client.get("/", headers={"X-Forwarded-For": forwarded})
        return str(resp.json())

    assert await client_seen("172.30.88.1", "203.0.113.5") == "203.0.113.5"
    assert await client_seen("172.30.88.1", "9.9.9.9, 203.0.113.5") == "203.0.113.5"
    assert await client_seen("172.30.88.7", "9.9.9.9") == "172.30.88.7"
