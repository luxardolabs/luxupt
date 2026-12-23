"""Round 3 attacks on the kept secret, the lockout clear, the device cookie's key and the docs.

Each `test_*` states what should hold; a `test_control_*` is the same attack where it does hold.
"""

import errno
import hashlib
import hmac
import os
import re
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config, session_secret
from app.crud.user_crud import user_crud
from app.db.database import MIGRATE_COMMAND, DatabaseNotMigratedError
from app.services.core import admin_bootstrap_core_service as core
from app.services.core.admin_bootstrap_core_service import AdminBootstrapCoreService
from app.web import auth
from app.web.__main__ import probe_port_mismatch
from app.web.main import app
from app.web.rate_limit import limiter

REPO = Path(__file__).resolve().parents[2]
PASSWORD = "the-owners-long-password"
TEMPORARY = "an-admin-chosen-password"
NEW = "another-long-enough-password"
# The value .env.example shipped from v2026.09.0 to v2026.12.0, in the public repository.
PUBLISHED = "changeme-generate-with-token_urlsafe-32"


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


@asynccontextmanager
async def browser(peer: str) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app, client=(peer, 40000)),
        base_url="https://test",
        headers={"X-Real-IP": peer},
    ) as client:
        yield client


async def sign_in(
    client: AsyncClient, username: str, password: str, cookie: str = ""
) -> int:
    limiter.reset()
    if cookie:
        client.cookies.set(core.DEVICE_COOKIE_NAME, cookie)
    resp = await client.post(
        "/login", data={"username": username, "password": password}
    )
    return resp.status_code


def forged(secret: str, user_id: int) -> str:
    """A device cookie made with nothing but `secret` and this public repository's source."""
    if len(secret) < 32:
        secret = hashlib.sha256(f"luxupt device cookies:{secret}".encode()).hexdigest()
    label = f"luxarch admin-bootstrap device-cookie v2|luxupt:{config.WEB_PORT}"
    key = hmac.new(secret.encode(), label.encode(), hashlib.sha256).digest()
    who = hmac.new(key, f"account|{user_id}".encode(), hashlib.sha256).hexdigest()[:32]
    payload = f"{who}.{secrets.token_urlsafe(24)}.{int(time.time() * 1000) + 1000}"
    return f"{payload}.{hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()}"


async def guess_past_the_limit(
    clock: Clock, username: str, user_id: int, secret: str
) -> int:
    """One guess a minute from one address, each with a fresh forged cookie, one more than an
    account's 100 failures; then the right password. The status that last one gets."""
    async with browser("203.0.113.20") as attacker:
        for _ in range(core.SIGN_IN_ACCOUNT_MAX_FAILURES + 1):
            clock.now += 60
            cookie = forged(secret, user_id)
            assert await sign_in(attacker, username, "wrong-guess", cookie) == 400
        clock.now += 60
        return await sign_in(attacker, username, PASSWORD, forged(secret, user_id))


# ── 1. a device cookie anyone can make ───────────────────────────────────────────────────────────
async def test_the_secret_the_old_template_published_makes_no_trusted_browser(
    clock: Clock, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operator copied .env.example, as it says to, and never replaced the secret."""
    monkeypatch.setattr(config, "WEB_SESSION_SECRET", PUBLISHED)
    user = await user_crud.create_user(db, username="b3-template", password=PASSWORD)
    user_id = user.id
    await db.commit()

    last = await guess_past_the_limit(clock, "b3-template", user_id, PUBLISHED)

    assert last == 400, (
        "101 wrong guesses with cookies forged from the published secret locked nothing, "
        "and guess 102 signed in"
    )


async def test_control_a_private_secret_cannot_be_forged(
    clock: Clock, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "WEB_SESSION_SECRET", "p" * 43)
    user = await user_crud.create_user(db, username="b3-private", password=PASSWORD)
    user_id = user.id
    await db.commit()

    assert await guess_past_the_limit(clock, "b3-private", user_id, PUBLISHED) == 400
    assert await locked(user_id)


# PyJWT warns of a short key and signs with it; only this suite turns the warning into an error.
@pytest.mark.filterwarnings("ignore::jwt.warnings.InsecureKeyLengthWarning")
async def test_a_short_secret_read_off_ones_own_session_makes_no_trusted_browser(
    clock: Clock, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signed-in non-admin tries a word list on their own session cookie, offline, then forges the
    admin's device cookie. The sessions themselves stay safe: each needs the row's random version."""
    monkeypatch.setattr(config, "WEB_SESSION_SECRET", "timelapse")
    monkeypatch.setattr(auth, "SECRET_KEY", session_secret.session_secret())
    owner = await user_crud.create_user(db, username="b3-owner", password=PASSWORD)
    owner_id = owner.id
    await user_crud.create_user(
        db, username="b3-viewer", password=TEMPORARY, is_admin=False
    )
    await db.commit()
    async with browser("198.51.100.60") as viewer:
        assert await sign_in(viewer, "b3-viewer", TEMPORARY) == 302
        token = viewer.cookies[auth.COOKIE_NAME]
    found = ""
    for word in ("password", "luxupt", "timelapse"):
        try:
            jwt.decode(token, word, algorithms=["HS256"])
        except jwt.InvalidSignatureError:
            continue
        found = word
    assert found

    last = await guess_past_the_limit(clock, "b3-owner", owner_id, found)

    assert last == 400, "101 wrong guesses at the admin locked nothing"


# ── 2. who can clear a lockout ───────────────────────────────────────────────────────────────────
async def lock(user_id: int) -> None:
    key = f"account:{user_id}"
    for n in range(core.SIGN_IN_ACCOUNT_MAX_FAILURES):
        assert await core.sign_in_count_reserve(key, str(n))
        await core.sign_in_count_failed(key, str(n))


async def test_control_a_non_admin_cannot_clear_a_lockout(
    clock: Clock, db: AsyncSession
) -> None:
    admin = await user_crud.create_user(db, username="b3-target", password=PASSWORD)
    viewer = await user_crud.create_user(
        db, username="b3-nonadmin", password=TEMPORARY, is_admin=False
    )
    admin_id, viewer_id = admin.id, viewer.id
    await db.commit()
    async with browser("198.51.100.61") as own:
        assert await sign_in(own, "b3-nonadmin", TEMPORARY) == 302
        for user_id in (admin_id, viewer_id):
            await lock(user_id)
            resp = await own.post(
                str(app.url_path_for("system.update_user", user_id=user_id)),
                data={
                    "username": "b3-x",
                    "password": NEW,
                    "confirm_password": NEW,
                },
            )
            assert resp.status_code == 403
        limiter.reset()
        changed = await own.post(
            "/account/password",
            data={
                "current_password": TEMPORARY,
                "new_password": NEW,
                "confirm_password": NEW,
            },
        )
        assert changed.status_code == 303, changed.text[:300]

    assert await locked(admin_id)
    assert await locked(viewer_id)


# ── 3. the kept secret's folder ──────────────────────────────────────────────────────────────────
@pytest.fixture
def kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("DATABASE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "WEB_SESSION_SECRET", "")
    monkeypatch.setattr(session_secret, "unsaved", [])
    return tmp_path / session_secret.KEPT_IN


def across_a_restart(monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    first = session_secret.session_secret()
    monkeypatch.setattr(session_secret, "unsaved", [])  # a new process
    return first, session_secret.session_secret()


def test_a_folder_without_hard_links_keeps_the_secret(
    kept: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """exFAT, and SMB or union mounts without link support: link(2) answers EPERM, and creating,
    writing and renaming a file all work."""

    def refused(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", refused)

    first, second = across_a_restart(monkeypatch)

    assert first == second, "a new secret at every restart: every session ends"


def test_a_folder_without_fsync_keeps_the_secret(
    kept: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """fsync(2): EINVAL for a file on a filesystem that does not support it."""

    def refused(_fd: int) -> None:
        raise OSError(errno.EINVAL, "Invalid argument")

    monkeypatch.setattr(os, "fsync", refused)

    first, second = across_a_restart(monkeypatch)

    assert first == second


def test_control_an_ordinary_folder_keeps_the_secret(
    kept: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = across_a_restart(monkeypatch)

    assert first == second
    assert kept.read_text() == first


# ── 4. the docs, as written ──────────────────────────────────────────────────────────────────────
def _multi_site() -> str:
    text = (REPO / "docs/configuration.md").read_text()
    return text.split("## Multiple UniFi Protect Systems")[1].split("\n## ")[0]


def test_every_site_of_the_multi_site_install_is_given_its_migrate_command() -> None:
    services = re.findall(r"^  ([\w-]+):$", _multi_site(), re.MULTILINE)
    guide = (REPO / "docs/configuration.md").read_text()

    assert services == ["luxupt-home", "luxupt-office"]
    for service in services:
        assert MIGRATE_COMMAND.replace(" luxupt ", f" {service} ") in guide
    assert "use yours if it differs" in str(DatabaseNotMigratedError(None))


def test_the_multi_site_example_starts() -> None:
    """The image sets PORT=8080, and the example sets WEB_PORT alone."""
    section = _multi_site()
    ports = re.findall(r'^\s+WEB_PORT: "(\d+)"', section, re.MULTILINE)
    given = re.findall(r'^\s+PORT: "(\d+)"', section, re.MULTILINE)
    assert ports == ["8081", "8082"]

    for i, port in enumerate(ports):
        environ = {"PORT": given[i] if given else "8080"}
        assert probe_port_mismatch(environ, int(port)) is None


def test_control_the_single_site_example_matches_the_command() -> None:
    text = (REPO / "docs/getting-started.md").read_text()

    assert "\n  luxupt:\n" in text
    assert probe_port_mismatch({"PORT": "8080"}, 8080) is None
