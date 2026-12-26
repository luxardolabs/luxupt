"""One process at a time runs the nightly timelapses: `python -m app.main timelapse` beside the web
app must not end the web app's jobs as left over from a restart."""

import asyncio
import contextlib
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.workers.nightly_timelapse_service as worker
from app.crud import job_crud, scheduler_settings_crud
from app.db.database import DATABASE_DIR
from app.models.enum_model import JobStatus
from app.workers.nightly_timelapse_service import NightlyTimelapseService

HOLD = """
import fcntl, sys
lock = open(sys.argv[1], "a")
fcntl.flock(lock, fcntl.LOCK_EX)
print("held", flush=True)
sys.stdin.read()
"""


@pytest.mark.parametrize("beside", [False, True], ids=["control-alone", "beside"])
async def test_a_second_process_leaves_the_first_ones_jobs_alone(
    durable_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    beside: bool,
) -> None:
    monkeypatch.setattr(worker, "TURN_SECONDS", 0.05)
    async with durable_db() as db:
        await scheduler_settings_crud.update_settings(db, obj_in={"enabled": False})
        job = await job_crud.create_job(
            db,
            title="t",
            camera_safe_name="cam_a",
            target_date=date(2026, 10, 1),
            interval=60,
        )
        await job_crud.start_job(db, job.job_id)
        await db.commit()

    async def status() -> JobStatus:
        async with durable_db() as db:
            row = await job_crud.get_by_job_id(db, job.job_id)
        assert row is not None
        return row.status

    other: subprocess.Popen[str] | None = None
    if beside:
        lock = Path(DATABASE_DIR) / "nightly.lock"
        other = await asyncio.to_thread(
            subprocess.Popen,
            [sys.executable, "-c", HOLD, str(lock)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert other.stdout is not None
        assert await asyncio.to_thread(other.stdout.readline) == "held\n"

    service = NightlyTimelapseService()
    running = asyncio.create_task(service.start())
    await asyncio.sleep(1)
    assert await status() == (JobStatus.RUNNING if beside else JobStatus.FAILED)
    if other:
        await asyncio.to_thread(other.communicate, "")
        await asyncio.sleep(1)
        assert await status() == JobStatus.FAILED
    await service.stop()
    with contextlib.suppress(asyncio.CancelledError):
        await running
