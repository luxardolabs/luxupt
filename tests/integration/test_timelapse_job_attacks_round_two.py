"""Round two of the attack on timelapse jobs: ways a video of deleted images can still be lost."""

import asyncio
import os
import signal
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import delete, select, update

import app.workers.timelapse_service as worker
from app.core import config
from app.crud import job_crud
from app.models import Capture, Timelapse
from app.models.enum_model import JobStatus, JobType
from app.workers.retention_service import prune_captures
from tests.integration.test_images_the_video_lacks import (
    DAY,
    FRAMES,
    Archive,
    archive,
    draw,
)
from tests.integration.test_timelapse_of_captured_days import (
    Panel,
    keep_images,
    panel,
)

__all__ = ["archive", "panel"]


async def _on_disk(archive: Archive) -> dict[str, int]:
    """Every finished video on disk with its frames."""

    def look() -> dict[str, int]:
        found = {}
        for path in sorted((archive.root / "videos").rglob("*.mp4")):
            said = subprocess.run(
                ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v"]
                + ["-show_entries", "stream=nb_read_frames", "-of", "csv=p=0"]
                + [str(path)],
                capture_output=True,
                text=True,
                check=True,
            )
            found[path.name] = int(said.stdout.strip().strip(","))
        return found

    return await asyncio.to_thread(look)


# --- The images of a video made with Keep on are deleted later, by something else


@pytest.mark.parametrize("how", ["control-job", "page", "retention"])
@pytest.mark.parametrize("keep", [True, False], ids=["keep", "no-keep"])
async def test_images_deleted_after_a_kept_video(
    panel: Panel, how: str, keep: bool
) -> None:
    """A morning video; its images deleted on the Images page or by age; then the afternoon."""
    archive = panel.archive
    await archive.fill(DAY, first_hour=8)
    await archive.run(keep_images=how != "control-job")
    if how == "page":
        async with archive.maker() as db:
            shown = list(await db.scalars(select(Capture.timestamp)))
        answer = await panel.client.delete(
            "/images/delete",
            params={
                "camera": "id-a",
                "date": str(DAY),
                "expected_count": len(shown),
                "expected_timestamp_sum": sum(shown),
            },
        )
        assert answer.status_code == 200, answer.text[:300]
        for _ in range(100):
            if not await asyncio.to_thread(
                lambda: list((archive.root / "images").rglob("*.jpg"))
            ):
                break
            await asyncio.sleep(0.05)
    elif how == "retention":
        await prune_captures(DAY + timedelta(days=1))
    assert await archive.images() == set()
    await archive.fill(DAY, first_hour=15)
    job = await archive.run(keep_images=keep)
    assert job.status == JobStatus.COMPLETED
    videos = await _on_disk(archive)
    assert sum(videos.values()) == 2 * FRAMES, f"the morning is lost: {videos}"


@pytest.mark.parametrize("keep", [False, True], ids=["control-off", "keep"])
async def test_an_old_video_and_a_new_job_that_keeps_its_images(
    archive: Archive, keep: bool
) -> None:
    """A video from before the column, its images deleted; other hours fetched with Keep on."""
    await archive.fill(DAY, first_hour=2)
    await archive.run(JobType.HISTORICAL, hours=(2, 3))
    async with archive.maker() as db:
        await db.execute(update(Timelapse).values(image_timestamps=None))
        await db.commit()
    assert await archive.images() == set()
    await archive.fill(DAY)
    await archive.run(JobType.HISTORICAL, hours=(12, 13), keep_images=keep)
    videos = await _on_disk(archive)
    assert sum(videos.values()) == 2 * FRAMES, f"02:00 is lost: {videos}"


@pytest.mark.parametrize(
    "bad", [b"junk" * 50, b"\xff\xd8\xff" + b"junk" * 50], ids=["control", "damaged"]
)
async def test_images_damaged_since_do_not_shorten_the_video(
    archive: Archive, bad: bytes
) -> None:
    """The first value is the control: a file that does not begin as an image."""
    images = await archive.fill(DAY)
    await archive.run(keep_images=True)
    for path in images[2:6]:
        await asyncio.to_thread(path.write_bytes, bad)
    await archive.run(keep_images=True)
    videos = await _on_disk(archive)
    assert max(videos.values()) == FRAMES, videos


# --- The video folder moved


@pytest.mark.parametrize("moved", [False, True], ids=["control", "moved"])
@pytest.mark.parametrize("keep", [True, False], ids=["keep", "no-keep"])
async def test_a_day_made_again_after_the_video_folder_changed(
    panel: Panel, monkeypatch: pytest.MonkeyPatch, moved: bool, keep: bool
) -> None:
    """VIDEO_OUTPUT_PATH names another folder now; the old one is still there."""
    archive = panel.archive
    await archive.fill(DAY)
    await archive.run(keep_images=True)
    if moved:
        monkeypatch.setattr(config, "VIDEO_OUTPUT_PATH", archive.root / "videos-new")
    job = await archive.run(keep_images=keep)
    assert job.status == JobStatus.COMPLETED
    async with archive.maker() as db:
        rows = list(await db.scalars(select(Timelapse).order_by(Timelapse.id)))
    answer = await panel.client.get(f"/timelapses/{rows[-1].id}/video")
    assert answer.status_code == 200, (rows[-1].file_path, answer.status_code)


@pytest.mark.parametrize("moved", [False, True], ids=["control", "files-moved-too"])
async def test_a_video_moved_with_its_folder_stays_listed(
    archive: Archive, monkeypatch: pytest.MonkeyPatch, moved: bool
) -> None:
    await archive.fill(DAY, first_hour=8)
    await archive.run()
    if moved:
        new = archive.root / "videos-new"
        await asyncio.to_thread((archive.root / "videos").rename, new)
        monkeypatch.setattr(config, "VIDEO_OUTPUT_PATH", new)
    await archive.fill(DAY, first_hour=15)
    await archive.run()
    assert len(await archive.videos()) == 2, await archive.videos()


# --- Two records on one file, and two videos of a day in the browser


@pytest.mark.parametrize("twice", [False, True], ids=["control", "two-records"])
async def test_two_records_of_one_file_become_one(
    archive: Archive, twice: bool
) -> None:
    await archive.fill(DAY)
    await archive.run(keep_images=True)
    if twice:
        async with archive.maker() as db:
            row = (await db.scalars(select(Timelapse))).one()
            data = {
                c.key: getattr(row, c.key)
                for c in Timelapse.__table__.columns
                if c.key != "id"
            }
            db.add(Timelapse(**data))
            await db.commit()
    await archive.run(keep_images=True)
    async with archive.maker() as db:
        paths = list(await db.scalars(select(Timelapse.file_path)))
    assert len(paths) == len(set(paths)), paths


async def test_deleting_one_of_two_videos_leaves_the_other(panel: Panel) -> None:
    archive = panel.archive
    for hour in (8, 15):
        await archive.fill(DAY, first_hour=hour)
        await archive.run()
    async with archive.maker() as db:
        rows = list(await db.scalars(select(Timelapse).order_by(Timelapse.id)))
    assert len({row.file_path for row in rows}) == 2
    assert len({row.thumbnail_path for row in rows}) == 2
    page = await panel.client.get("/timelapses/partials/list")
    stats = await panel.client.get("/timelapses/partials/stats")
    assert (page.status_code, stats.status_code) == (200, 200)
    for row in rows:
        for what in ("video", "thumbnail", "lightbox"):
            got = await panel.client.get(f"/timelapses/{row.id}/{what}")
            assert got.status_code == 200, (what, row.file_path)
    gone = await panel.client.delete(f"/timelapses/{rows[0].id}")
    assert gone.status_code == 200
    videos = await _on_disk(archive)
    assert list(videos) == [Path(str(rows[1].file_path)).name]
    assert (
        await panel.client.get(f"/timelapses/{rows[1].id}/thumbnail")
    ).status_code == 200


# --- What is left out


@pytest.mark.parametrize("png", ["none", "good", "empty"])
async def test_one_bad_png_does_not_cost_a_day_of_jpgs(
    archive: Archive, png: str
) -> None:
    await archive.fill(DAY)
    if png != "none":
        at = datetime(2026, 10, 1, 13, tzinfo=UTC)
        drawn = await asyncio.to_thread(draw, archive.root / "p", 1, "png", "64x48")
        await archive.add(at, drawn[0] if png == "good" else b"", "png")
    job = await archive.run()
    assert job.status == JobStatus.COMPLETED, job.error


@pytest.mark.parametrize("where", [None, 0, 3, FRAMES - 1])
@pytest.mark.parametrize("mode", ["day", "range", "mixed"])
async def test_an_image_that_only_begins_as_one(
    archive: Archive, where: int | None, mode: str
) -> None:
    """A disk that filled up: the file has an image's first bytes and nothing more."""
    images = await archive.fill(DAY)
    last = DAY
    if mode == "mixed":
        last += timedelta(days=1)
        await archive.fill(last, "png")
    if where is not None:
        await asyncio.to_thread(images[where].write_bytes, b"\xff\xd8\xff\xe0\0\x10JF")
    job = await archive.run(
        JobType.LIVE_DAILY if mode == "day" else JobType.HISTORICAL_COMBINED, last=last
    )
    assert job.status == JobStatus.COMPLETED, job.error
    wanted = (2 if mode == "mixed" else 1) * FRAMES - (where is not None)
    assert (await archive.videos())[0][1] == wanted, job.message
    if where is not None:
        assert images[where].exists()


@pytest.mark.parametrize("days", [8, 9])
async def test_more_format_changes_than_one_encode_follows(
    panel: Panel, days: int
) -> None:
    """Every image stays, and the panel's job says what to do."""
    await keep_images(panel, False)
    for n in range(days):
        await panel.archive.fill(DAY + timedelta(days=n), "png" if n % 2 else "jpg")
    await panel.create_range(DAY, DAY + timedelta(days=days - 1))
    (job,) = await panel.finish()
    if days == 8:
        assert (job.status, job.total_frames) == (JobStatus.COMPLETED, 8 * FRAMES)
        assert await panel.archive.images() == set()
    else:
        assert job.status == JobStatus.FAILED
        assert "Choose fewer days" in str(job.error)
        assert len(await panel.archive.images()) == days * FRAMES


# --- A day's own fetch while a range's images go


@pytest.mark.parametrize("during", [False, True], ids=["control", "during"])
async def test_a_day_fetched_while_a_range_deletes_it(
    archive: Archive, monkeypatch: pytest.MonkeyPatch, during: bool
) -> None:
    """Each image the day's fetch wrote is in the day's video or still on disk with its row."""
    images = await archive.fill(DAY)
    monkeypatch.setattr(worker, "DELETE_BATCH", 3)
    real = worker.delete_images
    fetched: list[int] = []

    def rewrite() -> None:
        for path in images:
            if path.exists():
                path.write_bytes(path.read_bytes() + b"\0")
                fetched.append(1)

    def delete_images(captures: list[dict[str, object]]) -> object:
        done = real(captures)
        if during and not fetched:
            rewrite()
        return done

    monkeypatch.setattr(worker, "delete_images", delete_images)
    await archive.run(JobType.HISTORICAL_COMBINED, last=DAY)
    assert len(await archive.images()) == len(fetched) == (5 if during else 0)


# --- Killed between a batch's commit and its files


CHILD = """
import asyncio, os, signal, sys
from datetime import date, timedelta
from app.services.core.job_core_service import JobProcessor
import app.workers.timelapse_service as worker
worker.DELETE_BATCH = 3
def die(_captures):
    os.kill(os.getpid(), signal.SIGKILL)
if sys.argv[2] == "die":
    worker.delete_images = die
asyncio.run(JobProcessor()._process_job(sys.argv[1], "2026-10-01", "cam_a", 60))
"""


@pytest.mark.parametrize("how", ["live", "die"])
async def test_killed_between_a_commit_and_its_files(
    archive: Archive, how: str
) -> None:
    """No image is lost; a day made again and again makes one more video, not one each time."""
    await archive.fill(DAY)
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
    env = os.environ | {
        "IMAGE_OUTPUT_PATH": str(archive.root / "images"),
        "VIDEO_OUTPUT_PATH": str(archive.root / "videos"),
        "THUMBNAIL_CACHE_PATH": str(archive.root / "thumbs"),
        "DISPLAY_TIMEZONE": "UTC",
        "PYTHONPATH": "/repo",
    }
    child = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", CHILD, job.job_id, how],
        env=env,
        capture_output=True,
        text=True,
    )
    assert child.returncode == (-signal.SIGKILL if how == "die" else 0), child.stderr
    assert max((await _on_disk(archive)).values()) == FRAMES
    if how == "live":
        assert await archive.images() == set()
        return
    for _ in range(3):
        await archive.run()
    videos = await _on_disk(archive)
    left = [p.name for p in (archive.root / "images").rglob("cam_a_*")]
    assert max(videos.values()) == FRAMES
    assert not left and len(videos) <= 2, (videos, "without a row:", left)


@pytest.mark.parametrize("row", [True, False], ids=["control", "no-row"])
async def test_a_row_less_image_makes_a_new_video_each_time(
    archive: Archive, row: bool
) -> None:
    """The same by hand: what no removal can delete is not made into ever more videos."""
    images = await archive.fill(DAY)
    async with archive.maker() as db:
        if not row:
            await db.execute(delete(Capture).where(Capture.file_name == images[0].name))
        await db.commit()
    for _ in range(4):
        await archive.run()
    videos = await _on_disk(archive)
    assert len(videos) <= 2, videos
