"""Round 3 attacks on clips: each test states what should hold. Protect is always faked."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.protect_client import ProtectClient
from app.core import config
from app.models.camera_model import Camera
from app.models.clip_model import Clip, ClipEvent
from app.models.enum_model import ClipEventStatus, ClipStatus
from app.schemas.api_key_schema import ApiKeyRead
from app.schemas.clip_schema import ClipTrigger
from app.services.core.api_key_core_service import ApiKeyCoreService
from app.services.core.clip_core_service import ClipCoreService, TooManyEventsError
from app.workers import clip_service
from app.workers.clip_service import ClipService

URL = "/api/v1/clip-events"
VIDEO = b"\x00" * 5000
NOON = datetime(2026, 12, 23, 18, 0, tzinfo=UTC)
Answer = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def clip_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "CLIP_OUTPUT_PATH", tmp_path)

    async def credentials() -> tuple[str, str, str, bool]:
        return "https://protect.invalid", "user", "password", False

    monkeypatch.setattr(clip_service, "read_protect_credentials", credentials)
    return tmp_path


def _console(monkeypatch: pytest.MonkeyPatch, answer: Answer) -> None:
    """Every request of the Protect client is answered here, never by a host."""

    async def start(self: ProtectClient) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(transport=httpx.MockTransport(answer))

    monkeypatch.setattr(ProtectClient, "start", start)


async def _camera(db: AsyncSession, camera_id: str) -> None:
    db.add(Camera(camera_id=camera_id, name=camera_id, safe_name=camera_id))
    await db.commit()


async def _key(db: AsyncSession) -> tuple[ApiKeyRead, dict[str, str]]:
    key, token = await ApiKeyCoreService(db).issue(
        name="caller", all_cameras=True, camera_ids=[]
    )
    await db.commit()
    return key, {"Authorization": f"Bearer {token}"}


async def _clips(db: AsyncSession) -> list[Clip]:
    result = await db.execute(
        select(Clip).order_by(Clip.id).execution_options(populate_existing=True)
    )
    return list(result.scalars())


async def _ended_event(db: AsyncSession, identifier: str = "door") -> None:
    ended = datetime.now(UTC) - timedelta(minutes=10)
    db.add(
        ClipEvent(
            identifier=identifier,
            start_at=ended - timedelta(minutes=10),
            end_at=ended,
            wanted_until=ended,
            all_cameras=True,
        )
    )
    await db.commit()


# --- the key check ----------------------------------------------------------------------------


@pytest.mark.parametrize("body", [b"{", b'{"identifier": "\xff"}'])
async def test_a_wrong_key_is_a_401_and_counted_whatever_its_body(
    client: AsyncClient, body: bytes
) -> None:
    """`{` is the control: only that kind of broken body is a RequestValidationError."""
    codes = [
        (
            await client.post(
                URL,
                headers={
                    "Authorization": "Bearer luxupt_wrong_key",
                    "Content-Type": "application/json",
                },
                content=body,
            )
        ).status_code
        for _ in range(config.API_KEY_RATE_LIMIT + 5)
    ]
    assert (codes[0], codes[-1]) == (401, 429)


@pytest.mark.parametrize(
    "body", [b'{"identifier": ""}', b"{", b'{"identifier": "\xff"}']
)
async def test_a_valid_key_is_held_to_its_limit_whatever_its_body(
    client: AsyncClient, db: AsyncSession, body: bytes
) -> None:
    """The first body is the control: it parses, so `require_api_key` counts it."""
    _, headers = await _key(db)
    codes = [
        (
            await client.post(
                URL,
                headers={**headers, "Content-Type": "application/json"},
                content=body,
            )
        ).status_code
        for _ in range(config.API_KEY_RATE_LIMIT + 5)
    ]
    assert codes[-1] == 429


# --- limits and footage -----------------------------------------------------------------------


@pytest.mark.parametrize("every", [4, 6])
async def test_one_sensor_with_the_defaults_is_never_refused(
    db: AsyncSession, every: int
) -> None:
    """One motion sensor for a day. Each 4 minutes (control) is one event that continues; each 6 is
    a new event whose five minutes before overlap the last one."""
    await _camera(db, "street")
    service = ClipCoreService(db)
    refused = []
    for minute in range(0, 24 * 60, every):
        now = NOON + timedelta(minutes=minute)
        try:
            await service.trigger(None, ClipTrigger(identifier="street"), now=now)
        except TooManyEventsError:
            refused.append(minute)
        await service.close_due(now)
        await db.execute(update(Clip).values(status=ClipStatus.COMPLETED))
    assert (len(refused), refused[:1]) == (0, [])


@pytest.mark.parametrize("longest", [60, 3])
async def test_a_low_maximum_keeps_the_default_minutes_after(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, longest: int
) -> None:
    """The documented default is five minutes after a trigger; a video's length splits it."""
    monkeypatch.setattr(config, "CLIP_MAX_MINUTES", longest)
    await _camera(db, "cam")
    service = ClipCoreService(db)
    await service.trigger(None, ClipTrigger(identifier="door"), now=NOON)
    await service.close_due(NOON + timedelta(hours=1))
    clips = await _clips(db)
    assert min(c.start_at for c in clips) == NOON - timedelta(minutes=5)
    assert max(c.end_at for c in clips) == NOON + timedelta(minutes=5)


@pytest.mark.parametrize("broken", ["export", "sign-in"])
async def test_a_protect_outage_does_not_refuse_the_doorbell(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    """Twenty hours, a press each 11 minutes, eight cameras. `export` (control): every export
    is a 503. `sign-in`: the password was changed in Protect."""

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200 if broken == "export" else 401)
        return httpx.Response(503)

    clock = NOON

    class Clock:
        """What the worker asks of `datetime`: the time."""

        @staticmethod
        def now(tz: tzinfo) -> datetime:
            return clock.astimezone(tz)

    _console(monkeypatch, answer)
    monkeypatch.setattr(clip_service, "datetime", Clock)
    for i in range(8):
        await _camera(db, f"cam{i}")
    key, _ = await _key(db)
    worker, refused = ClipService(), []
    for minute in range(20 * 60):
        clock = NOON + timedelta(minutes=minute)
        if minute % 11 == 0:
            try:
                await ClipCoreService(db).trigger(
                    key, ClipTrigger(identifier="door"), now=clock
                )
            except TooManyEventsError:
                refused.append(minute)
            await db.commit()
        while await worker.run_once():
            pass
    assert (len(refused), refused[:1]) == (0, [])


# --- the kept client --------------------------------------------------------------------------


@pytest.mark.parametrize("expired", ["401", "403", "sign-in form"])
async def test_a_session_that_expired_is_signed_in_again(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, expired: str
) -> None:
    """401 is the control. The form is the answer protect_client.py itself names."""
    live = False
    logins = 0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal live, logins
        if request.url.path == "/api/auth/login":
            live = True
            logins += 1
            return httpx.Response(200)
        if live:
            return httpx.Response(
                200, content=VIDEO, headers={"content-type": "video/mp4"}
            )
        if expired == "sign-in form":
            return httpx.Response(200, html="<form>Sign in</form>")
        return httpx.Response(int(expired))

    _console(monkeypatch, answer)
    await _camera(db, "cam")
    await _ended_event(db, "first")
    worker = ClipService()
    assert await worker.run_once()
    live = False  # the session ends; the worker keeps its client
    await _ended_event(db, "second")
    for _ in range(config.CLIP_MAX_ATTEMPTS):
        await worker.run_once()
        await db.execute(update(Clip).values(next_attempt_at=NOON - timedelta(days=99)))
        await db.commit()
    assert (logins, [c.status for c in await _clips(db)]) == (
        2,
        [ClipStatus.COMPLETED] * 2,
    )


@pytest.mark.parametrize("code", [401, 503])
async def test_only_a_refused_password_is_blamed_on_the_password(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """503: the console is restarting. 401 is the control."""
    _console(monkeypatch, lambda request: httpx.Response(code))
    await _camera(db, "cam")
    await _ended_event(db)
    await ClipService().run_once()
    [clip] = await _clips(db)
    assert ("password" in str(clip.error)) is (code == 401)


# --- pruning ----------------------------------------------------------------------------------


async def _expired(db: AsyncSession, count: int) -> None:
    old = datetime.now(UTC) - timedelta(days=200)
    event = ClipEvent(
        identifier="old",
        start_at=old,
        end_at=old,
        wanted_until=old,
        status=ClipEventStatus.CLOSED,
    )
    db.add(event)
    await db.flush()
    db.add_all(
        Clip(
            event_id=event.event_id,
            identifier="old",
            camera_id="cam",
            camera_name="cam",
            camera_safe_name="cam",
            start_at=old,
            end_at=old,
            next_attempt_at=old,
            status=ClipStatus.FAILED,
        )
        for _ in range(count)
    )
    await db.commit()


@pytest.mark.parametrize("extra", [0, 50])
async def test_every_expired_clip_is_deleted(db: AsyncSession, extra: int) -> None:
    """The next hour's prune takes the next page only. No extra is the control."""
    await _expired(db, config.DEFAULT_PAGE_SIZE + extra)
    worker = ClipService()
    for _ in range(5):
        await worker.run_once()
    assert len(await _clips(db)) == 0


@pytest.mark.parametrize("days", [36500, 999999])
async def test_a_very_long_retention_does_not_stop_the_worker(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, days: int
) -> None:
    """An operator who wants to keep every clip. 100 years is the control."""
    monkeypatch.setattr(config, "CLIP_RETENTION_DAYS", days)
    _console(
        monkeypatch,
        lambda request: httpx.Response(
            200, content=VIDEO, headers={"content-type": "video/mp4"}
        ),
    )
    await _camera(db, "cam")
    await _ended_event(db)
    await ClipService().run_once()
    assert [c.status for c in await _clips(db)] == [ClipStatus.COMPLETED]
