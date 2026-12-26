"""Attacks on a removal of old history that waits for a busy database."""

import asyncio
import os
import signal
import sqlite3
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.workers.retention_service as retention
from app.cli.commands import handle_cli_command
from app.core import config
from app.crud.capture_crud import capture_crud
from app.crud.user_crud import user_crud
from app.db.database import engine, get_db_context
from app.models import Activity, Capture, CaptureTotal, Job
from app.models.enum_model import ActivityType, CaptureMethod, CaptureStatus, JobStatus
from app.schemas.retention_schema import PruneCounts
from app.utils.timezones import start_of_business_day
from app.workers.supervisor import ServiceSupervisor

Maker = async_sessionmaker[AsyncSession]


@pytest.fixture(autouse=True)
def _image_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The images are in the image folder, whose camera folders outlive their images."""
    (tmp_path / "cam").mkdir()
    monkeypatch.setattr(config, "IMAGE_OUTPUT_PATH", tmp_path)


CUT = date(2026, 3, 10)
OLD = date(2026, 3, 1)


def _locked() -> OperationalError:
    return OperationalError("X", {}, Exception("database is locked"))


def _write(images: list[Path]) -> None:
    for image in images:
        image.write_bytes(b"img")


def _row(day: date, n: int, image: Path | None) -> Capture:
    at = start_of_business_day(day) + timedelta(hours=1, seconds=n)
    return Capture(
        camera_id="cam",
        camera_safe_name="cam",
        timestamp=int(at.timestamp()),
        capture_datetime=at,
        capture_date=day,
        interval=60,
        status=CaptureStatus.SUCCESS,
        capture_method=CaptureMethod.PROTECT_HISTORICAL,
        file_path=str(image) if image else None,
        file_name=image.name if image else None,
        file_size=3 if image else None,
    )


async def _seed(
    maker: Maker, folder: Path, old: int, new: int = 2
) -> tuple[list[Path], list[Path]]:
    """`old` captures and activities before the cut-off, `new` on its day."""
    images = [folder / f"old{n}.jpg" for n in range(old)]
    kept = [folder / f"new{n}.jpg" for n in range(new)]
    _write(images + kept)
    async with maker() as db:
        rows = [_row(OLD, n, p) for n, p in enumerate(images)]
        rows += [_row(CUT, n, p) for n, p in enumerate(kept)]
        for row in rows:
            # A row is stamped to the second; one fetched again is newer than the one it replaces.
            row.created_at = datetime.now(UTC) - timedelta(days=1)
            db.add(row)
            await db.flush()
        for n in range(old + new):
            day = start_of_business_day(OLD if n < old else CUT)
            db.add(
                Activity(
                    timestamp=day + timedelta(seconds=n),
                    activity_type=ActivityType.SERVICE_STARTED,
                    message="m",
                )
            )
        await db.commit()
    return images, kept


async def _count(maker: Maker, model: type[Capture] | type[Activity]) -> int:
    async with maker() as db:
        return await db.scalar(select(func.count()).select_from(model)) or 0


@asynccontextmanager
async def _held(maker: Maker) -> AsyncIterator[AsyncSession]:
    """Another writer holding the database."""
    async with maker() as holder:
        await holder.execute(text("SELECT 1"))
        try:
            yield holder
        finally:
            await holder.rollback()


async def _until(true: Callable[[], bool], seconds: float = 10) -> None:
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.01)


@pytest.mark.usefixtures("short_lock_waits")
@pytest.mark.parametrize("step", ["delete_captures", "reclaim_space"])
async def test_a_step_refused_after_its_work_is_undone_and_done_once(
    durable_db: Maker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    images, kept = await _seed(durable_db, tmp_path, 10)
    monkeypatch.setattr(retention, "RETRY_SECONDS", (0.05,))
    monkeypatch.setattr(retention, "BATCH_ROWS", 4)
    real = getattr(retention.RetentionCoreService, step)
    calls = 0

    async def refused_every_other_time(*args: Any) -> Any:
        nonlocal calls
        calls += 1
        result = await real(*args)
        if calls % 2:
            raise _locked()
        return result

    monkeypatch.setattr(retention.RetentionCoreService, step, refused_every_other_time)
    removed = await retention.prune_captures(CUT)
    assert (removed.captures, removed.images) == (10, 10)
    assert not any(p.exists() for p in images)
    assert all(p.exists() for p in kept)
    assert await _count(durable_db, Capture) == 2


@pytest.mark.usefixtures("short_lock_waits")
async def test_a_lock_error_at_commit_is_undone_and_done_once(
    durable_db: Maker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(durable_db, tmp_path, 10)
    monkeypatch.setattr(retention, "RETRY_SECONDS", (0.02,))
    monkeypatch.setattr(retention, "BATCH_ROWS", 4)
    real = AsyncSession.commit
    calls = 0

    async def commit(self: AsyncSession) -> None:
        nonlocal calls
        calls += 1
        if calls % 2:
            raise _locked()
        await real(self)

    monkeypatch.setattr(AsyncSession, "commit", commit)
    captures = await retention.prune_captures(CUT)
    activities = await retention.prune_activities(CUT)
    monkeypatch.setattr(AsyncSession, "commit", real)
    assert (captures.captures, captures.images, activities.activities) == (10, 10, 10)
    assert await _count(durable_db, Capture) == 2
    assert await _count(durable_db, Activity) == 2
    async with durable_db() as db:
        assert await db.scalar(select(func.sum(CaptureTotal.captures))) == 2


@pytest.mark.usefixtures("short_lock_waits")
async def test_stopped_after_the_files_went_the_next_run_finishes(
    durable_db: Maker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    images, _ = await _seed(durable_db, tmp_path, 5)
    monkeypatch.setattr(retention, "GIVE_UP_SECONDS", 0)
    argv = ["m", "prune", "--before", str(CUT), "--only", "captures", "--apply", "yes"]
    monkeypatch.setattr(sys, "argv", argv)
    async with _held(durable_db):
        with pytest.raises(SystemExit) as stopped:
            await handle_cli_command("prune")
    assert stopped.value.code == 1
    assert "Removed 0 captures and 5 image files" in capsys.readouterr().out
    assert not any(p.exists() for p in images)
    await handle_cli_command("prune")
    assert "Removed 5 captures and 0 image files" in capsys.readouterr().out
    assert await _count(durable_db, Capture) == 2


@pytest.mark.usefixtures("short_lock_waits")
@pytest.mark.parametrize("newer_captures", [2, 0])  # 2 is the control
async def test_a_recordings_fetch_that_starts_during_the_wait_keeps_its_row(
    durable_db: Maker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    newer_captures: int,
) -> None:
    """The images are gone, their rows wait, and a historical timelapse fetches one again."""
    images, _ = await _seed(durable_db, tmp_path, 3, newer_captures)
    monkeypatch.setattr(retention, "RETRY_SECONDS", (1.0,))
    async with _held(durable_db):
        task = asyncio.create_task(retention.prune_captures(CUT))
        await _until(lambda: not any(p.exists() for p in images))
        await asyncio.sleep(0.4)  # the removal is now between two tries
    frame = images[-1]
    new = _row(OLD, 2, frame)
    async with get_db_context() as db:
        db.add(
            Job(
                job_id="j",
                title="t",
                camera_safe_name="cam",
                target_date=OLD,
                interval=60,
                status=JobStatus.RUNNING,
                created_at=datetime.now(UTC),
            )
        )
    _write([frame])
    async with get_db_context() as db:  # as fetch_one records a frame
        await capture_crud.delete_fetched_frame(
            db,
            camera_safe_name="cam",
            interval=60,
            timestamp=new.timestamp,
            failed_only=False,
        )
        db.add(new)
    with pytest.raises(retention.PruneRefusedError, match="timelapse"):
        await task
    async with durable_db() as db:
        query = select(func.count()).select_from(Capture)
        named = await db.scalar(query.where(Capture.file_path == str(frame)))
    assert frame.exists()
    assert named == 1, "the fetched image is on disk and no capture names it"


async def test_a_frame_fetched_again_between_files_and_rows_without_any_wait(
    durable_db: Maker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same loss with the database never busy: the gap itself, not the retry, is the cause."""
    images, _ = await _seed(durable_db, tmp_path, 3, 0)
    frame = images[-1]
    new = _row(OLD, 2, frame)
    real = retention.RetentionCoreService.delete_captures

    fetched: list[Path] = []

    async def after_a_fetch(service: retention.RetentionCoreService, *args: Any) -> int:
        if not fetched:
            fetched.append(frame)
            _write([frame])
            await capture_crud.delete_fetched_frame(
                service.db,
                camera_safe_name="cam",
                interval=60,
                timestamp=new.timestamp,
                failed_only=False,
            )
            service.db.add(new)
            await service.db.flush()
        return await real(service, *args)

    monkeypatch.setattr(
        retention.RetentionCoreService, "delete_captures", after_a_fetch
    )
    await retention.prune_captures(CUT)
    assert await _count(durable_db, Capture) == int(frame.exists())


@pytest.mark.parametrize(
    "stamp",
    [
        "2026-03-02 10:00:00",
        "2026-03-02 10:00:00.123456",
        "2026-03-02T10:00:00",
        "2026-03-02T10:00:00.123456+00:00",
    ],
)
async def test_a_row_is_removed_however_its_stamp_was_written(
    durable_db: Maker, tmp_path: Path, stamp: str
) -> None:
    """A row the delete passes over would be read again for ever."""
    await _seed(durable_db, tmp_path, 3)
    async with durable_db() as db:
        await db.execute(text("UPDATE captures SET created_at = :at"), {"at": stamp})
        await db.commit()

    async with asyncio.timeout(10):
        removed = await retention.prune_captures(CUT)

    assert removed.captures == 3
    assert await _count(durable_db, Capture) == 2


async def test_a_lock_met_while_the_connection_opens_is_waited_out(
    durable_db: Maker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There the error is the driver's own, which SQLAlchemy has not wrapped."""
    await _seed(durable_db, tmp_path, 3)
    monkeypatch.setattr(retention, "RETRY_SECONDS", (0.01,))
    errors = [sqlite3.OperationalError("database is locked")]
    real = retention.RetentionCoreService.older_than

    async def first_locked(
        service: retention.RetentionCoreService, before: date
    ) -> PruneCounts:
        if errors:
            raise errors.pop()
        return await real(service, before)

    monkeypatch.setattr(retention.RetentionCoreService, "older_than", first_locked)
    found = await retention.count_older(CUT)

    assert not errors
    assert (found.captures, found.activities) == (3, 3)


@pytest.mark.usefixtures("short_lock_waits")
@pytest.mark.parametrize("busy_ms", [100, 1500])  # in the pause; in SQLite's own wait
async def test_stopping_the_service_during_a_wait_leaves_the_lock_free(
    durable_db: Maker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    write_lock_free: Callable[[], Awaitable[bool]],
    busy_ms: int,
) -> None:
    await _seed(durable_db, tmp_path, 3)
    monkeypatch.setattr(config, "DATABASE_BUSY_TIMEOUT", busy_ms)
    monkeypatch.setattr(config, "ACTIVITY_RETENTION_DAYS", 7)
    await engine.dispose()
    supervisor = ServiceSupervisor()
    async with _held(durable_db):
        supervisor.start("retention", retention.RetentionService())
        await asyncio.sleep(0.5)
        await asyncio.wait_for(supervisor.stop(), 5)
    assert await write_lock_free()
    assert await _count(durable_db, Activity) == 5


@pytest.mark.usefixtures("short_lock_waits")
async def test_the_time_limit_is_for_one_step_not_the_run(
    durable_db: Maker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(durable_db, tmp_path, 12)
    monkeypatch.setattr(retention, "BATCH_ROWS", 2)
    monkeypatch.setattr(retention, "RETRY_SECONDS", (0.3,))
    monkeypatch.setattr(retention, "GIVE_UP_SECONDS", 1)
    real = retention.RetentionCoreService.delete_captures
    calls = 0

    async def delete(*args: Any) -> int:
        nonlocal calls
        calls += 1
        if calls % 2:
            raise _locked()
        return await real(*args)

    monkeypatch.setattr(retention.RetentionCoreService, "delete_captures", delete)
    started = time.monotonic()
    removed = await retention.prune_captures(CUT)
    assert time.monotonic() - started > 1.5
    assert removed.captures == 12


async def test_live_writers_and_pages_get_in_beside_two_removals(
    durable_db: Maker,
    client: AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQLite's real 30 s wait, and batches that hold the lock for 0.2 s each."""
    images, kept = await _seed(durable_db, tmp_path, 120)
    async with durable_db() as db:
        await user_crud.create_user(db, username="u1", password="test-password-123")
        await db.commit()
    signed_in = await client.post(
        "/login", data={"username": "u1", "password": "test-password-123"}
    )
    assert signed_in.status_code < 400
    monkeypatch.setattr(retention, "BATCH_ROWS", 5)
    real = retention.RetentionCoreService.delete_captures

    async def slow(*args: Any) -> int:
        count = await real(*args)
        await asyncio.sleep(0.2)
        return count

    monkeypatch.setattr(retention.RetentionCoreService, "delete_captures", slow)
    done = asyncio.Event()
    waits: list[float] = []
    pages: list[tuple[int, float]] = []

    async def writer(first: int) -> None:
        n = first
        while not done.is_set():
            started = time.monotonic()
            async with get_db_context() as db:
                db.add(_row(CUT, n, None))
            waits.append(time.monotonic() - started)
            n += 1
            await asyncio.sleep(0.05)

    async def reader() -> None:
        while not done.is_set():
            started = time.monotonic()
            page = await client.get("/images")
            pages.append((page.status_code, time.monotonic() - started))
            await asyncio.sleep(0.1)

    live = [asyncio.create_task(c) for c in (writer(100), writer(9000), reader())]
    first, second = await asyncio.gather(
        retention.prune_captures(CUT), retention.prune_captures(CUT)
    )
    done.set()
    await asyncio.gather(*live)
    slowest = max(seconds for _, seconds in pages)
    sys.stdout.write(
        f"LIVE writes={len(waits)} longest={max(waits):.2f}s "
        f"pages={len(pages)} longest={slowest:.2f}s\n"
    )
    assert first.captures + second.captures == 120
    assert first.images + second.images == 120
    assert not any(p.exists() for p in images)
    assert all(p.exists() for p in kept)
    assert await _count(durable_db, Capture) == 2 + len(waits)
    assert {status for status, _ in pages} == {200}
    # A capture or page that waits 30 s for the database fails
    assert max(waits) < 15, f"a capture waited {max(waits):.1f} s"
    assert slowest < 15


@pytest.mark.usefixtures("short_lock_waits")
@pytest.mark.parametrize("busy_ms", [200, 6000])  # in the pause; in SQLite's own wait
@pytest.mark.parametrize("interrupt", [False, True])
async def test_the_real_command_waits_says_so_and_stops_on_ctrl_c(
    durable_db: Maker,
    tmp_path: Path,
    write_lock_free: Callable[[], Awaitable[bool]],
    busy_ms: int,
    interrupt: bool,
) -> None:
    images, _ = await _seed(durable_db, tmp_path, 3)
    words = ["prune", "--before", str(CUT), "--only", "captures", "--apply", "yes"]
    async with _held(durable_db):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "app.main",
            *words,
            env={
                **os.environ,
                "DATABASE_BUSY_TIMEOUT": str(busy_ms),
                "IMAGE_OUTPUT_PATH": str(tmp_path),
            },
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        await _until(lambda: not any(p.exists() for p in images), 40)
        await asyncio.sleep(1)
        started = time.monotonic()
        if interrupt:
            process.send_signal(signal.SIGINT)
            out, _ = await asyncio.wait_for(process.communicate(), 20)
    if not interrupt:
        out, _ = await asyncio.wait_for(process.communicate(), 20)
    said = out.decode()
    took = time.monotonic() - started
    sys.stdout.write(f"CLI busy={busy_ms} int={interrupt} {took:.1f}s {said}\n")
    assert process.returncode == 0
    assert await write_lock_free()
    assert ("Interrupted by user" in said) == interrupt
    assert await _count(durable_db, Capture) == (5 if interrupt else 2)
    if busy_ms == 200:
        assert "The database is in use" in said


@pytest.mark.parametrize("fetched", [False, True], ids=["control", "fetched-again"])
async def test_an_image_fetched_again_before_the_files_go_is_kept(
    durable_db: Maker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fetched: bool
) -> None:
    """A recordings job for an old day starts after the batch is read, and writes its first frame."""
    (image, other), _ = await _seed(durable_db, tmp_path, 2)
    real = retention.images_are_away

    async def fetch_again() -> None:
        async with durable_db() as db:
            db.add(
                Job(
                    title="t",
                    camera_safe_name="cam",
                    target_date=OLD,
                    interval=60,
                    status=JobStatus.RUNNING,
                    created_at=datetime.now(UTC),
                )
            )
            row = await db.scalar(
                select(Capture).where(Capture.file_name == image.name)
            )
            assert row is not None
            await capture_crud.delete_fetched_frame(
                db,
                camera_safe_name="cam",
                interval=60,
                timestamp=row.timestamp,
                failed_only=False,
            )
            db.add(_row(OLD, 0, image))
            await db.commit()
        await asyncio.to_thread(image.write_bytes, b"new")

    loop = asyncio.get_running_loop()

    def away(files: list[dict[str, Any]]) -> bool:
        if fetched and image.read_bytes() != b"new":
            time.sleep(0.05)
            asyncio.run_coroutine_threadsafe(fetch_again(), loop).result(10)
        return real(files)

    monkeypatch.setattr(retention, "images_are_away", away)
    if not fetched:
        await retention.prune_captures(CUT)
        assert not image.exists()
        return
    with pytest.raises(retention.PruneRefusedError, match="waiting or being made"):
        await retention.prune_captures(CUT)
    assert (image.exists(), other.exists()) == (True, False)
    async with durable_db() as db:
        names = await db.scalars(select(Capture.file_name))
        assert sorted(name for name in names if name) == [
            "new0.jpg",
            "new1.jpg",
            "old0.jpg",
        ]
