"""Attacks on clips and API keys: each test states what should hold. Protect is always faked."""

import errno
import os
import re
import warnings
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath

import httpx
import pytest
import yaml
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from app.clients.protect_client import ProtectClient
from app.core import config
from app.db.base import Base
from app.models.camera_model import Camera
from app.models.clip_model import Clip, ClipEvent
from app.models.enum_model import ClipEventStatus, ClipStatus
from app.schemas.clip_schema import ClipTrigger
from app.services.core.api_key_core_service import ApiKeyCoreService
from app.services.core.clip_core_service import ClipCoreService
from app.workers import clip_service
from app.workers.clip_service import ClipService

URL = "/api/v1/clip-events"
VIDEO = b"\x00" * 5000
NOON = datetime(2026, 12, 23, 18, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def clip_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "clips"
    folder.mkdir()
    monkeypatch.setattr(config, "CLIP_OUTPUT_PATH", folder)

    async def credentials() -> tuple[str, str, str, bool]:
        return "https://protect.invalid", "user", "password", False

    monkeypatch.setattr(clip_service, "read_protect_credentials", credentials)
    return folder


def _write_video(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(VIDEO)


def _content(file_path: str) -> bytes:
    return (config.CLIP_OUTPUT_PATH / file_path).read_bytes()


async def _camera(db: AsyncSession, camera_id: str, *, active: bool = True) -> None:
    db.add(
        Camera(
            camera_id=camera_id, name=camera_id, safe_name=camera_id, is_active=active
        )
    )
    await db.commit()


async def _key(db: AsyncSession, *camera_ids: str) -> dict[str, str]:
    _, token = await ApiKeyCoreService(db).issue(
        name="caller", all_cameras=not camera_ids, camera_ids=list(camera_ids)
    )
    await db.commit()
    return {"Authorization": f"Bearer {token}"}


async def _clips(db: AsyncSession) -> list[Clip]:
    result = await db.execute(
        select(Clip).order_by(Clip.id).execution_options(populate_existing=True)
    )
    return list(result.scalars())


async def _ended_event(db: AsyncSession, identifier: str = "door") -> ClipEvent:
    ended = datetime.now(UTC) - timedelta(minutes=10)
    event = ClipEvent(
        identifier=identifier,
        start_at=ended - timedelta(minutes=10),
        end_at=ended,
        wanted_until=ended,
        all_cameras=True,
    )
    db.add(event)
    await db.commit()
    return event


async def _saved_clip(db: AsyncSession, path: Path, when: datetime) -> Clip:
    event = ClipEvent(
        identifier="e",
        start_at=when,
        end_at=when,
        wanted_until=when,
        status=ClipEventStatus.CLOSED,
    )
    db.add(event)
    await db.flush()
    _write_video(path)
    clip = Clip(
        event_id=event.event_id,
        identifier="e",
        camera_id="cam",
        camera_name="cam",
        camera_safe_name="cam",
        start_at=when,
        end_at=when,
        next_attempt_at=when,
        status=ClipStatus.COMPLETED,
        file_path=path.name,
        file_size=len(VIDEO),
    )
    db.add(clip)
    await db.commit()
    return clip


def _answer_with(
    monkeypatch: pytest.MonkeyPatch,
    answer: Callable[[httpx.Request], httpx.Response],
) -> None:
    """Every ProtectClient talks to `answer`, never to a host."""

    async def start(self: ProtectClient) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(transport=httpx.MockTransport(answer))

    monkeypatch.setattr(ProtectClient, "start", start)


def _protect_ok(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/api/auth/login":
        return httpx.Response(200)
    return httpx.Response(200, content=VIDEO, headers={"content-type": "video/mp4"})


# --- control ----------------------------------------------------------------------------------


async def test_control_a_trigger_is_exported(
    client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _answer_with(monkeypatch, _protect_ok)
    await _camera(db, "cam")
    assert (
        await client.post(URL, headers=await _key(db), json={"identifier": "a"})
    ).status_code == 200
    await db.execute(delete(ClipEvent))
    await db.commit()
    await _ended_event(db)

    assert await ClipService().run_once()

    (clip,) = await _clips(db)
    assert clip.status == ClipStatus.COMPLETED
    assert _content(str(clip.file_path)) == VIDEO


# --- one malicious key ------------------------------------------------------------------------


async def test_one_key_cannot_queue_unbounded_footage(
    client: AsyncClient, db: AsyncSession
) -> None:
    """future_minutes=0 ends an event at once, so it never counts as recording."""
    await _camera(db, "cam")
    headers = await _key(db, "cam")
    for _ in range(config.API_KEY_RATE_LIMIT):
        await client.post(
            URL,
            headers=headers,
            json={"identifier": "x", "past_minutes": 60, "future_minutes": 0},
        )
    await ClipCoreService(db).close_due(datetime.now(UTC))
    await db.commit()

    queued = await _clips(db)
    hours = sum((c.end_at - c.start_at).total_seconds() for c in queued) / 3600
    assert len(queued) <= config.CLIP_MAX_OPEN_EVENTS, f"{hours:.0f} hours queued"


async def test_a_forged_address_does_not_escape_the_key_limit(
    client: AsyncClient, db: AsyncSession
) -> None:
    """README's compose publishes the app with no proxy in front, on default settings."""
    headers = await _key(db)
    codes = [
        (
            await client.get(URL, headers={**headers, "X-Real-IP": f"10.0.{i}.1"})
        ).status_code
        for i in range(config.API_KEY_RATE_LIMIT + 5)
    ]

    assert 429 in codes


async def test_revoking_a_key_stops_what_it_started(
    client: AsyncClient, db: AsyncSession
) -> None:
    await _camera(db, "cam")
    key, token = await ApiKeyCoreService(db).issue(
        name="leaked", all_cameras=True, camera_ids=[]
    )
    await db.commit()
    await client.post(
        URL,
        headers={"Authorization": f"Bearer {token}"},
        json={"identifier": "x", "future_minutes": 55},
    )
    await ApiKeyCoreService(db).revoke(key.id)
    await db.commit()

    await ClipCoreService(db).close_due(datetime.now(UTC) + timedelta(hours=2))
    await db.commit()

    assert await _clips(db) == []


# --- lost footage -----------------------------------------------------------------------------


async def test_the_press_that_meets_the_cap_keeps_its_future(db: AsyncSession) -> None:
    """A press 59 minutes into the event is promised five minutes after it."""
    await _camera(db, "cam")
    service = ClipCoreService(db)
    press = ClipTrigger(identifier="door", past_minutes=5, future_minutes=5)
    for minute in range(0, 54, 4):
        await service.trigger(None, press, now=NOON + timedelta(minutes=minute))
    last = NOON + timedelta(minutes=54)
    await service.trigger(None, press, now=last)
    await service.close_due(NOON + timedelta(hours=3))

    saved_until = max(c.end_at for c in await _clips(db))
    assert saved_until >= last + timedelta(minutes=5)


async def test_a_long_past_does_not_remove_the_future(db: AsyncSession) -> None:
    await _camera(db, "cam")
    event = await ClipCoreService(db).trigger(
        None,
        ClipTrigger(identifier="door", past_minutes=60, future_minutes=5),
        now=NOON,
    )

    assert event.end_at > NOON


async def test_a_low_maximum_still_covers_the_trigger(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "CLIP_MAX_MINUTES", 3)
    await _camera(db, "cam")

    event = await ClipCoreService(db).trigger(
        None, ClipTrigger(identifier="door"), now=NOON
    )

    assert event.start_at <= NOON <= event.end_at


async def test_ended_events_do_not_use_up_the_recording_limit(
    client: AsyncClient, db: AsyncSession
) -> None:
    """The worker closes nothing while it exports, which can take 15 minutes a clip."""
    await _camera(db, "cam")
    headers = await _key(db)
    for i in range(config.CLIP_MAX_OPEN_EVENTS):
        await client.post(URL, headers=headers, json={"identifier": f"e{i}"})
    ended = datetime.now(UTC) - timedelta(minutes=1)
    for event in (await db.execute(select(ClipEvent))).scalars():
        event.end_at = event.wanted_until = ended
    await db.commit()

    response = await client.post(URL, headers=headers, json={"identifier": "doorbell"})

    assert response.status_code == 200


async def test_a_trigger_that_can_save_nothing_is_not_a_success(
    client: AsyncClient, db: AsyncSession
) -> None:
    """The key's one camera was replaced in Protect and its old row deleted."""
    await _camera(db, "new-door")
    headers = await _key(db, "old-door")

    response = await client.post(URL, headers=headers, json={"identifier": "door"})
    await ClipCoreService(db).close_due(datetime.now(UTC) + timedelta(hours=1))
    await db.commit()

    assert response.status_code != 200 or await _clips(db) != []


async def test_a_page_answered_with_200_is_not_saved_as_video(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200)
        return httpx.Response(200, html="<html>UniFi OS is updating</html>" * 50)

    _answer_with(monkeypatch, answer)
    await _camera(db, "cam")
    await _ended_event(db)

    await ClipService().run_once()

    assert (await _clips(db))[0].status != ClipStatus.COMPLETED


async def test_a_storage_outage_does_not_strand_the_clip(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clip folder's NAS goes away: the write and the clean-up both fail."""

    async def historical_video(*args: object, **kwargs: object) -> None:
        raise OSError(errno.ESTALE, "Stale file handle")

    async def path_unlink(*args: object, **kwargs: object) -> None:
        raise OSError(errno.ESTALE, "Stale file handle")

    monkeypatch.setattr(ProtectClient, "historical_video", historical_video)
    monkeypatch.setattr(clip_service.async_fs, "path_unlink", path_unlink)
    await _camera(db, "cam")
    await _ended_event(db)

    await ClipService().run_once()

    assert (await _clips(db))[0].status == ClipStatus.PENDING


async def test_a_ten_minute_protect_outage_does_not_lose_the_clip(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Protect update or restart. A failed clip has no way to be tried again."""

    async def historical_video(*args: object, **kwargs: object) -> None:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(ProtectClient, "historical_video", historical_video)
    await _camera(db, "cam")
    await _ended_event(db)
    worker, waited = ClipService(), timedelta()
    for _ in range(config.CLIP_MAX_ATTEMPTS):
        await worker.run_once()
        (clip,) = await _clips(db)
        if clip.status == ClipStatus.FAILED:
            break
        waited += clip.next_attempt_at - datetime.now(UTC)
        clip.next_attempt_at = datetime.now(UTC)
        await db.commit()

    assert waited >= timedelta(minutes=10)


async def test_cancelling_after_the_end_does_not_drop_the_clip(
    client: AsyncClient, db: AsyncSession
) -> None:
    """The event is over; the worker has just not closed it yet."""
    await _camera(db, "cam")
    headers = await _key(db)
    await client.post(URL, headers=headers, json={"identifier": "door"})
    event = (await db.execute(select(ClipEvent))).scalar_one()
    event.end_at = event.wanted_until = datetime.now(UTC) - timedelta(minutes=1)
    await db.commit()

    cancelled = await client.post(
        f"{URL}/cancel", headers=headers, json={"identifier": "door"}
    )

    assert cancelled.status_code == 404


# --- the deployment ---------------------------------------------------------------------------


def _documented_stacks() -> list[tuple[str, dict[str, object]]]:
    stacks = []
    for name in ("README.md", "docs/configuration.md"):
        text = (ROOT / name).read_text()
        for i, block in enumerate(re.findall(r"```yaml\n(.*?)```", text, re.S)):
            parsed = yaml.safe_load(block)
            services = parsed.get("services", {}) if isinstance(parsed, dict) else {}
            for service in services.values():
                if "volumes" in service and "luxupt" in str(service.get("image")):
                    stacks.append((f"{name}#{i}", service))
    return stacks


@pytest.mark.parametrize(("where", "service"), _documented_stacks())
def test_clips_outlive_the_container_in_every_documented_stack(
    where: str, service: dict[str, object]
) -> None:
    environment = service.get("environment") or {}
    if isinstance(environment, list):
        environment = dict(str(e).split("=", 1) for e in environment)
    assert isinstance(environment, dict)
    clips = PurePosixPath("/app/luxupt") / environment.get(
        "CLIP_OUTPUT_PATH", "output/clips"
    )
    volumes = service["volumes"]
    assert isinstance(volumes, list)
    mounts = [str(v).split(":")[1] for v in volumes]

    assert any(clips.is_relative_to(m) for m in mounts), f"{where}: {mounts}"


async def test_moving_the_clip_folder_keeps_saved_clips(
    auth_client: AsyncClient,
    db: AsyncSession,
    clip_folder: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clip = await _saved_clip(db, clip_folder / "a.mp4", datetime.now(UTC))
    url = f"/clips/{clip.clip_id}"
    assert (await auth_client.get(f"{url}/video")).status_code == 200  # control
    # docs/configuration.md: move the files with the setting.
    moved = clip_folder.parent / "nas"
    os.rename(clip_folder, moved)
    monkeypatch.setattr(config, "CLIP_OUTPUT_PATH", moved)

    played = (await auth_client.get(f"{url}/video")).status_code
    deleted = (await auth_client.delete(url)).status_code
    assert (played, deleted, os.listdir(moved)) == (200, 200, [])


async def test_all_cameras_leaves_out_a_disabled_one(db: AsyncSession) -> None:
    await _camera(db, "cam")
    await _camera(db, "switched-off", active=False)
    await _ended_event(db)

    await ClipCoreService(db).close_due(datetime.now(UTC))
    await db.commit()

    assert [c.camera_id for c in await _clips(db)] == ["cam"]


async def test_one_event_signs_in_to_protect_once(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """protect_client.py: Protect rate-limits logins with a 429."""
    logins = 0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal logins
        logins += request.url.path == "/api/auth/login"
        return _protect_ok(request)

    _answer_with(monkeypatch, answer)
    for i in range(8):
        await _camera(db, f"cam{i}")
    await _ended_event(db)
    worker = ClipService()
    while await worker.run_once():
        pass

    assert len(await _clips(db)) == 8
    assert logins == 1


# --- lower likelihood -------------------------------------------------------------------------


async def test_one_file_that_cannot_be_deleted_does_not_leak_the_rest(
    db: AsyncSession, clip_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = datetime.now(UTC) - timedelta(days=config.CLIP_RETENTION_DAYS + 1)
    stuck, fine = clip_folder / "stuck.mp4", clip_folder / "fine.mp4"
    for path in (stuck, fine):
        await _saved_clip(db, path, old)
    real_unlink = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == "stuck.mp4":
            raise PermissionError(errno.EACCES, "Permission denied")
        real_unlink(self, missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    await ClipService().run_once()

    assert await _clips(db) == []
    assert os.listdir(clip_folder) == ["stuck.mp4"]


async def test_one_locked_database_at_start_does_not_end_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = ClipService()
    calls = 0

    async def locked_once(db: AsyncSession) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OperationalError("UPDATE", {}, Exception("database is locked"))
        return 0

    async def stop(seconds: float) -> None:
        await worker.stop()

    monkeypatch.setattr(clip_service.clip_crud, "requeue_interrupted", locked_once)
    monkeypatch.setattr(clip_service.asyncio, "sleep", stop)

    await worker.start()


# --- probes expected to hold ------------------------------------------------------------------


@pytest.mark.parametrize("accept", ["text/html", "application/json"])
@pytest.mark.parametrize("path", ["/api/nope", "/api/", "/api/v1/clip-events/nope"])
async def test_an_anonymous_caller_gets_nothing_from_other_api_paths(
    client: AsyncClient, path: str, accept: str
) -> None:
    response = await client.get(path, headers={"Accept": accept})

    assert response.status_code in (401, 404, 405)


@pytest.mark.parametrize(
    "body",
    [
        b'{"identifier": "\\ud800"}',
        b'{"identifier": "a", "cameras": ["\\ud800"]}',
        b'{"identifier": "a", "past_minutes": NaN}',
        b'{"identifier": "a", "past_minutes": Infinity}',
        b"[" * 20000,
        b"\xff\xfe",
    ],
)
async def test_a_hostile_body_is_a_client_error(
    client: AsyncClient, db: AsyncSession, body: bytes
) -> None:
    headers = {**await _key(db), "Content-Type": "application/json"}

    response = await client.post(URL, headers=headers, content=body)

    assert 400 <= response.status_code < 500


async def test_a_broken_body_without_a_key_is_a_401(client: AsyncClient) -> None:
    response = await client.post(
        URL, headers={"Content-Type": "application/json"}, content=b"{"
    )

    assert response.status_code == 401


async def test_no_write_lock_is_held_during_an_export(
    durable_db: async_sessionmaker[AsyncSession],
    write_lock_free: Callable[[], Awaitable[bool]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    free: list[bool] = []

    async def historical_video(
        self: ProtectClient, camera: str, start: datetime, end: datetime, path: Path
    ) -> None:
        free.append(await write_lock_free())
        _write_video(path)

    monkeypatch.setattr(ProtectClient, "historical_video", historical_video)
    async with durable_db() as db:
        await _camera(db, "cam")
        await _ended_event(db)

    await ClipService().run_once()

    assert free == [True]


async def test_the_api_limit_and_the_login_limit_are_separate(
    client: AsyncClient,
) -> None:
    for _ in range(config.API_KEY_RATE_LIMIT + 1):
        api = await client.get(URL, headers={"Authorization": "Bearer wrong"})
    form = {"username": "beside-the-api", "password": "wrong-password"}
    logins = [
        (await client.post("/login", data=form)).status_code
        for _ in range(config.WEB_LOGIN_RATE_LIMIT + 1)
    ]

    assert api.status_code == 429
    assert logins == [400] * config.WEB_LOGIN_RATE_LIMIT + [429]


async def test_the_migration_builds_what_the_models_say(db: AsyncSession) -> None:
    def differences(session: Session) -> list[str]:
        context = MigrationContext.configure(
            session.connection(), opts={"compare_type": True}
        )
        with warnings.catch_warnings():
            # The expression index is not reflected; the next test holds it by behaviour.
            warnings.filterwarnings("ignore", message=".*expression-based index")
            found = [str(d) for d in compare_metadata(context, Base.metadata)]
        return [d for d in found if "clip" in d or "api_key" in d]

    assert await db.run_sync(differences) == []


async def test_the_database_holds_one_open_event_per_caller(db: AsyncSession) -> None:
    for _ in range(2):
        db.add(
            ClipEvent(identifier="twice", start_at=NOON, end_at=NOON, wanted_until=NOON)
        )

    with pytest.raises(IntegrityError):
        await db.flush()
