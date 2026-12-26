"""A cancel the page confirmed must hold, whatever the worker does next."""

import asyncio
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.crud import job_crud
from app.models.enum_model import JobStatus
from app.models.timelapse_model import Timelapse
from app.services.core.job_core_service import JobProcessor
from app.utils import ffmpeg
from app.workers.timelapse_service import TimelapseService

DAY = date(2026, 10, 1)


async def _running_job(db: AsyncSession) -> str:
    job = await job_crud.create_job(
        db, title="t", camera_safe_name="front_door", target_date=DAY, interval=60
    )
    await job_crud.start_job(db, job.job_id)
    return job.job_id


async def _status(db: AsyncSession, job_id: str) -> str | None:
    db.expire_all()
    job = await job_crud.get_by_job_id(db, job_id)
    return job.status if job else None


@pytest.mark.parametrize("cancel_during_check", [False, True])
async def test_a_job_cancelled_while_its_video_is_checked_stays_cancelled(
    auth_client: AsyncClient,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cancel_during_check: bool,
) -> None:
    """The control (no cancel) completes; the cancelled one must not."""
    job_id = await _running_job(db)
    monkeypatch.setattr(config, "VIDEO_OUTPUT_PATH", tmp_path)
    video = tmp_path / "2026/10/front_door/60s/front_door_20261001_60s.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"earlier")
    new_encode = video.with_suffix(".partial.mp4")
    new_encode.write_bytes(b"new")
    service = TimelapseService()
    monkeypatch.setattr(service, "_unpublished", (new_encode, video))
    service.output_path = video

    async def probe(*_: object) -> tuple[float, str, int]:
        return 1.0, "10x10", 30

    async def thumbnail(_video: Path, thumb: Path, *_: object) -> bool:
        await asyncio.to_thread(thumb.write_bytes, b"thumb")
        return True

    async def decode(*_: object) -> bool:
        if cancel_during_check:
            answer = await auth_client.post(f"/timelapses/job/{job_id}/cancel")
            assert answer.status_code == 200
            assert await _status(db, job_id) == JobStatus.CANCELLED
        return True

    monkeypatch.setattr(ffmpeg, "probe_video_metadata", probe)
    monkeypatch.setattr(ffmpeg, "generate_thumbnail", thumbnail)
    processor = JobProcessor()
    monkeypatch.setattr(processor, "_validate_decodable", decode)
    finished = await processor._finalize_successful_job(
        job_id,
        "front_door",
        datetime(2026, 10, 1, tzinfo=UTC),
        60,
        service,
    )
    expected = JobStatus.CANCELLED if cancel_during_check else JobStatus.COMPLETED
    # `finished` is what lets the caller delete the source images.
    assert (await _status(db, job_id), finished) == (expected, not cancel_during_check)
    # The day's earlier video outlives a cancelled job, and the new encode does not.
    assert video.read_bytes() == (b"earlier" if cancel_during_check else b"new")
    assert not new_encode.exists()
    recorded = list(await db.scalars(select(Timelapse.thumbnail_path)))
    thumb = video.with_name("front_door_20261001_60s_thumb.jpg")
    assert recorded == ([] if cancel_during_check else [str(thumb)])
    left = [video] if cancel_during_check else [video, thumb]
    assert sorted(video.parent.iterdir()) == sorted(left)


@pytest.mark.parametrize("verb", ["POST", "DELETE"])
async def test_a_signed_out_visitor_changes_no_job(
    client: AsyncClient, db: AsyncSession, verb: str
) -> None:
    job_id = await _running_job(db)
    url = f"/timelapses/job/{job_id}" + ("/cancel" if verb == "POST" else "")
    answer = await client.request(verb, url)
    assert answer.status_code in {302, 303, 307, 401, 403}
    assert await _status(db, job_id) == JobStatus.RUNNING


@pytest.mark.parametrize(
    "job_id", ["%27);alert(1)//", "..%2F..%2Fjobs", "%00", "1 OR 1=1"]
)
async def test_an_odd_job_id_is_not_found(
    auth_client: AsyncClient, job_id: str
) -> None:
    assert (
        await auth_client.post(f"/timelapses/job/{job_id}/cancel")
    ).status_code == 404
