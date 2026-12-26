"""What a sign-in that replaces an old hash meets: a reset, a client that leaves, a hash of another
variant or none, a failed write. And odd camera ids in a settings save, and two keys' clip events."""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from argon2 import PasswordHasher, Type, low_level
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.services.views.cameras_view_service as cameras_view_module
from app.db.database import engine
from app.models.api_key_model import ApiKey
from app.models.camera_model import Camera
from app.models.clip_model import Clip, ClipEvent
from app.models.enum_model import (
    ClipEventStatus,
    ClipStatus,
)
from app.models.user_model import User
from app.services.core import admin_bootstrap_core_service as core
from app.services.core.api_key_core_service import ApiKeyCoreService
from app.utils.password_hash import hash_password, verify_password
from app.web.main import app

Maker = async_sessionmaker[AsyncSession]
PASSWORD = "a-long-enough-password"
OLDER = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1)
FORM = {
    "enabled": "true",
    "intervals": "60",
    "default_capture_method": "auto",
    "default_rtsp_quality": "high",
    "rtsp_output_format": "png",
}


async def _add_user(db: AsyncSession, password_hash: str) -> None:
    db.add(User(username="olduser", password_hash=password_hash, is_admin=True))
    await db.commit()


async def _sign_in(client: AsyncClient, password: str = PASSWORD) -> int:
    response = await client.post(
        "/login", data={"username": "olduser", "password": password}
    )
    return response.status_code


async def _stored_hash(maker: Maker) -> str:
    async with maker() as db:
        return str(await db.scalar(select(User.password_hash)))


def _write_lock_free_now() -> bool:
    probe = create_engine(
        engine.url.set(drivername="sqlite"), connect_args={"timeout": 0.05}
    )
    try:
        with probe.connect() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            conn.exec_driver_sql("COMMIT")
        return True
    except OperationalError:
        return False
    finally:
        probe.dispose()


async def test_a_reset_between_the_check_and_the_rehash_wins(
    durable_db: Maker, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with durable_db() as db:
        await _add_user(db, OLDER.hash(PASSWORD))
    loop = asyncio.get_running_loop()
    temporary: list[str] = []

    async def reset() -> None:
        async with durable_db() as db:
            temporary.append(
                await core.AdminBootstrapCoreService().reset_password(db, "olduser")
            )
            await db.commit()

    def resetting(password: str, stored: str) -> bool:
        right = verify_password(password, stored)
        if not temporary:
            asyncio.run_coroutine_threadsafe(reset(), loop).result(10)
        return right

    monkeypatch.setattr(core, "verify_password", resetting)
    assert await _sign_in(client) == 400
    assert verify_password(temporary[0], await _stored_hash(durable_db))


async def test_a_reset_during_the_rehash_wins_and_ends_the_session(
    durable_db: Maker, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with durable_db() as db:
        await _add_user(db, OLDER.hash(PASSWORD))
    loop = asyncio.get_running_loop()
    resets: list[Any] = []

    async def reset() -> str:
        async with durable_db() as db:
            made = await core.AdminBootstrapCoreService().reset_password(db, "olduser")
            await db.commit()
            return made

    def slow(password: str) -> str:
        if not resets:
            resets.append(asyncio.run_coroutine_threadsafe(reset(), loop))
            time.sleep(0.3)
        return hash_password(password)

    monkeypatch.setattr(core, "get_password_hash", slow)
    assert await _sign_in(client) == 302
    temporary = await asyncio.wait_for(asyncio.wrap_future(resets[0]), 10)
    assert verify_password(temporary, await _stored_hash(durable_db))
    # To sign in, not to the change form a reset also asks for: the session itself has ended
    assert (await client.get("/cameras")).headers["location"] == "/login"


async def test_a_client_that_leaves_mid_rehash_leaves_the_row_and_no_lock(
    durable_db: Maker, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = OLDER.hash(PASSWORD)
    async with durable_db() as db:
        await _add_user(db, older)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    hashed = asyncio.Event()

    def slow(password: str) -> str:
        loop.call_soon_threadsafe(started.set)
        time.sleep(0.3)
        made = hash_password(password)
        loop.call_soon_threadsafe(hashed.set)
        return made

    monkeypatch.setattr(core, "get_password_hash", slow)
    attempt = asyncio.create_task(_sign_in(client))
    await asyncio.wait_for(started.wait(), 10)
    attempt.cancel()
    await asyncio.gather(attempt, return_exceptions=True)
    await asyncio.wait_for(hashed.wait(), 10)
    await asyncio.sleep(0.5)  # time for a write that must not come
    assert await _stored_hash(durable_db) == older
    assert _write_lock_free_now()


def _raw(kind: Type, version: int) -> str:
    return low_level.hash_secret(
        PASSWORD.encode(), b"0123456789abcdef", 3, 65536, 4, 32, kind, version
    ).decode()


@pytest.mark.parametrize(
    "stored",
    [
        _raw(Type.I, 19),
        _raw(Type.D, 19),
        _raw(Type.ID, 16),
        _raw(Type.ID, 16).replace("$v=16", ""),
    ],
    ids=["argon2i", "argon2d", "v16", "no-version"],
)
async def test_another_variant_signs_in_and_is_replaced(
    client: AsyncClient, db: AsyncSession, stored: str
) -> None:
    await _add_user(db, stored)
    assert await _sign_in(client) == 302
    kept = await db.scalar(select(User.password_hash))
    assert kept is not None
    assert kept != stored
    assert kept.startswith("$argon2id$v=19$")
    assert verify_password(PASSWORD, kept)
    assert await _sign_in(client) == 302


@pytest.mark.parametrize(
    "stored",
    [
        "ENV_MANAGED",
        "",
        "$argon2id$",
        "$argon2id$v=19$m=65536,t=3,p=4$!!$!!",
        "$2b$12$" + "a" * 53,
    ],
)
async def test_an_unreadable_hash_is_refused_and_left(
    client: AsyncClient, db: AsyncSession, stored: str
) -> None:
    await _add_user(db, stored)
    assert await _sign_in(client) == 400
    assert await db.scalar(select(User.password_hash)) == stored


async def test_a_failed_rehash_logs_no_hash(
    client: AsyncClient,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    older = OLDER.hash(PASSWORD)
    await _add_user(db, older)
    await db.execute(
        # What a full disk does to the UPDATE: the statement fails with its values bound
        text(
            "CREATE TEMP TRIGGER refuse_hash BEFORE UPDATE OF password_hash ON users "
            "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )
    )
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="https://test") as browser:
        assert await _sign_in(browser) >= 500
    assert "argon2" not in caplog.text
    assert PASSWORD not in caplog.text


@pytest.fixture
def no_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FetchService:
        async def sync_cameras(self) -> int:
            return 0

        async def close(self) -> None:
            """Nothing was opened."""

    monkeypatch.setattr(cameras_view_module, "FetchService", _FetchService)


@pytest.mark.parametrize("many", [1, 950])
async def test_repeated_unknown_and_many_cameras_are_turned_on(
    auth_client: AsyncClient, db: AsyncSession, no_sync: None, many: int
) -> None:
    for name in ("cam-1", "cam-2", "left-off"):
        db.add(
            Camera(
                camera_id=name,
                name=name,
                safe_name=name,
                is_active=False,
                market_name="G5",
            )
        )
    await db.commit()
    ids = ["cam-1", "cam-1", "", "' OR 1=1 --", "cam-2", *map(str, range(many))]

    answer = await auth_client.post(
        app.url_path_for("cameras.save_fetch_settings"),
        data={**FORM, "reactivate_cameras": ids},
    )

    assert answer.status_code == 200, answer.text[:500]
    rows = (
        await db.execute(select(Camera.camera_id, Camera.is_active, Camera.market_name))
    ).all()
    assert {r[0]: r[1] for r in rows} == {
        "cam-1": True,
        "cam-2": True,
        "left-off": False,
    }
    assert {r[2] for r in rows} == {None}  # no login saved: the details stay cleared


async def test_each_key_sees_its_own_clips_under_the_right_event(
    client: AsyncClient, db: AsyncSession
) -> None:
    now = datetime.now(UTC)
    tokens = {}
    for name in ("home", "store"):
        _, tokens[name] = await ApiKeyCoreService(db).issue(
            name=name, all_cameras=True, camera_ids=[]
        )
    await db.flush()
    keys = {r.name: r.id for r in (await db.execute(select(ApiKey))).scalars()}
    expected: dict[str, dict[str, list[str]]] = {"home": {}, "store": {}}
    for i in range(6):
        owner = ("home", "store")[i % 2]
        db.add(
            ClipEvent(
                event_id=f"event-{i}",
                identifier="door",
                api_key_id=keys[owner],
                status=ClipEventStatus.CLOSED,
                start_at=now,
                end_at=now,
                wanted_until=now,
                camera_ids=[],
            )
        )
        expected[owner][f"event-{i}"] = []
    await db.flush()
    for n in range(18):  # interleaved, and event-4 and event-5 have none
        i = n % 4
        db.add(
            Clip(
                clip_id=f"clip-{n}",
                event_id=f"event-{i}",
                identifier="door",
                camera_id="c",
                camera_name="c",
                camera_safe_name="c",
                start_at=now,
                end_at=now,
                status=ClipStatus.PENDING,
                next_attempt_at=now + timedelta(days=1),
            )
        )
        await db.flush()
        expected[("home", "store")[i % 2]][f"event-{i}"].append(f"clip-{n}")
    await db.commit()

    for name, token in tokens.items():
        listed = await client.get(
            "/api/v1/clip-events", headers={"Authorization": f"Bearer {token}"}
        )
        events = listed.json()["data"]["events"]
        assert {
            e["event_id"]: [c["clip_id"] for c in e["clips"]] for e in events
        } == expected[name]
