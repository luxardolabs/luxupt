"""Attacks on the lock one day's video is made under, each beside its control."""

import asyncio
import types
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import config
from app.crud import job_crud, scheduler_settings_crud
from app.crud.user_crud import user_crud
from app.models import Capture, Timelapse
from app.models.enum_model import CaptureStatus, JobStatus, JobType
from app.services.core import job_core_service
from app.services.core.job_core_service import JobProcessor
from app.utils import async_fs, ffmpeg
from app.workers.timelapse_service import TimelapseService

Maker = async_sessionmaker[AsyncSession]
DAY = date(2026, 10, 1)
FRAMES = 6


async def _nothing() -> None:
    return None


class Stage:
    """The real job processor with ffmpeg replaced; `encodes` is each encode that began."""

    def __init__(self, maker: Maker, root: Path) -> None:
        self.maker = maker
        self.root = root
        self.processor = JobProcessor()
        self.check: Callable[[], Awaitable[None]] = _nothing
        self.encodes: list[tuple[str, int]] = []
        self.decodable = True

    async def add_job(
        self, day: date = DAY, *, keep_images: bool = True, combined: bool = False
    ) -> str:
        start = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
        async with self.maker() as db:
            job = await job_crud.create_job(
                db,
                title="t",
                camera_safe_name="cam_a",
                camera_id="id-a",
                target_date=day,
                interval=60,
                keep_images=keep_images,
                job_type=JobType.HISTORICAL_COMBINED if combined else "live_daily",
                start_at=start if combined else None,
                end_at=start + timedelta(days=1, hours=6) if combined else None,
                daily_window_start=time(0) if combined else None,
                daily_window_end=time(23, 59) if combined else None,
            )
            await db.commit()
            return job.job_id

    def start(self, job_id: str, day: date = DAY) -> asyncio.Task[None]:
        return asyncio.create_task(
            self.processor._process_job(job_id, str(day), "cam_a", 60)
        )

    async def status(self, job_id: str) -> str | None:
        async with self.maker() as db:
            job = await job_crud.get_by_job_id(db, job_id)
        return job.status if job else None

    async def leaves(self, job_id: str, state: str) -> None:
        for _ in range(200):
            if await self.status(job_id) != state:
                return
            await asyncio.sleep(0.01)

    async def concurrency(self, jobs: int) -> None:
        async with self.maker() as db:
            await scheduler_settings_crud.update_settings(
                db, obj_in={"concurrent_jobs": jobs}
            )
            await db.commit()

    def hold_first_check(self) -> tuple[asyncio.Event, asyncio.Event]:
        """The next check waits: (it has begun, let it end). Later checks do not wait."""
        begun, end = asyncio.Event(), asyncio.Event()

        async def hold() -> None:
            self.check = _nothing
            begun.set()
            await end.wait()

        self.check = hold
        return begun, end


@pytest.fixture
async def stage(
    durable_db: Maker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Stage:
    monkeypatch.setattr(config, "IMAGE_OUTPUT_PATH", tmp_path / "images")
    monkeypatch.setattr(config, "VIDEO_OUTPUT_PATH", tmp_path / "videos")
    stage = Stage(durable_db, tmp_path)
    async with durable_db() as db:
        await scheduler_settings_crud.seed_default(db)
        for offset in range(3):
            day = DAY + timedelta(days=offset)
            folder = tmp_path / f"images/cam_a/60s/{day:%Y/%m/%d}"
            folder.mkdir(parents=True)
            for number in range(FRAMES):
                at = datetime(day.year, day.month, day.day, 17, number, tzinfo=UTC)
                path = folder / f"cam_a_{int(at.timestamp())}.jpg"
                path.write_bytes(b"\xff\xd8\xff")
                db.add(
                    Capture(
                        camera_id="id-a",
                        camera_safe_name="cam_a",
                        timestamp=int(at.timestamp()),
                        capture_datetime=at,
                        capture_date=day,
                        interval=60,
                        status=CaptureStatus.SUCCESS,
                        file_path=str(path),
                        file_name=path.name,
                        file_size=1,
                    )
                )
        await db.commit()

    async def create(
        _self: object,
        images_path: Path,
        output_path: Path,
        *_a: object,
        frame_files: list[Path] | None = None,
        **_k: object,
    ) -> bool:
        frames = frame_files or await async_fs.path_glob(images_path, "*.jpg")
        stage.encodes.append((output_path.name, len(frames)))
        await asyncio.to_thread(output_path.write_bytes, b"new")
        return True

    async def decodes(*_a: object) -> bool:
        await stage.check()
        return stage.decodable

    async def probe(*_a: object) -> tuple[float, str, int]:
        return 1.0, "1x1", FRAMES

    async def thumbnail(*_a: object) -> bool:
        return False

    async def fetched(*_a: object) -> object:
        return types.SimpleNamespace(protect_failed=False, frames_succeeded=FRAMES)

    monkeypatch.setattr(TimelapseService, "_create_video", create)
    monkeypatch.setattr(JobProcessor, "_validate_decodable", decodes)
    monkeypatch.setattr(ffmpeg, "probe_video_metadata", probe)
    monkeypatch.setattr(ffmpeg, "generate_thumbnail", thumbnail)
    monkeypatch.setattr(
        job_core_service.HistoricalFetchCoreService, "run_historical_job", fetched
    )
    return stage


@pytest.fixture
async def signed_in(stage: Stage, client: AsyncClient) -> AsyncClient:
    async with stage.maker() as db:
        await user_crud.create_user(db, username="boss", password="a-long-password-1")
        await db.commit()
    login = {"username": "boss", "password": "a-long-password-1"}
    assert (await client.post("/login", data=login)).status_code in {200, 302, 303}
    return client


@pytest.mark.parametrize("combined", [False, True], ids=["replacement", "combined"])
@pytest.mark.parametrize(
    "jobs", [1, 2], ids=["control-waits-for-slot", "waits-for-lock"]
)
@pytest.mark.parametrize("ending", ["cancel", "stale"])
async def test_a_job_ended_while_it_waits_never_encodes(
    stage: Stage, signed_in: AsyncClient, jobs: int, combined: bool, ending: str
) -> None:
    await stage.concurrency(jobs)
    begun, end = stage.hold_first_check()
    first = await stage.add_job()
    run_first = stage.start(first)
    await asyncio.wait_for(begun.wait(), 10)
    if not combined:
        # "Create" refuses a second job for the day until the first is cancelled
        answer = await signed_in.post(f"/timelapses/job/{first}/cancel")
        assert answer.status_code == 200
    second = await stage.add_job(combined=combined)
    run_second = stage.start(second)
    if jobs == 2:
        await stage.leaves(second, JobStatus.PENDING)
    await asyncio.sleep(0.3)
    before = list(stage.encodes)
    url = f"/timelapses/job/{second}/cancel"
    if ending == "stale":
        url = "/timelapses/jobs/cleanup-stale"
    assert (await signed_in.post(url)).status_code == 200
    ended_as = await stage.status(second)
    end.set()
    await asyncio.wait_for(asyncio.gather(run_first, run_second), 10)
    assert await stage.status(second) == ended_as
    assert stage.encodes == before


@pytest.mark.parametrize("offset", [1, 0], ids=["control-other-day", "same-first-day"])
async def test_a_combined_video_does_not_wait_for_another_file(
    stage: Stage, offset: int
) -> None:
    """A combined video has a file of its own, and other days need the slot it would hold."""
    await stage.concurrency(2)
    begun, end = stage.hold_first_check()
    run_daily = stage.start(await stage.add_job())
    await asyncio.wait_for(begun.wait(), 10)
    day = DAY + timedelta(days=offset)
    combined = await stage.add_job(day, combined=True)
    run_combined = stage.start(combined, day)
    await stage.leaves(combined, JobStatus.PENDING)
    other_day = DAY + timedelta(days=2)
    other = await stage.add_job(other_day)
    run_other = stage.start(other, other_day)
    await asyncio.sleep(1.5)
    states = (await stage.status(combined), await stage.status(other))
    end.set()
    await asyncio.wait_for(asyncio.gather(run_daily, run_combined, run_other), 10)
    assert states == (JobStatus.COMPLETED, JobStatus.COMPLETED)


@pytest.mark.parametrize("combined", [False, True], ids=["day", "combined"])
@pytest.mark.parametrize("lost", [False, True], ids=["control", "lost"])
async def test_a_video_that_lost_images_during_its_encode_deletes_none(
    stage: Stage, monkeypatch: pytest.MonkeyPatch, combined: bool, lost: bool
) -> None:
    """ffmpeg stops at the first missing image and reports success."""
    images = stage.root / "images"
    create = TimelapseService._create_video

    async def lose_one(self: TimelapseService, *a: Any, **k: Any) -> bool:
        made = await create(self, *a, **k)
        if lost:
            next(iter((images / f"cam_a/60s/{DAY:%Y/%m/%d}").iterdir())).unlink()
        return made

    monkeypatch.setattr(TimelapseService, "_create_video", lose_one)
    before = len(list(images.rglob("*.jpg")))
    job_id = await stage.add_job(keep_images=False, combined=combined)
    await stage.start(job_id)
    if not lost:
        assert await stage.status(job_id) == JobStatus.COMPLETED
        return
    await asyncio.sleep(0.3)
    assert await stage.status(job_id) == JobStatus.FAILED
    assert len(list(images.rglob("*.jpg"))) == before - 1
    assert list((stage.root / "videos").rglob("*.mp4")) == []


@pytest.mark.parametrize("keep", [True, False], ids=["control-keep", "delete"])
async def test_a_combined_video_has_the_frames_that_were_there_when_it_was_fetched(
    stage: Stage, keep: bool
) -> None:
    """The day's own job deletes its images when it ends, and the combined job waits for that."""
    await stage.concurrency(2)
    begun, end = stage.hold_first_check()
    run_daily = stage.start(await stage.add_job(keep_images=keep))
    await asyncio.wait_for(begun.wait(), 10)
    combined = await stage.add_job(combined=True)
    run_combined = stage.start(combined)
    await asyncio.sleep(1)
    end.set()
    await asyncio.wait_for(asyncio.gather(run_daily, run_combined), 10)
    await asyncio.sleep(0.5)
    async with stage.maker() as db:
        records = list(await db.scalars(select(Timelapse).order_by(Timelapse.id)))
    assert len(records) == 2
    assert await stage.status(combined) == JobStatus.COMPLETED
    frames = {name: count for name, count in stage.encodes if "_to_" in name}
    assert list(frames.values()) == [2 * FRAMES]


@pytest.mark.parametrize("fault", [None, "deleted", "undecodable"])
async def test_a_record_always_has_its_file_when_the_video_is_kept(
    stage: Stage, signed_in: AsyncClient, fault: str | None
) -> None:
    """Recreate Existing is off, and the day already has a video that the job only checks."""
    async with stage.maker() as db:
        await scheduler_settings_crud.update_settings(
            db, obj_in={"recreate_existing": False}
        )
        await db.commit()
    await stage.start(await stage.add_job())

    async def records() -> list[Timelapse]:
        async with stage.maker() as db:
            return list(await db.scalars(select(Timelapse)))

    before = (await records())[0]

    async def end_it() -> None:
        if fault == "deleted":
            answer = await signed_in.delete(f"/timelapses/{before.id}")
            assert answer.status_code == 200
        if fault == "undecodable":
            stage.decodable = False

    stage.check = end_it
    await stage.start(await stage.add_job())
    for record in await records():
        assert record.file_path is not None
        assert await async_fs.path_exists(Path(record.file_path))
