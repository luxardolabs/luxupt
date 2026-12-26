"""With Keep Source Images off, only images the finished video really has are deleted.

The real job processor and the real ffmpeg: it skips an image it cannot read, ends its input at an
empty one, and reports success either way.
"""

import asyncio
import sqlite3
import subprocess
import types
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.workers.timelapse_service as worker
from app.core import config
from app.crud import job_crud, scheduler_settings_crud
from app.db.database import DATABASE_PATH
from app.models import Activity, Capture, Job, Timelapse
from app.models.enum_model import CaptureStatus, JobStatus, JobType
from app.services.core import job_core_service
from app.services.core.job_core_service import JobProcessor
from app.utils import capture_files
from app.utils.timezones import business_day

Maker = async_sessionmaker[AsyncSession]
DAY = date(2026, 10, 1)
FRAMES = 8


def _draw(folder: Path, count: int, ext: str, size: str) -> list[bytes]:
    folder.mkdir(parents=True, exist_ok=True)
    source = f"testsrc=size={size}:rate=1"
    command = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", source]
    subprocess.run(
        [*command, "-frames:v", str(count), str(folder / f"%03d.{ext}")], check=True
    )
    return [path.read_bytes() for path in sorted(folder.iterdir())]


class Archive:
    """Images on disk with their rows, and jobs run over them."""

    def __init__(self, maker: Maker, root: Path) -> None:
        self.maker = maker
        self.root = root
        self.processor = JobProcessor()

    async def fill(
        self, day: date, ext: str = "jpg", size: str = "64x48", first_hour: int = 12
    ) -> list[Path]:
        drawn = await asyncio.to_thread(
            _draw, self.root / f"draw-{day}-{ext}-{first_hour}", FRAMES, ext, size
        )
        start = datetime(day.year, day.month, day.day, first_hour, tzinfo=UTC)
        return [
            await self.add(start + timedelta(minutes=n), image, ext)
            for n, image in enumerate(drawn)
        ]

    async def add(self, at: datetime, image: bytes, ext: str = "jpg") -> Path:
        day = business_day(at)
        path = (
            self.root
            / f"images/cam_a/60s/{day:%Y/%m/%d}"
            / f"cam_a_{int(at.timestamp())}.{ext}"
        )
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(path.write_bytes, image)
        async with self.maker() as db:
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
                    file_size=len(image),
                )
            )
            await db.commit()
        return path

    async def run(
        self,
        job_type: JobType = JobType.LIVE_DAILY,
        *,
        day: date = DAY,
        last: date | None = None,
        hours: tuple[int, int] = (0, 24),
        keep_images: bool = False,
    ) -> Job:
        start = datetime(day.year, day.month, day.day, tzinfo=UTC)
        end = start + timedelta(days=(last - day).days if last else 0)
        ranged = job_type != JobType.LIVE_DAILY
        async with self.maker() as db:
            job = await job_crud.create_job(
                db,
                title="t",
                camera_safe_name="cam_a",
                camera_id="id-a",
                target_date=day,
                interval=60,
                keep_images=keep_images,
                job_type=job_type,
                start_at=start + timedelta(hours=hours[0]) if ranged else None,
                end_at=end + timedelta(hours=hours[1], seconds=-60) if ranged else None,
                daily_window_start=time(hours[0]) if ranged else None,
                daily_window_end=time(hours[1] - 1, 59) if ranged else None,
            )
            await db.commit()
        await self.processor._process_job(job.job_id, str(day), "cam_a", 60)
        async with self.maker() as db:
            ended = await job_crud.get_by_job_id(db, job.job_id)
        assert ended is not None
        return ended

    async def images(self) -> set[str]:
        """The names of the images still there; each still has its row."""
        files = await asyncio.to_thread(
            lambda: {p.name for p in (self.root / "images").rglob("cam_a_*")}
        )
        async with self.maker() as db:
            assert files == set(await db.scalars(select(Capture.file_name)))
        return files

    async def videos(self) -> list[tuple[date, int]]:
        async with self.maker() as db:
            rows = await db.scalars(select(Timelapse).order_by(Timelapse.id))
            return [(row.timelapse_date, row.frame_count or 0) for row in rows]


async def open_archive(
    maker: Maker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Archive:
    """An empty archive in `tmp_path`, whose recordings fetch brings nothing new."""
    monkeypatch.setattr(config, "IMAGE_OUTPUT_PATH", tmp_path / "images")
    monkeypatch.setattr(config, "VIDEO_OUTPUT_PATH", tmp_path / "videos")
    monkeypatch.setattr(config, "THUMBNAIL_CACHE_PATH", tmp_path / "thumbs")
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", "UTC")

    async def fetched(*_a: object) -> object:
        return types.SimpleNamespace(protect_failed=False, frames_succeeded=FRAMES)

    monkeypatch.setattr(
        job_core_service.HistoricalFetchCoreService, "run_historical_job", fetched
    )
    async with maker() as db:
        await scheduler_settings_crud.update_settings(db, obj_in={"preset": "veryfast"})
        await db.commit()
    return Archive(maker, tmp_path)


@pytest.fixture
async def archive(
    durable_db: Maker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Archive:
    return await open_archive(durable_db, monkeypatch, tmp_path)


@pytest.mark.parametrize("combined", [False, True], ids=["day", "range"])
async def test_an_empty_image_does_not_end_the_video(
    archive: Archive, combined: bool
) -> None:
    images = await archive.fill(DAY)
    images += await archive.fill(DAY + timedelta(days=1)) if combined else []
    await asyncio.to_thread(images[3].write_bytes, b"")

    job = await archive.run(
        JobType.HISTORICAL_COMBINED if combined else JobType.LIVE_DAILY,
        last=DAY + timedelta(days=1),
    )

    assert job.status == JobStatus.COMPLETED
    assert await archive.videos() == [(DAY, len(images) - 1)]
    assert await archive.images() == {images[3].name}


async def test_a_video_that_lacks_an_unreadable_image_deletes_none(
    archive: Archive,
) -> None:
    images = await archive.fill(DAY)
    await asyncio.to_thread(images[3].write_bytes, b"not an image at all")

    job = await archive.run()

    assert job.status == JobStatus.COMPLETED
    assert (
        job.message == f"The video has {FRAMES - 1} of {FRAMES} images. "
        "The images were kept."
    )
    assert await archive.images() == {path.name for path in images}


@pytest.mark.parametrize("formats", [("jpg", "png", "jpg"), ("png", "jpg", "png")])
async def test_a_range_whose_images_change_format_has_them_all(
    archive: Archive, formats: tuple[str, ...]
) -> None:
    """The camera's capture method was changed, and with it the size of its images."""
    for number, ext in enumerate(formats):
        size = "64x48" if ext == "jpg" else "128x96"
        await archive.fill(DAY + timedelta(days=number), ext, size)

    job = await archive.run(
        JobType.HISTORICAL_COMBINED, last=DAY + timedelta(days=len(formats) - 1)
    )

    assert job.status == JobStatus.COMPLETED
    assert await archive.videos() == [(DAY, len(formats) * FRAMES)]
    assert await archive.images() == set()


async def test_an_image_still_being_written_waits_for_the_next_video(
    archive: Archive,
) -> None:
    now = datetime.now(UTC)
    drawn = await asyncio.to_thread(_draw, archive.root / "draw", 4, "jpg", "64x48")
    day = (now - timedelta(minutes=4)).date()
    for number, image in enumerate(drawn[:3]):
        await archive.add(now - timedelta(minutes=4, seconds=-number), image)
    half = await archive.add(now, drawn[3][: len(drawn[3]) // 2])

    job = await archive.run(day=day)

    assert job.status == JobStatus.COMPLETED
    assert await archive.videos() == [(day, 3)]
    assert await archive.images() == {half.name}


@pytest.mark.parametrize("hours", [(0, 24), (12, 13)], ids=["control-day", "hour"])
async def test_a_few_hours_of_recordings_do_not_replace_the_days_longer_video(
    archive: Archive, hours: tuple[int, int]
) -> None:
    """The day's images were deleted once its video was made."""
    await archive.fill(DAY, first_hour=2)
    await archive.fill(DAY, first_hour=3)
    await archive.run()
    assert await archive.videos() == [(DAY, 2 * FRAMES)]
    await archive.fill(DAY)

    job = await archive.run(JobType.HISTORICAL, hours=hours)

    if hours == (0, 24):
        assert await archive.videos() == [(DAY, FRAMES)]
        return
    assert job.status == JobStatus.FAILED
    assert job.error == (
        "The day already has a video of 16 images, and this one would have 8, so it was "
        "not made. Delete that video first to replace it."
    )
    assert await archive.videos() == [(DAY, 2 * FRAMES)]


@pytest.mark.parametrize("keep", [True, False])
async def test_recordings_are_not_fetched_for_a_video_that_is_kept(
    archive: Archive, monkeypatch: pytest.MonkeyPatch, keep: bool
) -> None:
    """Recreate Existing is off: with Keep off, nothing would use or delete what was fetched."""
    async with archive.maker() as db:
        await scheduler_settings_crud.update_settings(
            db, obj_in={"recreate_existing": False}
        )
        await db.commit()
    await archive.fill(DAY)
    await archive.run()
    fetches: list[str] = []

    async def fetch(_self: object, job_id: str) -> object:
        fetches.append(job_id)
        await archive.fill(DAY)
        return types.SimpleNamespace(protect_failed=False, frames_succeeded=FRAMES)

    monkeypatch.setattr(
        job_core_service.HistoricalFetchCoreService, "run_historical_job", fetch
    )

    job = await archive.run(JobType.HISTORICAL, keep_images=keep)

    assert job.status == JobStatus.COMPLETED
    assert await archive.videos() == [(DAY, FRAMES)]
    assert len(fetches) == (1 if keep else 0)
    assert len(await archive.images()) == (FRAMES if keep else 0)


async def test_other_writers_get_the_database_while_a_days_images_go(
    archive: Archive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No batch's transaction is open while the one before it has its image files deleted."""
    await archive.fill(DAY)
    monkeypatch.setattr(worker, "DELETE_BATCH", 3)
    left: list[int] = []
    real = capture_files.delete_images

    def delete(captures: list[dict[str, Any]]) -> tuple[int, set[str], set[str]]:
        with sqlite3.connect(DATABASE_PATH, timeout=0.2) as other:
            other.execute("BEGIN IMMEDIATE")
            left.append(other.execute("SELECT count(*) FROM captures").fetchone()[0])
        other.close()
        return real(captures)

    monkeypatch.setattr(worker, "delete_images", delete)

    await archive.run()

    assert left == [5, 2, 0]
    assert await archive.images() == set()


async def test_a_range_waits_for_a_days_own_video_before_its_images_go(
    archive: Archive,
) -> None:
    """The day's job then has all of its images, and not those a removal had still to reach."""
    await archive.fill(DAY)
    lock = archive.processor._video_lock("cam_a", 60, str(DAY))
    await lock.acquire()
    made = asyncio.create_task(archive.run(JobType.HISTORICAL_COMBINED, last=DAY))
    for _ in range(200):
        await asyncio.sleep(0.05)
        if await archive.videos():
            break
    await asyncio.sleep(0.5)
    assert len(await archive.images()) == FRAMES
    lock.release()
    await made
    assert await archive.images() == set()


async def test_the_activity_log_has_a_jobs_start_and_its_end(archive: Archive) -> None:
    await archive.fill(DAY)
    await archive.run()
    await archive.run()
    last = DAY + timedelta(days=1)
    await archive.fill(DAY)
    await archive.run(JobType.HISTORICAL_COMBINED, last=last)

    async with archive.maker() as db:
        log = list(await db.scalars(select(Activity).order_by(Activity.id)))
    assert [entry.message for entry in log] == [
        "Started timelapse for cam_a on 2026-10-01",
        "Completed timelapse for cam_a on 2026-10-01",
        "Started timelapse for cam_a on 2026-10-01",
        "Failed timelapse for cam_a: There are no images to make a video of",
        "Started timelapse for cam_a on 2026-10-01 to 2026-10-02",
        "Completed timelapse for cam_a on 2026-10-01 to 2026-10-02",
    ]
