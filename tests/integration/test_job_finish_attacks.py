"""What must hold while a finished job is published and recorded, each beside its control."""

import asyncio
import types
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import config
from app.crud import job_crud, scheduler_settings_crud
from app.crud.user_crud import user_crud
from app.db.database import engine
from app.models import Capture, Job, Timelapse
from app.models.enum_model import CaptureStatus, JobStatus, JobType
from app.services.core import job_core_service
from app.services.core.job_core_service import JobProcessor
from app.utils import async_fs, ffmpeg
from app.workers.timelapse_service import TimelapseService

Maker = async_sessionmaker[AsyncSession]
DAY = date(2026, 10, 1)
FRAMES = 6
COMBINED_START = datetime(2026, 10, 1, 12, tzinfo=UTC)


async def _nothing() -> None:
    return None


async def _encode_new(output: Path) -> None:
    await asyncio.to_thread(output.write_bytes, b"new")


class Stage:
    """The real job processor with ffmpeg replaced, and a hook in each step."""

    def __init__(self, maker: Maker, root: Path) -> None:
        self.maker = maker
        self.processor = JobProcessor()
        self.folder = root / "images/cam_a/60s/2026/10/01"
        self.video = root / "videos/2026/10/cam_a/60s/cam_a_20261001_60s.mp4"
        self.encode: Callable[[Path], Awaitable[None]] = _encode_new
        self.check: Callable[[], Awaitable[None]] = _nothing
        self.thumbnail: Callable[[], Awaitable[None]] = _nothing

    async def add_job(
        self, *, keep_images: bool = False, combined: bool = False
    ) -> str:
        async with self.maker() as db:
            job = await job_crud.create_job(
                db,
                title="t",
                camera_safe_name="cam_a",
                camera_id="id-a",
                target_date=DAY,
                interval=60,
                keep_images=keep_images,
                job_type=JobType.HISTORICAL_COMBINED if combined else "live_daily",
                start_at=COMBINED_START if combined else None,
                end_at=COMBINED_START + timedelta(days=2) if combined else None,
                daily_window_start=time(0) if combined else None,
                daily_window_end=time(23, 59) if combined else None,
            )
            await db.commit()
            return job.job_id

    async def run(self, job_id: str) -> None:
        await self.processor._process_job(job_id, str(DAY), "cam_a", 60)

    async def job(self, job_id: str) -> Job | None:
        async with self.maker() as db:
            return await job_crud.get_by_job_id(db, job_id)

    async def status(self, job_id: str) -> str | None:
        job = await self.job(job_id)
        return job.status if job else None

    async def records(self) -> list[Timelapse]:
        async with self.maker() as db:
            return list(await db.scalars(select(Timelapse).order_by(Timelapse.id)))

    def images(self) -> int:
        return len(list(self.folder.glob("*.jpg")))

    def files(self) -> list[str]:
        return sorted(path.name for path in self.video.parent.iterdir())

    async def images_settle(self) -> int:
        """The images left; their files are deleted by a task of their own, given 2 s."""
        for _ in range(40):
            if self.images() == 0:
                break
            await asyncio.sleep(0.05)
        return self.images()


@pytest.fixture
async def stage(
    durable_db: Maker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Stage:
    monkeypatch.setattr(config, "IMAGE_OUTPUT_PATH", tmp_path / "images")
    monkeypatch.setattr(config, "VIDEO_OUTPUT_PATH", tmp_path / "videos")
    stage = Stage(durable_db, tmp_path)
    stage.folder.mkdir(parents=True)
    async with durable_db() as db:
        await scheduler_settings_crud.seed_default(db)
        for number in range(FRAMES):
            at = datetime(2026, 10, 1, 17, number, tzinfo=UTC)
            path = stage.folder / f"cam_a_{int(at.timestamp())}.jpg"
            path.write_bytes(b"\xff\xd8\xff")
            db.add(
                Capture(
                    camera_id="id-a",
                    camera_safe_name="cam_a",
                    timestamp=int(at.timestamp()),
                    capture_datetime=at,
                    capture_date=DAY,
                    interval=60,
                    status=CaptureStatus.SUCCESS,
                    file_path=str(path),
                    file_name=path.name,
                    file_size=1,
                )
            )
        await db.commit()

    async def create(_self: object, *args: Path, **named: Path) -> bool:
        output = named["output_path"] if "output_path" in named else args[1]
        await stage.encode(output)
        # As the real one: an encode without an output file failed
        return await async_fs.path_exists(output)

    async def decodes(*_a: object) -> bool:
        await stage.check()
        return True

    async def probe(*_a: object) -> tuple[float, str, int]:
        return 1.0, "1x1", FRAMES

    async def thumbnail(_video: Path, thumb: Path, *_a: object) -> bool:
        await stage.thumbnail()
        await asyncio.to_thread(thumb.write_bytes, b"thumb")
        return True

    monkeypatch.setattr(TimelapseService, "_create_video", create)
    monkeypatch.setattr(JobProcessor, "_validate_decodable", decodes)
    monkeypatch.setattr(ffmpeg, "probe_video_metadata", probe)
    monkeypatch.setattr(ffmpeg, "generate_thumbnail", thumbnail)
    return stage


@pytest.fixture
async def signed_in(stage: Stage, client: AsyncClient) -> AsyncClient:
    """An admin signed in through the real login route, whose account is really committed."""
    async with stage.maker() as db:
        await user_crud.create_user(db, username="boss", password="a-long-password-1")
        await db.commit()
    login = {"username": "boss", "password": "a-long-password-1"}
    assert (await client.post("/login", data=login)).status_code in {200, 302, 303}
    assert client.cookies
    return client


@pytest.mark.parametrize("locked", [False, True], ids=["control", "locked"])
async def test_a_job_whose_result_cannot_be_saved_is_not_half_done(
    short_lock_waits: None, stage: Stage, locked: bool
) -> None:
    """Keep Source Images is off, and another writer holds the database when the job ends."""
    job_id = await stage.add_job()
    async with engine.connect() as other:

        async def take_the_write_lock() -> None:
            await other.execute(text("SELECT 1"))  # its transaction begins IMMEDIATE

        if locked:
            stage.thumbnail = take_the_write_lock
        await stage.run(job_id)
    left = FRAMES if locked else await stage.images_settle()
    done = (await stage.status(job_id), len(await stage.records()), stage.images())
    assert left == stage.images()
    if locked:
        # Nothing is recorded and every image is there, so the video can be made again
        assert done == (JobStatus.RUNNING, 0, FRAMES)
    else:
        assert done == (JobStatus.COMPLETED, 1, 0)
        assert (await stage.records())[0].thumbnail_path == str(
            stage.video.with_name(f"{stage.video.stem}_thumb.jpg")
        )


@pytest.mark.parametrize("cut_off", [False, True], ids=["control", "restart"])
async def test_a_restart_during_the_thumbnail_leaves_nothing_undone(
    stage: Stage, cut_off: bool
) -> None:
    """A completed job is never run again, so what it had left to do stays undone."""
    waiting = asyncio.Event()

    async def hang() -> None:
        waiting.set()
        await asyncio.Event().wait()

    if cut_off:
        stage.thumbnail = hang
    job_id = await stage.add_job()
    task = asyncio.create_task(stage.run(job_id))
    if cut_off:
        await asyncio.wait_for(waiting.wait(), 10)
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    left = await stage.images_settle()
    # Either the job is still to be made again, or all of it is done
    assert (await stage.status(job_id), left) in [
        (JobStatus.COMPLETED, 0),
        (JobStatus.RUNNING, FRAMES),
    ]


@pytest.mark.parametrize("overlap", [False, True], ids=["control", "overlap"])
async def test_a_cancelled_job_leaves_its_replacement_alone(
    stage: Stage, signed_in: AsyncClient, overlap: bool
) -> None:
    """Cancel a job while its video is checked, then make the same day again at once.

    Two jobs run at a time by default. In the control the first one ends before the second starts.
    """
    checking, let_check_end = asyncio.Event(), asyncio.Event()

    async def hold_the_check() -> None:
        checking.set()
        await let_check_end.wait()

    stage.check = hold_the_check
    first = await stage.add_job(keep_images=True)
    run_first = asyncio.create_task(stage.run(first))
    await asyncio.wait_for(checking.wait(), 10)
    answer = await signed_in.post(f"/timelapses/job/{first}/cancel")
    assert answer.status_code == 200
    if not overlap:
        let_check_end.set()
        await run_first
    stage.check = _nothing

    first_had_ended: list[bool] = []

    async def encode_second(partial: Path) -> None:
        first_had_ended.append(run_first.done())
        await asyncio.to_thread(partial.write_bytes, b"second")

    stage.encode = encode_second
    second = await stage.add_job(keep_images=True)
    run_second = asyncio.create_task(stage.run(second))
    while await stage.status(second) == JobStatus.PENDING:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.2)  # time enough to encode, were it not waiting
    let_check_end.set()
    await asyncio.wait_for(asyncio.gather(run_first, run_second), 10)
    assert first_had_ended == [True]
    assert await stage.status(first) == JobStatus.CANCELLED
    assert await stage.status(second) == JobStatus.COMPLETED
    assert stage.video.read_bytes() == b"second"


@pytest.mark.parametrize("fault", [None, "rename", "record"])
async def test_a_fault_while_publishing_loses_no_video_and_can_be_tried_again(
    stage: Stage, monkeypatch: pytest.MonkeyPatch, fault: str | None
) -> None:
    await stage.run(await stage.add_job(keep_images=True))
    stage.video.write_bytes(b"earlier")
    before = (await stage.records())[0].id

    async def broken(*_a: object, **_k: object) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        if fault == "rename":
            patch.setattr(async_fs, "path_replace", broken)
        if fault == "record":
            patch.setattr(job_core_service.timelapse_crud, "create_from_dict", broken)
        job_id = await stage.add_job()
        await stage.run(job_id)
    records = await stage.records()
    assert len(records) == 1
    assert stage.video.exists()
    if fault is None:
        assert await stage.status(job_id) == JobStatus.COMPLETED
        return
    assert await stage.status(job_id) == JobStatus.FAILED
    assert (records[0].id, stage.images()) == (before, FRAMES)
    again = await stage.add_job()
    await stage.run(again)
    assert await stage.status(again) == JobStatus.COMPLETED
    assert (stage.video.read_bytes(), await stage.images_settle()) == (b"new", 0)


@pytest.mark.parametrize("cancel", [False, True])
async def test_a_kept_video_outlives_the_cancel_of_a_job_that_encoded_nothing(
    stage: Stage, signed_in: AsyncClient, cancel: bool
) -> None:
    await stage.run(await stage.add_job(keep_images=True))
    stage.video.write_bytes(b"earlier")
    before = (await stage.records())[0].id
    async with stage.maker() as db:
        await scheduler_settings_crud.update_settings(
            db, obj_in={"recreate_existing": False}
        )
        await db.commit()
    job_id = await stage.add_job()

    async def cancel_it() -> None:
        answer = await signed_in.post(f"/timelapses/job/{job_id}/cancel")
        assert answer.status_code == 200

    if cancel:
        stage.check = cancel_it
    await stage.run(job_id)
    expected = JobStatus.CANCELLED if cancel else JobStatus.COMPLETED
    assert await stage.status(job_id) == expected
    assert [record.id for record in await stage.records()] == [before]
    assert (stage.video.read_bytes(), stage.images()) == (b"earlier", FRAMES)


@pytest.mark.parametrize("ending", ["complete", "cancel", "stale", "remove"])
async def test_a_combined_job_that_was_ended_leaves_nothing_behind(
    stage: Stage, signed_in: AsyncClient, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    async def fetched(*_a: object) -> object:
        return types.SimpleNamespace(protect_failed=False, frames_succeeded=FRAMES)

    monkeypatch.setattr(
        job_core_service.HistoricalFetchCoreService, "run_historical_job", fetched
    )
    job_id = await stage.add_job(combined=True)
    url = f"/timelapses/job/{job_id}"

    async def end_it() -> None:
        if ending in {"cancel", "remove"}:
            assert (await signed_in.post(f"{url}/cancel")).status_code == 200
        if ending == "remove":
            assert (await signed_in.delete(url)).status_code == 200
        if ending == "stale":
            answer = await signed_in.post("/timelapses/jobs/cleanup-stale")
            assert answer.status_code == 200

    stage.check = end_it
    await stage.run(job_id)
    videos = [name for name in stage.files() if name.endswith(".mp4")]
    records = await stage.records()
    if ending == "complete":
        assert [record.file_name for record in records] == videos
        assert records[0].end_date == DAY + timedelta(days=2)
        assert records[0].camera_id == "id-a"
        return
    assert (videos, records, stage.images()) == ([], [], FRAMES)
    ended = {"cancel": JobStatus.CANCELLED, "stale": JobStatus.FAILED, "remove": None}
    assert await stage.status(job_id) == ended[ending]


async def test_a_video_can_be_deleted_only_once_its_thumbnail_is_there(
    stage: Stage, signed_in: AsyncClient
) -> None:
    """A thumbnail made after the delete would stay on disk with no record."""
    listed: list[int] = []

    async def look() -> None:
        listed.append(len(await stage.records()))

    stage.thumbnail = look
    await stage.run(await stage.add_job(keep_images=True))
    assert listed == [0]
    record = (await stage.records())[0]
    answer = await signed_in.delete(f"/timelapses/{record.id}")
    assert answer.status_code == 200
    assert await stage.records() == []
    assert stage.files() == []
