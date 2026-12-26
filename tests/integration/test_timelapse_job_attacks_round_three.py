"""What a timelapse job must survive: full disks, kills, damaged images and late answers."""

import asyncio
import errno
import os
import signal
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

import app.services.core.historical_fetch_core_service as fetching
import app.workers.nightly_timelapse_service as nightly
import app.workers.timelapse_service as worker
from app.crud import job_crud, scheduler_settings_crud
from app.db.database import get_db_context
from app.models import Activity, Timelapse
from app.models.enum_model import HistoricalFailure, JobStatus, JobType
from app.services.core.settings_core_service import SettingsCoreService
from tests.integration.test_images_the_video_lacks import (
    DAY,
    FRAMES,
    Archive,
    archive,
)
from tests.integration.test_timelapse_of_captured_days import Panel, panel

__all__ = ["archive", "panel"]

HEAD_ONLY = b"\xff\xd8\xff" + b"junk" * 50


def _videos(root: Path) -> dict[str, int]:
    """Every finished video on disk with its decoded frames."""
    found = {}
    for path in sorted((root / "videos").rglob("*.mp4")):
        if ".partial" in path.name:
            continue
        said = subprocess.run(
            ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v"]
            + ["-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(path)],
            capture_output=True,
            text=True,
            check=True,
        )
        found[path.name] = int(said.stdout.strip().strip(",") or 0)
    return found


async def _set(archive: Archive, **values: object) -> None:
    async with archive.maker() as db:
        await scheduler_settings_crud.update_settings(db, obj_in=values)
        await db.commit()


# --- 1. A video is replaced by one that lacks some of its images, once the day has more of them


@pytest.mark.parametrize("damaged", [0, 1, 4], ids=["control", "one", "four"])
@pytest.mark.parametrize("more", [True, False], ids=["day-goes-on", "control-same-day"])
async def test_damaged_images_hidden_by_later_ones(
    archive: Archive, damaged: int, more: bool
) -> None:
    """Made at noon with Keep on; some images damaged since; made again in the evening."""
    images = await archive.fill(DAY, first_hour=8)
    await archive.run(keep_images=True)
    for path in images[2 : 2 + damaged]:
        await asyncio.to_thread(path.write_bytes, HEAD_ONLY)
    if more:
        await archive.fill(DAY, first_hour=15)
    job = await archive.run(keep_images=True)
    assert job.status == JobStatus.COMPLETED
    videos = await asyncio.to_thread(_videos, archive.root)
    wanted = {FRAMES} if damaged else set()
    assert wanted <= set(videos.values()), (
        f"{damaged} images are in no video and on no disk: {videos}, {job.message}"
    )


@pytest.mark.parametrize("damaged", [0, 1], ids=["control", "one-damaged"])
async def test_a_damaged_image_makes_one_more_video_each_time(
    archive: Archive, damaged: int
) -> None:
    images = await archive.fill(DAY)
    await archive.run(keep_images=True)
    for path in images[2 : 2 + damaged]:
        await asyncio.to_thread(path.write_bytes, HEAD_ONLY)
    for _ in range(4):
        await archive.run(keep_images=True)
    assert len(await archive.videos()) <= 2, await archive.videos()


@pytest.mark.parametrize("cut", [False, True], ids=["control", "cut-short"])
async def test_images_cut_short_since(archive: Archive, cut: bool) -> None:
    """Half an image still decodes, as one frame that is grey below."""
    images = await archive.fill(DAY, size="640x480")
    await archive.run(keep_images=True)
    first = await asyncio.to_thread(_shades, archive.root)
    if cut:
        for path in images[2:6]:
            data = await asyncio.to_thread(path.read_bytes)
            await asyncio.to_thread(path.write_bytes, data[: len(data) // 3])
    job = await archive.run(keep_images=True)
    best = await asyncio.to_thread(_shades, archive.root)
    assert max(best) >= max(first) - 2, (first, best, job.message)


def _shades(root: Path) -> list[int]:
    """Per video, how many of its frames are drawn down to the last quarter."""
    counts = []
    for path in sorted((root / "videos").rglob("*.mp4")):
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path), "-vf", "scale=64:48"]
            + ["-f", "rawvideo", "-pix_fmt", "gray", "-"],
            capture_output=True,
            check=True,
        ).stdout
        size = 64 * 48
        frames = [raw[n : n + size] for n in range(0, len(raw), size)]
        counts.append(
            sum(max(f[-size // 4 :]) - min(f[-size // 4 :]) > 30 for f in frames)
        )
    return counts


# --- 2. The record a job replaces is named by an id that SQLite gives again


@pytest.mark.parametrize("deleted", [False, True], ids=["control", "deleted-meanwhile"])
async def test_a_job_deletes_the_record_of_another_days_video(
    panel: Panel, monkeypatch: pytest.MonkeyPatch, deleted: bool
) -> None:
    """During a remake the old video is deleted on the page, and another job finishes."""
    archive = panel.archive
    await _set(archive, concurrent_jobs=2)
    await archive.fill(DAY)
    await archive.run(keep_images=True)
    other = DAY + timedelta(days=1)
    await archive.fill(other)
    async with archive.maker() as db:
        old = (await db.scalars(select(Timelapse))).one().id
    real = worker.TimelapseService._create_video
    calls: list[int] = []

    async def create(self: Any, *args: Any, **kw: Any) -> bool:
        calls.append(1)
        if len(calls) == 1:
            if deleted:
                answer = await panel.client.delete(f"/timelapses/{old}")
                assert answer.status_code == 200
            await archive.run(day=other)
        return await real(self, *args, **kw)

    monkeypatch.setattr(worker.TimelapseService, "_create_video", create)
    await archive.run(keep_images=True)
    listed = {day for day, _ in await archive.videos()}
    left = [p for p in (archive.root / "images").rglob("*.jpg") if "/02/" in str(p)]
    assert listed == {DAY, other}, (
        f"listed {listed}; images of {other} left: {len(left)}; "
        f"on disk {await asyncio.to_thread(_videos, archive.root)}"
    )


@pytest.mark.parametrize("stale", [False, True], ids=["control", "stale-page"])
async def test_a_page_from_before_deletes_another_video(
    panel: Panel, stale: bool
) -> None:
    """The same id again: a video deleted in one tab, and once more in another left open."""
    archive = panel.archive
    await archive.fill(DAY)
    await archive.run()
    async with archive.maker() as db:
        old = (await db.scalars(select(Timelapse))).one().id
    assert (await panel.client.delete(f"/timelapses/{old}")).status_code == 200
    await archive.fill(DAY + timedelta(days=1))
    await archive.run(day=DAY + timedelta(days=1))
    if stale:
        await panel.client.delete(f"/timelapses/{old}")
    videos = await asyncio.to_thread(_videos, archive.root)
    assert videos, "the only copy of the next day's images is deleted"


# --- 3. The video is on the disk before its images go


async def test_the_video_is_on_the_disk_before_its_images_go(
    archive: Archive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A power cut soon after would else leave neither: a delete can reach the disk first."""
    await archive.fill(DAY)
    real_sync, real_delete = os.fsync, worker.delete_images
    synced: set[int] = set()
    before_the_delete: list[bool] = []

    def fsync(handle: int) -> None:
        synced.add(os.fstat(handle).st_ino)
        real_sync(handle)

    def look(captures: list[dict[str, Any]]) -> object:
        (video,) = (archive.root / "videos").rglob("*.mp4")
        needed = {video.stat().st_ino, video.parent.stat().st_ino}
        before_the_delete.append(needed <= synced)
        return real_delete(captures)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(worker, "delete_images", look)
    await archive.run()
    assert before_the_delete == [True]


# --- 4. An empty file under the day's name, with Recreate Existing off


@pytest.mark.parametrize(
    "size", [None, 0, 4096], ids=["control", "empty", "not-a-video"]
)
async def test_a_file_that_is_no_video_counts_as_the_days_video(
    archive: Archive, size: int | None
) -> None:
    await _set(archive, recreate_existing=False)
    await archive.fill(DAY)
    path = archive.root / "videos/2026/10/cam_a/60s/cam_a_20261001_60s.mp4"
    if size is not None:
        await asyncio.to_thread(path.parent.mkdir, parents=True)
        await asyncio.to_thread(path.write_bytes, bytes(size))
    job = await archive.run()
    async with archive.maker() as db:
        rows = [
            (r.file_path, r.frame_count) for r in await db.scalars(select(Timelapse))
        ]
    assert job.status == JobStatus.FAILED or (rows and rows[0][1] == FRAMES), (
        job.status,
        job.message,
        rows,
    )


# --- 5. A recordings fetch that cannot write destroys the image that was there


@pytest.mark.parametrize("full", [False, True], ids=["control", "disk-full"])
async def test_a_fetch_that_cannot_write_keeps_the_image(
    panel: Panel, monkeypatch: pytest.MonkeyPatch, full: bool
) -> None:
    archive = panel.archive
    monkeypatch.undo()
    images = await archive.fill(DAY)
    monkeypatch.setattr(fetching.config, "IMAGE_OUTPUT_PATH", archive.root / "images")
    monkeypatch.setattr(fetching.config, "DISPLAY_TIMEZONE", "UTC")
    good = await asyncio.to_thread(images[0].read_bytes)

    class Protect:
        def __init__(self, **_kw: object) -> None: ...

        async def __aenter__(self) -> Protect:
            return self

        async def __aexit__(self, *_a: object) -> None: ...

        async def historical_snapshot(self, *_a: object) -> bytes:
            return good

    async def creds(_self: object) -> tuple[str, str, str, bool]:
        return "https://protect.invalid", "u", "p", True

    def write_bytes(self: Path, data: bytes) -> int:
        with self.open("wb") as f:
            if full:
                raise OSError(errno.ENOSPC, "No space left on device")
            return f.write(data)

    monkeypatch.setattr(fetching, "ProtectClient", Protect)
    monkeypatch.setattr(SettingsCoreService, "get_protect_credentials", creds)
    monkeypatch.setattr(Path, "write_bytes", write_bytes)
    start = datetime(2026, 10, 1, 12, tzinfo=UTC)
    async with archive.maker() as db:
        job = await job_crud.create_job(
            db,
            title="t",
            camera_safe_name="cam_a",
            camera_id="id-a",
            target_date=DAY,
            interval=60,
            job_type=JobType.HISTORICAL,
            start_at=start,
            end_at=start + timedelta(minutes=FRAMES),
        )
        await db.commit()
    await fetching.HistoricalFetchCoreService().run_historical_job(job.job_id)
    sizes = [path.stat().st_size for path in images]
    assert all(sizes), f"images emptied: {sizes.count(0)} of {FRAMES}"


# --- 6. Killed, started again, made again


CHILD = """
import asyncio, os, signal, sys
from app.services.core.job_core_service import JobProcessor
import app.workers.timelapse_service as worker
how = sys.argv[2]
real = worker.TimelapseService.publish
async def publish(self):
    await real(self)
    os.kill(os.getpid(), signal.SIGKILL)
async def store(self, key, pid):
    await stored(self, key, pid)
    await asyncio.sleep(1)
    os.kill(os.getpid(), signal.SIGKILL)
stored = worker.TimelapseService._store_process_pid
if how == "publish":
    worker.TimelapseService.publish = publish
if how == "encode":
    worker.TimelapseService._store_process_pid = store
asyncio.run(JobProcessor()._process_job(sys.argv[1], "2026-10-01", "cam_a", 60))
"""


async def _child(
    archive: Archive, job_id: str, how: str
) -> subprocess.CompletedProcess[str]:
    env = os.environ | {
        "IMAGE_OUTPUT_PATH": str(archive.root / "images"),
        "VIDEO_OUTPUT_PATH": str(archive.root / "videos"),
        "THUMBNAIL_CACHE_PATH": str(archive.root / "thumbs"),
        "DISPLAY_TIMEZONE": "UTC",
        "PYTHONPATH": "/repo",
    }
    return await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", CHILD, job_id, how],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )


async def _killed(archive: Archive, how: str) -> str:
    async with archive.maker() as db:
        job = await job_crud.create_job(
            db,
            title="t",
            camera_safe_name="cam_a",
            camera_id="id-a",
            target_date=DAY,
            interval=60,
            keep_images=False,
        )
        await db.commit()
    child = await _child(archive, job.job_id, how)
    assert child.returncode == (0 if how == "live" else -signal.SIGKILL)
    async with get_db_context() as db:
        await nightly.NightlyTimelapseService()._cleanup_stale_jobs(db)
        await db.commit()
    return job.job_id


@pytest.mark.parametrize(
    "before", [None, True, False], ids=["first", "kept", "deleted"]
)
@pytest.mark.parametrize("how", ["live", "encode", "publish"])
async def test_killed_then_made_again(
    archive: Archive, how: str, before: bool | None
) -> None:
    if before is not None:
        await archive.fill(DAY, first_hour=8)
        await archive.run(keep_images=before)
    await archive.fill(DAY)
    total = FRAMES * (2 if before else 1)
    await _killed(archive, how)
    if how != "live":
        assert len(await archive.images()) == total
        await archive.run()
    assert await archive.images() == set()
    files = await asyncio.to_thread(_videos, archive.root)
    assert max(files.values()) == total
    async with archive.maker() as db:
        names = set(await db.scalars(select(Timelapse.file_name)))
    rest = {p.name for p in (archive.root / "videos").rglob("*") if p.is_file()}
    rest -= {n for name in names for n in (name, f"{Path(str(name)).stem}_thumb.jpg")}
    assert not rest, f"files no record names: {rest}; listed {names}"


@pytest.mark.parametrize("how", ["live", "encode"])
async def test_the_activity_log_of_a_killed_job(archive: Archive, how: str) -> None:
    await archive.fill(DAY)
    job_id = await _killed(archive, how)
    async with archive.maker() as db:
        log = [
            a.message for a in await db.scalars(select(Activity).order_by(Activity.id))
        ]
        job = await job_crud.get_by_job_id(db, job_id)
    assert job is not None
    assert len(log) == 2 and job.completed_at, (log, job.status, job.completed_at)


# --- 7. A camera Protect gives no recordings for


@pytest.mark.parametrize("fails", [False, True], ids=["control", "one-camera-fails"])
async def test_one_camera_without_recordings_does_not_hold_the_nights(
    archive: Archive, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    now = datetime.now(UTC)
    await _set(archive, enabled=True, source="historical")
    async with archive.maker() as db:
        await scheduler_settings_crud.settle(db, now - timedelta(days=3), ran=True)
        await db.commit()
    service = nightly.NightlyTimelapseService()
    tried: list[tuple[str, str]] = []

    async def targets(day: Any, *_a: Any, **_kw: Any) -> Any:
        some = [
            ("id", name, 60)
            for name in ("cam_a", "cam_b")
            if (day, name, 60) not in service._done_with
        ]
        return some, {(name, 60) for _, name, _ in some}

    async def create(name: str, _i: int, day: datetime, *_a: Any, **_kw: Any) -> Any:
        tried.append((name, str(day.date())))
        if fails and name == "cam_b":
            return JobStatus.FAILED, HistoricalFailure.PROTECT_FAILED
        return JobStatus.COMPLETED, None

    monkeypatch.setattr(service, "_targets", targets)
    monkeypatch.setattr(service, "_create_historical_job_with_job", create)
    nights = 0
    for _ in range(40):
        async with archive.maker() as db:
            settings = await scheduler_settings_crud.get_settings(db)
        service._retry_at = None
        nights += await service._run_next_due(settings)
    days = {day for _, day in tried}
    assert nights >= len(days) - (1 if fails else 0), (nights, days)
    assert max(tried.count(("cam_b", day)) for day in days) <= 40
    first = min(days)
    assert tried.count(("cam_b", first)) == (8 if fails else 1), tried
