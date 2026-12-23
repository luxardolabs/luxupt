"""The clip worker: exports, retries, restarts and pruning, with Protect faked at the client."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.protect_client import ProtectClient, ProtectRequestError
from app.core import config
from app.models.camera_model import Camera
from app.models.clip_model import Clip, ClipEvent
from app.models.enum_model import ClipEventStatus, ClipStatus
from app.services.core.clip_core_service import ClipCoreService
from app.workers import clip_service
from app.workers.clip_service import ClipService

VIDEO = b"\x00" * 5000


@pytest.fixture(autouse=True)
def _clip_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "CLIP_OUTPUT_PATH", tmp_path)

    async def credentials() -> tuple[str, str, str, bool]:
        return "https://protect.invalid", "user", "password", False

    monkeypatch.setattr(clip_service, "read_protect_credentials", credentials)
    return tmp_path


def _protect(
    monkeypatch: pytest.MonkeyPatch, export: Callable[[Path], None]
) -> list[str]:
    asked: list[str] = []

    async def historical_video(
        self: ProtectClient,
        camera_id: str,
        start: datetime,
        end: datetime,
        output_path: Path,
    ) -> None:
        asked.append(camera_id)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        export(output_path)

    monkeypatch.setattr(ProtectClient, "historical_video", historical_video)
    return asked


def _saves(path: Path) -> None:
    path.write_bytes(VIDEO)


def _saves_an_empty_clip(path: Path) -> None:
    path.write_bytes(b"\x00" * 100)


def _breaks_midway(path: Path) -> None:
    path.write_bytes(VIDEO)
    raise httpx.RemoteProtocolError("peer closed connection")


def _files(folder: Path) -> dict[Path, bytes]:
    """Every file under a folder, by its path in it, with its content."""
    return {
        p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()
    }


async def _ended_event(db: AsyncSession, identifier: str = "door") -> None:
    ended = datetime.now(UTC) - timedelta(minutes=10)
    db.add(Camera(camera_id="cam", name="Front Door", safe_name="front_door"))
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


async def _clip(db: AsyncSession) -> Clip:
    return (
        await db.execute(select(Clip).execution_options(populate_existing=True))
    ).scalar_one()


async def test_an_event_that_ended_while_the_app_was_down_is_still_saved(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _protect(monkeypatch, _saves)
    await _ended_event(db)

    assert await ClipService().run_once()

    clip = await _clip(db)
    assert clip.status == ClipStatus.COMPLETED
    assert clip.file_size == len(VIDEO)
    assert _files(tmp_path) == {Path(str(clip.file_path)): VIDEO}


async def test_the_identifier_never_reaches_the_file_path(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _protect(monkeypatch, _saves)
    await _ended_event(db, identifier="../../../etc/evil")

    await ClipService().run_once()

    (saved,) = _files(tmp_path)
    assert str(saved) == (await _clip(db)).file_path
    assert "evil" not in str(saved)


@pytest.mark.parametrize("export", [_saves_an_empty_clip, _breaks_midway])
async def test_a_bad_export_is_retried_then_shown_as_failed(
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    export: Callable[[Path], None],
) -> None:
    asked = _protect(monkeypatch, export)
    await _ended_event(db)
    worker = ClipService()

    for attempt in range(1, config.CLIP_MAX_ATTEMPTS + 1):
        assert await worker.run_once()
        clip = await _clip(db)
        assert clip.attempts == attempt
        last = attempt == config.CLIP_MAX_ATTEMPTS
        assert clip.status == (ClipStatus.FAILED if last else ClipStatus.PENDING)
        assert clip.error
        clip.next_attempt_at = datetime.now(UTC)
        await db.commit()

    assert not await worker.run_once()
    assert len(asked) == config.CLIP_MAX_ATTEMPTS
    assert _files(tmp_path) == {}


async def test_a_clip_waits_for_protect_to_finish_recording(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _protect(monkeypatch, _saves)
    await _ended_event(db)
    event = (await db.execute(select(ClipEvent))).scalar_one()
    event.end_at = datetime.now(UTC) - timedelta(seconds=5)
    await db.commit()

    assert not await ClipService().run_once()

    assert (await _clip(db)).status == ClipStatus.PENDING
    assert asked == []


async def test_old_clips_are_deleted_with_their_files(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old = datetime.now(UTC) - timedelta(days=config.CLIP_RETENTION_DAYS + 1)
    event = ClipEvent(
        identifier="old",
        start_at=old,
        end_at=old,
        wanted_until=old,
        status=ClipEventStatus.CLOSED,
    )
    db.add(event)
    await db.flush()
    inside = tmp_path / "old.mp4"
    inside.write_bytes(VIDEO)
    outside = tmp_path.parent / f"{tmp_path.name}-outside.mp4"
    outside.write_bytes(VIDEO)
    for path in (inside, outside):
        db.add(
            Clip(
                event_id=event.event_id,
                identifier="old",
                camera_id="cam",
                camera_name="cam",
                camera_safe_name="cam",
                start_at=old,
                end_at=old,
                next_attempt_at=old,
                status=ClipStatus.COMPLETED,
                file_path=str(path),
            )
        )
    await db.commit()

    await ClipService().run_once()

    assert (await db.execute(select(Clip))).first() is None
    assert not inside.exists()
    assert outside.exists()


async def test_an_error_page_after_a_new_login_is_never_saved_as_video(
    tmp_path: Path,
) -> None:
    exports = iter([401, 500])

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200)
        return httpx.Response(next(exports), content=b"<html>error</html>" * 100)

    client = ProtectClient("https://protect.invalid", "user", "password")
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    target = tmp_path / "clip.part"
    now = datetime.now(UTC)

    with pytest.raises(ProtectRequestError):
        await client.historical_video("cam", now, now, target)

    await client.close()
    assert not target.exists()


async def test_a_clip_caught_mid_export_by_a_restart_is_exported_again(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _protect(monkeypatch, _saves)
    await _ended_event(db)
    await ClipCoreService(db).close_due(datetime.now(UTC))
    clip = await _clip(db)
    clip.status = ClipStatus.EXPORTING
    await db.commit()
    worker = ClipService()

    async def stop_when_idle(seconds: float) -> None:
        await worker.stop()

    monkeypatch.setattr(clip_service.asyncio, "sleep", stop_when_idle)
    await worker.start()

    assert (await _clip(db)).status == ClipStatus.COMPLETED


async def test_one_failing_step_does_not_stop_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = ClipService()
    steps = 0

    async def breaks_once() -> bool:
        nonlocal steps
        steps += 1
        if steps == 1:
            raise RuntimeError("database is locked")
        await worker.stop()
        return False

    async def no_wait(seconds: float) -> None:
        return None

    monkeypatch.setattr(worker, "run_once", breaks_once)
    monkeypatch.setattr(clip_service.asyncio, "sleep", no_wait)
    await worker.start()

    assert steps == 2


async def test_missing_protect_credentials_are_named_on_the_clip(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def none_set() -> tuple[str, str, str, bool]:
        return "https://protect.invalid", "", "", False

    monkeypatch.setattr(clip_service, "read_protect_credentials", none_set)
    await _ended_event(db)

    await ClipService().run_once()

    assert "username and password" in str((await _clip(db)).error)
