"""A stored process id stops an encode and nothing else: ids are used again after a restart."""

import asyncio
import shutil
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud import job_crud
from app.services.core.job_core_service import JobCoreService
from app.utils import ffmpeg
from app.workers.nightly_timelapse_service import NightlyTimelapseService
from tests.integration.test_images_the_video_lacks import DAY


async def _cancel(db: AsyncSession, job_id: str) -> None:
    await JobCoreService(db).cancel_job(job_id)


async def _clean_up(db: AsyncSession, _job_id: str) -> None:
    await JobCoreService(db).mark_stale_jobs_failed()


async def _start_again(db: AsyncSession, _job_id: str) -> None:
    await NightlyTimelapseService()._cleanup_stale_jobs(db)


Stop = Callable[[AsyncSession, str], Awaitable[None]]
STOPS = pytest.mark.parametrize(
    "stop", [_cancel, _clean_up, _start_again], ids=["cancel", "stale", "restart"]
)


@asynccontextmanager
async def _running(*command: str) -> AsyncIterator[asyncio.subprocess.Process]:
    process = await asyncio.create_subprocess_exec(*command)
    try:
        yield process
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


async def _job_with(db: AsyncSession, pid: int) -> str:
    job = await job_crud.create_job(
        db,
        title="t",
        camera_safe_name="cam_a",
        camera_id="id-a",
        target_date=DAY,
        interval=60,
        keep_images=True,
    )
    await job_crud.start_job(db, job.job_id)
    await job_crud.update_pid(db, job.job_id, pid)
    await db.flush()
    return job.job_id


@STOPS
async def test_another_program_with_the_id_is_left_alone(
    db: AsyncSession, stop: Stop
) -> None:
    async with _running(sys.executable, "-c", "import time; time.sleep(60)") as other:
        await stop(db, await _job_with(db, other.pid))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(other.wait(), 0.5)


@STOPS
async def test_an_encode_with_the_id_is_stopped(db: AsyncSession, stop: Stop) -> None:
    source = ["-re", "-f", "lavfi", "-i", "testsrc", "-t", "60", "-f", "null", "-"]
    path = shutil.which("ffmpeg")
    assert path
    async with _running(path, "-v", "quiet", *source) as encode:
        await stop(db, await _job_with(db, encode.pid))
        assert await asyncio.wait_for(encode.wait(), 10) != 0


def test_an_id_no_process_has_is_no_encode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ffmpeg, "PROC", tmp_path)
    assert ffmpeg.end_encode(4242) is False
