"""Round 2 attacks on clips: each test states what should hold. Protect is always faked."""

import errno
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.protect_client import ProtectClient
from app.core import config
from app.models.camera_model import Camera
from app.models.clip_model import Clip, ClipEvent
from app.models.enum_model import ClipStatus
from app.schemas.api_key_schema import ApiKeyRead
from app.schemas.clip_schema import ClipTrigger
from app.services.core.api_key_core_service import ApiKeyCoreService
from app.services.core.clip_core_service import ClipCoreService, TooManyEventsError
from app.workers import clip_service
from app.workers.clip_service import ClipService

URL = "/api/v1/clip-events"
VIDEO = b"\x00" * 5000
NOON = datetime(2026, 12, 23, 18, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def clip_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "CLIP_OUTPUT_PATH", tmp_path)

    async def credentials() -> tuple[str, str, str, bool]:
        return "https://protect.invalid", "user", "password", False

    monkeypatch.setattr(clip_service, "read_protect_credentials", credentials)
    return tmp_path


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _protect(monkeypatch: pytest.MonkeyPatch, *dead: str) -> None:
    """Every export works, except of a camera in `dead`: Protect holds no footage of it."""

    async def historical_video(
        self: ProtectClient, camera_id: str, start: datetime, end: datetime, path: Path
    ) -> None:
        _write(path, b"\x00" * 10 if camera_id in dead else VIDEO)

    monkeypatch.setattr(ProtectClient, "historical_video", historical_video)


async def _camera(db: AsyncSession, camera_id: str, *, active: bool = True) -> None:
    db.add(
        Camera(
            camera_id=camera_id, name=camera_id, safe_name=camera_id, is_active=active
        )
    )
    await db.commit()


async def _key(db: AsyncSession, *camera_ids: str) -> tuple[ApiKeyRead, dict[str, str]]:
    key, token = await ApiKeyCoreService(db).issue(
        name="caller", all_cameras=not camera_ids, camera_ids=list(camera_ids)
    )
    await db.commit()
    return key, {"Authorization": f"Bearer {token}"}


async def _clips(db: AsyncSession) -> list[Clip]:
    result = await db.execute(
        select(Clip).order_by(Clip.id).execution_options(populate_existing=True)
    )
    return list(result.scalars())


async def _ended_event(db: AsyncSession) -> None:
    ended = datetime.now(UTC) - timedelta(minutes=10)
    db.add(
        ClipEvent(
            identifier="door",
            start_at=ended - timedelta(minutes=10),
            end_at=ended,
            wanted_until=ended,
            all_cameras=True,
        )
    )
    await db.commit()


async def _make_due(db: AsyncSession) -> None:
    await db.execute(update(Clip).values(next_attempt_at=datetime.now(UTC)))
    await db.commit()


def _database_fails_once(monkeypatch: pytest.MonkeyPatch, method: str) -> None:
    real = getattr(clip_service.clip_crud, method)
    failed = False

    async def once(*args: object, **kwargs: object) -> int:
        nonlocal failed
        if not failed:
            failed = True
            raise OperationalError("UPDATE", {}, Exception("disk I/O error"))
        return int(await real(*args, **kwargs))

    monkeypatch.setattr(clip_service.clip_crud, method, once)


# --- controls ---------------------------------------------------------------------------------


async def test_control_a_clip_is_saved(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _protect(monkeypatch)
    await _camera(db, "cam")
    await _ended_event(db)

    await ClipService().run_once()

    assert [c.status for c in await _clips(db)] == [ClipStatus.COMPLETED]


async def test_control_a_key_for_every_camera_leaves_out_a_disabled_one(
    client: AsyncClient, db: AsyncSession
) -> None:
    await _camera(db, "door")
    await _camera(db, "bedroom", active=False)
    _, headers = await _key(db)
    await client.post(
        URL, headers=headers, json={"identifier": "x", "future_minutes": 0}
    )
    await ClipCoreService(db).close_due(datetime.now(UTC))

    assert [c.camera_id for c in await _clips(db)] == ["door"]


async def test_control_sixty_presses_with_working_cameras_are_not_refused(
    client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await _press_after_sixty(client, db, monkeypatch) == 200


# --- attacks ----------------------------------------------------------------------------------


async def _press_after_sixty(
    client: AsyncClient,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    *dead: str,
) -> int:
    """The status of the 61st press in 21 hours, each before it exported as it ended."""
    _protect(monkeypatch, *dead)
    await _camera(db, "front")
    await _camera(db, "garage")
    key, headers = await _key(db)
    service, worker = ClipCoreService(db), ClipService()
    first = datetime.now(UTC) - timedelta(hours=21)
    for i in range(60):
        pressed = first + timedelta(minutes=20 * i)
        await service.trigger(key, ClipTrigger(identifier="door"), now=pressed)
        await db.commit()
        while await worker.run_once():
            pass
    saved = [c for c in await _clips(db) if c.camera_id == "front"]
    assert [c.status for c in saved] == [ClipStatus.COMPLETED] * 60
    response = await client.post(URL, headers=headers, json={"identifier": "door"})
    return response.status_code


async def test_one_offline_camera_does_not_lock_the_doorbell_out(
    client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its clips are retried for 22 hours, and each keeps its whole event 'waiting'."""
    assert await _press_after_sixty(client, db, monkeypatch, "garage") == 200


@pytest.mark.parametrize("cameras", ["all", None])
async def test_all_leaves_out_a_disabled_camera_for_a_restricted_key(
    client: AsyncClient, db: AsyncSession, cameras: str | None
) -> None:
    await _camera(db, "door")
    await _camera(db, "bedroom", active=False)
    _, headers = await _key(db, "door", "bedroom")

    response = await client.post(
        URL, headers=headers, json={"identifier": "x", "cameras": cameras}
    )

    assert response.json()["data"]["cameras"] == ["door"]


async def test_a_key_whose_only_camera_is_disabled_has_no_camera_left(
    client: AsyncClient, db: AsyncSession
) -> None:
    await _camera(db, "bedroom", active=False)
    _, headers = await _key(db, "bedroom")

    response = await client.post(URL, headers=headers, json={"identifier": "x"})

    assert response.status_code == 400


async def test_a_database_error_after_the_download_does_not_strand_the_clip(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _protect(monkeypatch)
    _database_fails_once(monkeypatch, "finish")
    await _camera(db, "cam")
    await _ended_event(db)
    worker = ClipService()
    with pytest.raises(OperationalError):  # start() logs it and goes on
        await worker.run_once()

    for _ in range(3):
        await _make_due(db)
        await worker.run_once()

    assert [c.status for c in await _clips(db)] == [ClipStatus.COMPLETED]


async def test_an_outage_of_the_shared_disk_does_not_strand_the_clip(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DATA_ROOT holds the clips AND the database by default: both fail together."""

    async def historical_video(*args: object, **kwargs: object) -> None:
        raise OSError(errno.ESTALE, "Stale file handle")

    monkeypatch.setattr(ProtectClient, "historical_video", historical_video)
    _database_fails_once(monkeypatch, "set_back")
    await _camera(db, "cam")
    await _ended_event(db)
    worker = ClipService()
    with pytest.raises(OperationalError):
        await worker.run_once()

    _protect(monkeypatch)  # the disk is back
    for _ in range(3):
        await _make_due(db)
        await worker.run_once()

    assert [c.status for c in await _clips(db)] == [ClipStatus.COMPLETED]


async def test_a_stranger_cannot_use_up_the_doorbells_requests(
    client: AsyncClient, db: AsyncSession
) -> None:
    """README's stack: no proxy in front, X-Real-IP believed. The stranger has no key."""
    await _camera(db, "door")
    _, headers = await _key(db)
    for _ in range(config.API_KEY_RATE_LIMIT):
        await client.get(
            URL,
            headers={"Authorization": "Bearer nonsense", "X-Real-IP": "192.168.1.50"},
        )

    # The doorbell's own request, from 192.168.1.50.
    response = await client.post(
        URL,
        headers={**headers, "X-Real-IP": "192.168.1.50"},
        json={"identifier": "door"},
    )

    assert response.status_code == 200


async def test_a_broken_body_with_a_wrong_key_is_counted_and_refused(
    client: AsyncClient,
) -> None:
    codes = {
        (
            await client.post(
                URL,
                headers={"Authorization": "x", "Content-Type": "application/json"},
                content=b"{",
            )
        ).status_code
        for _ in range(config.API_KEY_RATE_LIMIT + 5)
    }

    assert codes == {401, 429}


async def test_five_minutes_before_survive_an_hour_after(db: AsyncSession) -> None:
    """Both numbers are in range. The same hour asked for by a repeat press loses nothing."""
    await _camera(db, "cam")
    service = ClipCoreService(db)
    await service.trigger(
        None,
        ClipTrigger(identifier="door", past_minutes=5, future_minutes=60),
        now=NOON,
    )
    await service.close_due(NOON + timedelta(hours=3))

    clips = await _clips(db)
    assert min(c.start_at for c in clips) == NOON - timedelta(minutes=5)
    assert max(c.end_at for c in clips) == NOON + timedelta(minutes=60)


async def test_control_a_repeat_press_keeps_both(db: AsyncSession) -> None:
    await _camera(db, "cam")
    service = ClipCoreService(db)
    for future in (5, 60):
        await service.trigger(
            None,
            ClipTrigger(identifier="door", past_minutes=5, future_minutes=future),
            now=NOON,
        )
    await service.close_due(NOON + timedelta(hours=3))

    clips = await _clips(db)
    assert min(c.start_at for c in clips) == NOON - timedelta(minutes=5)
    assert max(c.end_at for c in clips) == NOON + timedelta(minutes=60)


async def test_a_refused_sign_in_is_not_repeated_for_every_camera(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The password was changed in Protect. Protect limits logins (protect_client.py)."""
    logins = 0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal logins
        logins += request.url.path == "/api/auth/login"
        return httpx.Response(401)

    async def start(self: ProtectClient) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(transport=httpx.MockTransport(answer))

    monkeypatch.setattr(ProtectClient, "start", start)
    for i in range(8):
        await _camera(db, f"cam{i}")
    await _ended_event(db)
    worker = ClipService()
    while await worker.run_once():
        pass

    assert logins == 1


# --- lower likelihood -------------------------------------------------------------------------


async def test_one_name_triggered_without_a_break_is_never_refused(
    db: AsyncSession,
) -> None:
    """One name cannot pass 24 hours in 24 hours, so the daily limit should not meet it."""
    await _camera(db, "cam")
    service = ClipCoreService(db)
    refused = []
    for minute in range(0, 27 * 60, 4):
        now = NOON + timedelta(minutes=minute)
        try:
            await service.trigger(None, ClipTrigger(identifier="street"), now=now)
        except TooManyEventsError:
            refused.append(minute)
        await service.close_due(now)
        await db.execute(update(Clip).values(status=ClipStatus.COMPLETED))

    assert refused == []
