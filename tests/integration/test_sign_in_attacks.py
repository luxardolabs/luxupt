"""Attacks on the device cookie, the sign-in throttle's client address, the start check and the docs.

Each `test_*` states what should hold; a `test_control_*` is the same attack where it does hold.
"""

import os
import re
import sqlite3
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.camera_manager import CameraManager, CameraManagerSettings
from app.core import config
from app.crud.user_crud import user_crud
from app.db.database import get_db_context
from app.services.core import admin_bootstrap_core_service as core
from app.services.core.admin_bootstrap_core_service import (
    DEVICE_COOKIE_NAME,
    AdminBootstrapCoreService,
)
from app.web.main import app
from app.web.rate_limit import limiter
from tests.user_form import user_fingerprint

REPO = Path(__file__).resolve().parents[2]
PASSWORD = "the-owners-long-password"
TEMPORARY = "an-admin-chosen-password"
NEW = "another-long-enough-password"
GUESSES = 12
DOCKER_GATEWAY = "172.18.0.1"


class Clock:
    """The throttle's clock, moved by the test, so an hour of guessing takes seconds."""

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
        # What the real one answers, without sleeping: refused past the horizon, else checked.
        fake.waits.append(wait)
        return wait <= core.SIGN_IN_MAX_DELAY_SECONDS

    monkeypatch.setattr(core, "time", fake)
    monkeypatch.setattr(AdminBootstrapCoreService, "_waited", waited)
    await _forget_expired(fake, db)
    yield fake
    await _forget_expired(fake, db)


@asynccontextmanager
async def browser(peer: str, real_ip: str | None = None) -> AsyncIterator[AsyncClient]:
    """A browser whose TCP peer, as uvicorn reports it to the app, is `peer`."""
    headers = {"X-Real-IP": real_ip} if real_ip else {}
    async with AsyncClient(
        transport=ASGITransport(app=app, client=(peer, 40000)),
        base_url="https://test",
        headers=headers,
    ) as client:
        yield client


async def sign_in(client: AsyncClient, username: str, password: str) -> int:
    resp = await client.post(
        "/login", data={"username": username, "password": password}
    )
    return resp.status_code


async def guess_with_cookie(clock: Clock, username: str, cookie: str | None) -> float:
    """GUESSES wrong passwords from one address; the longest wait the throttle imposed."""
    clock.waits.clear()
    async with browser("203.0.113.66", "203.0.113.66") as attacker:
        if cookie:
            attacker.cookies.set(DEVICE_COOKIE_NAME, cookie)
        for _ in range(GUESSES):
            limiter.reset()
            assert await sign_in(attacker, username, "wrong-guess") == 400
    return max(clock.waits)


async def trusted_cookie(username: str, password: str) -> str:
    async with browser("198.51.100.7", "198.51.100.7") as own:
        limiter.reset()
        assert await sign_in(own, username, password) == 302
        cookie = own.cookies.get(DEVICE_COOKIE_NAME)
    assert cookie
    return cookie


# ── 1. a device cookie that outlives a reset, or works for another user ──────────────────────────
async def test_an_admins_password_reset_revokes_the_users_device_cookies(
    clock: Clock, auth_client: AsyncClient, db: AsyncSession
) -> None:
    user = await user_crud.create_user(db, username="adv-reset", password=PASSWORD)
    await db.commit()
    stolen = await trusted_cookie("adv-reset", PASSWORD)

    reset = await auth_client.post(
        str(app.url_path_for("system.update_user", user_id=user.id)),
        data={
            "username": "adv-reset",
            "user_fingerprint": user_fingerprint(user),
            "password": TEMPORARY,
            "confirm_password": TEMPORARY,
            "current_password": "test-password-123",
        },
    )
    assert reset.status_code == 200, reset.text[:300]

    assert await guess_with_cookie(clock, "adv-reset", stolen) > 0, (
        "a device cookie from before the admin's reset still skips the per-address throttle"
    )


async def test_control_the_recovery_reset_revokes_them(
    clock: Clock, db: AsyncSession
) -> None:
    await user_crud.create_user(db, username="adv-recover", password=PASSWORD)
    await db.commit()
    stolen = await trusted_cookie("adv-recover", PASSWORD)

    await AdminBootstrapCoreService().reset_password(db, "adv-recover")
    await db.commit()

    assert await guess_with_cookie(clock, "adv-recover", stolen) > 0


async def test_control_a_guesser_with_no_cookie_waits(
    clock: Clock, db: AsyncSession
) -> None:
    await user_crud.create_user(db, username="adv-plain", password=PASSWORD)
    await db.commit()

    assert await guess_with_cookie(clock, "adv-plain", None) > 0


async def test_a_deleted_users_device_cookie_is_not_the_next_users(
    clock: Clock, db: AsyncSession
) -> None:
    leaver = await user_crud.create_user(db, username="adv-leaver", password=PASSWORD)
    await db.commit()
    kept = await trusted_cookie("adv-leaver", PASSWORD)
    await user_crud.delete(db, id=leaver.id)
    await db.commit()
    joiner = await user_crud.create_user(db, username="adv-joiner", password=NEW)
    await db.commit()

    assert await guess_with_cookie(clock, "adv-joiner", kept) > 0, (
        f"the leaver's cookie (id {leaver.id}) is trusted for the new user (id {joiner.id})"
    )


async def test_control_one_users_cookie_does_not_help_against_another(
    clock: Clock, db: AsyncSession
) -> None:
    await user_crud.create_user(db, username="adv-one", password=PASSWORD)
    await user_crud.create_user(db, username="adv-two", password=NEW)
    await db.commit()
    cookie = await trusted_cookie("adv-one", PASSWORD)

    assert await guess_with_cookie(clock, "adv-two", cookie) > 0


async def test_control_a_password_change_keeps_the_other_accounts_trust(
    clock: Clock, db: AsyncSession
) -> None:
    await user_crud.create_user(db, username="adv-first", password=PASSWORD)
    await user_crud.create_user(db, username="adv-second", password=PASSWORD)
    await db.commit()
    async with browser("198.51.100.8", "198.51.100.8") as shared:
        assert await sign_in(shared, "adv-first", PASSWORD) == 302
        assert await sign_in(shared, "adv-second", PASSWORD) == 302
        changed = await shared.post(
            "/account/password",
            data={
                "current_password": PASSWORD,
                "new_password": NEW,
                "confirm_password": NEW,
            },
        )
        assert changed.status_code == 303
        cookie = changed.cookies.get(DEVICE_COOKIE_NAME)
    assert cookie
    assert len(cookie.split("~")) == 2


# ── 1b. a stranger locking the owner out ─────────────────────────────────────────────────────────
async def _a_day_of_guessing(clock: Clock, username: str) -> float:
    """One visitor, one address, inside the login limit (5 a minute), until 100 guesses count."""
    began = clock.now
    user_id = await account_id(username)
    async with browser("203.0.113.9", "203.0.113.9") as attacker:
        for _ in range(1000):
            limiter.reset()
            await sign_in(attacker, username, "wrong-guess")
            clock.now += 12
            if await locked(user_id):
                break
    limiter.reset()
    return clock.now - began


async def test_one_stranger_cannot_lock_the_owner_out_of_the_readme_install(
    clock: Clock, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """README's compose sets no WEB_SESSION_SECRET. The owner signed in on this browser before."""
    monkeypatch.setattr(config, "WEB_SESSION_SECRET", "")
    await user_crud.create_user(db, username="adv-owner", password=PASSWORD)
    await db.commit()
    async with browser("198.51.100.20", "198.51.100.20") as owner:
        assert await sign_in(owner, "adv-owner", PASSWORD) == 302

        took = await _a_day_of_guessing(clock, "adv-owner")
        clock.now += 6 * 3600  # long after the guessing stopped

        assert await sign_in(owner, "adv-owner", PASSWORD) == 302, (
            f"the right password is refused 6 hours after {took / 60:.0f} minutes of guessing"
        )


async def test_a_short_session_secret_still_protects_the_owner(
    clock: Clock, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "WEB_SESSION_SECRET", "my-own-secret")
    await user_crud.create_user(db, username="adv-short", password=PASSWORD)
    await db.commit()
    async with browser("198.51.100.21", "198.51.100.21") as owner:
        assert await sign_in(owner, "adv-short", PASSWORD) == 302
        await _a_day_of_guessing(clock, "adv-short")
        clock.now += 6 * 3600

        assert await sign_in(owner, "adv-short", PASSWORD) == 302


async def test_control_a_long_secret_keeps_the_owners_browser_in(
    clock: Clock, db: AsyncSession
) -> None:
    await user_crud.create_user(db, username="adv-cookie", password=PASSWORD)
    await db.commit()
    async with browser("198.51.100.22", "198.51.100.22") as owner:
        assert await sign_in(owner, "adv-cookie", PASSWORD) == 302
        await _a_day_of_guessing(clock, "adv-cookie")
        clock.now += 6 * 3600

        assert await sign_in(owner, "adv-cookie", PASSWORD) == 302


async def _owner_tries_while_a_stranger_guesses(
    clock: Clock, username: str, stranger_peer: str, owner_peer: str
) -> list[int]:
    """Five minutes of guesses at the login limit's own rate, then a minute of the owner's tries."""
    tries: list[int] = []
    async with (
        browser(stranger_peer, "203.0.113.10") as stranger,
        browser(owner_peer, "198.51.100.30") as owner,
    ):
        for step in range(30):
            limiter.reset()
            await sign_in(stranger, username, "wrong-guess")
            if step >= 25:
                tries.append(await sign_in(owner, username, PASSWORD))
            clock.now += 12
    return tries


async def test_control_a_trusted_proxy_gives_the_owner_a_schedule_of_their_own(
    clock: Clock, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "WEB_SESSION_SECRET", "")
    await user_crud.create_user(db, username="adv-pinned", password=PASSWORD)
    await db.commit()

    tries = await _owner_tries_while_a_stranger_guesses(
        clock, "adv-pinned", "203.0.113.10", "198.51.100.30"
    )

    assert tries == [302] * 5


# ── 1c. a stream URL reaching a log ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("bad", ["\x00", "\ud800"])
async def test_control_a_stream_url_that_cannot_be_run_is_not_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, bad: str
) -> None:
    """The real exec refuses these argument strings; the traceback is now what the log carries."""
    token = "aBcDeFgHiJkLmNoP"
    manager = CameraManager(
        CameraManagerSettings(
            base_url="https://nvr.invalid/proxy/protect/integration/v1",
            api_key="k",
            verify_ssl=False,
            request_timeout=5,
            rate_limit=10,
            rate_limit_buffer=0.8,
            min_offset_seconds=1,
            max_offset_seconds=30,
            camera_refresh_interval=300,
        )
    )
    manager.client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: (
                httpx.Response(
                    200, json={"high": f"rtsps://nvr.invalid:7441/{token}{bad}"}
                )
                if bad == "\x00"
                else httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    content=b'{"high": "rtsps://nvr.invalid:7441/'
                    + token.encode()
                    + b'\\ud800"}',
                )
            )
        )
    )
    camera = SimpleNamespace(
        id="cam", name="Cam", safe_name="cam", is_connected=True, state="CONNECTED"
    )
    with caplog.at_level("DEBUG"):
        result = await manager.capture_snapshot_rtsp(
            camera,
            str(tmp_path / "f.png"),
            60,
            1_700_000_000,
            quality="high",
            output_format="png",
            png_compression_level=6,
            capture_timeout=5,
        )
    await manager.client.aclose()

    assert result.success is False
    assert "Traceback" in caplog.text
    assert token not in caplog.text


# ── 2. the migration and the start check ─────────────────────────────────────────────────────────
def _run(data_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *args],
        env={**os.environ, "DATABASE_DIR": str(data_dir)},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def _alembic(data_dir: Path, *args: str) -> None:
    run = _run(data_dir, "-m", "alembic", "-c", "app/alembic.ini", *args)
    assert run.returncode == 0, run.stderr[-2000:]


_SQL = (
    "import sqlite3, sys\n"
    "with sqlite3.connect(sys.argv[1]) as c:\n"
    "    print(c.execute(sys.argv[2]).fetchall())"
)


def test_control_the_migration_keeps_users_and_their_login_index(
    tmp_path: Path,
) -> None:
    _alembic(tmp_path, "upgrade", "b7d24f0e9c61")
    db_file = str(tmp_path / "timelapse.db")
    insert = (
        "INSERT INTO users (username, password_hash, is_admin, created_at, updated_at) "
        "VALUES ('bob', 'x', 1, '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
    )
    assert _run(tmp_path, "-c", _SQL, db_file, insert).returncode == 0

    _alembic(tmp_path, "upgrade", "head")
    init = "import asyncio; from app.db.database import init_db; asyncio.run(init_db())"
    started = _run(tmp_path, "-c", init)
    assert started.returncode == 0, started.stderr[-2000:]

    rows = _run(
        tmp_path, "-c", _SQL, db_file, "SELECT username, devices_valid_after FROM users"
    )
    assert "('bob', None)" in rows.stdout
    twin = _run(tmp_path, "-c", _SQL, db_file, insert.replace("'bob'", "' bob'"))
    assert sqlite3.IntegrityError.__name__ in twin.stderr
    _alembic(tmp_path, "downgrade", "b7d24f0e9c61")
    index = _run(
        tmp_path,
        "-c",
        _SQL,
        db_file,
        "SELECT name FROM sqlite_master WHERE name = 'ix_users_login_identity'",
    )
    assert "ix_users_login_identity" in index.stdout


# ── 3. the documented install ────────────────────────────────────────────────────────────────────
# `git show v2026.10.1:entrypoint.sh`, the lines that run: it reads no argument.
_ENTRYPOINT_2026_10_1 = """#!/bin/bash
set -e
HOST="${UVICORN_HOST:-0.0.0.0}"
PORT="${WEB_PORT:-8080}"
UVICORN_LOG_LEVEL="info"
CMD="uvicorn app.web.main:app --host $HOST --port $PORT --log-level $UVICORN_LOG_LEVEL"
echo "Starting LuxUPT: $CMD"
exec $CMD
"""


def test_getting_starteds_migrate_command_migrates_on_the_image_it_pins(
    tmp_path: Path,
) -> None:
    """`docker compose run --rm luxupt alembic ...` hands the words to the image's start script."""
    guide = (REPO / "docs/getting-started.md").read_text()
    pin = re.search(r"luxardolabs/luxupt:(\S+)", guide)
    command = re.search(r"docker compose run --rm luxupt (.+)", guide)
    assert pin
    assert command
    current = (REPO / "entrypoint.sh").read_text()
    script = tmp_path / "entrypoint.sh"
    script.write_text(_ENTRYPOINT_2026_10_1 if pin[1] == "2026.10.1" else current)
    for name in ("uvicorn", "alembic"):
        stub = tmp_path / name
        stub.write_text(f"#!/bin/sh\necho RAN {name}\n")
        stub.chmod(0o755)

    ran = subprocess.run(
        ["/bin/bash", str(script), *command[1].split()],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )

    assert "RAN alembic" in ran.stdout, f"image {pin[1]}: {ran.stdout}"
