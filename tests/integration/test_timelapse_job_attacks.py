"""Attacks on the jobs that make timelapses and delete their source images."""

import asyncio
import contextlib
import fcntl
import json
import subprocess
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select, update

import app.workers.nightly_timelapse_service as nightly
import app.workers.timelapse_service as worker
from app.core import config
from app.crud import scheduler_settings_crud
from app.crud.user_crud import user_crud
from app.models import Capture, Job, Timelapse
from app.models.enum_model import JobStatus, JobType
from app.services.core.historical_fetch_core_service import fetch_windows
from app.services.core.job_core_service import JobCoreService
from app.utils.timezones import (
    business_day,
    end_of_business_day,
    start_of_business_day,
)
from tests.integration.test_images_the_video_lacks import (
    DAY,
    FRAMES,
    Archive,
    archive,
    draw,
)
from tests.integration.test_timelapse_of_captured_days import (
    LAST,
    Panel,
    keep_images,
    panel,
)

__all__ = ["archive", "panel"]


def _frames_in(path: str) -> int:
    said = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-count_frames",
            "-select_streams",
            "v",
            "-show_entries",
            "stream=nb_read_frames",
            "-of",
            "json",
            path,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return int(json.loads(said.stdout)["streams"][0]["nb_read_frames"])


async def _seen(archive: Archive) -> int:
    """How many frames the videos of the day have, all together."""
    paths = await asyncio.to_thread(
        lambda: [
            p for p in (archive.root / "videos").rglob("*.mp4") if "_to_" not in p.name
        ]
    )
    async with archive.maker() as db:
        recorded = set(await db.scalars(select(Timelapse.file_path)))
    assert {str(path) for path in paths} >= recorded
    return sum([await asyncio.to_thread(_frames_in, str(path)) for path in paths])


# --- A shorter video over the only copy of deleted images


@pytest.mark.parametrize("keep", [True, False], ids=["control-kept", "deleted"])
async def test_a_day_made_early_is_not_replaced_by_its_later_images(
    archive: Archive, keep: bool
) -> None:
    """Create at noon for today, then the day's job again once more was captured."""
    await archive.fill(DAY, first_hour=8)
    await archive.run(keep_images=keep)
    later = await archive.fill(DAY, first_hour=15)
    for path in later[3:]:
        await asyncio.to_thread(path.unlink)
    await archive.run(keep_images=keep)
    left = len(await asyncio.to_thread(lambda: list(later[0].parent.iterdir())))
    frames = await _seen(archive)
    assert frames + (0 if keep else left) >= FRAMES, (
        f"video {frames}, images left {left}"
    )


@pytest.mark.parametrize("stops", [False, True], ids=["control", "stopped"])
async def test_a_removal_stopped_between_batches_then_made_again(
    archive: Archive, monkeypatch: pytest.MonkeyPatch, stops: bool
) -> None:
    images = await archive.fill(DAY)
    monkeypatch.setattr(worker, "DELETE_BATCH", 3)
    real = worker.CaptureCleanupCoreService.delete_frames
    calls: list[int] = []

    async def delete_frames(self: Any, **kw: Any) -> Any:
        calls.append(1)
        if stops and len(calls) == 2:
            raise asyncio.CancelledError
        return await real(self, **kw)

    monkeypatch.setattr(
        worker.CaptureCleanupCoreService, "delete_frames", delete_frames
    )
    with contextlib.suppress(asyncio.CancelledError):
        await archive.run()
    left = [p for p in images if p.exists()]
    assert len(left) == (5 if stops else 0)
    assert await _seen(archive) == FRAMES
    await archive.run()
    assert await _seen(archive) == FRAMES + len(left)


@pytest.mark.parametrize("recorded", [True, False], ids=["control", "file-only"])
async def test_some_hours_do_not_replace_a_video_from_before_the_records(
    archive: Archive, recorded: bool
) -> None:
    await archive.fill(DAY, first_hour=2)
    await archive.fill(DAY, first_hour=3)
    await archive.run()
    if not recorded:
        async with archive.maker() as db:
            await db.execute(delete(Timelapse))
            await db.commit()
    await archive.fill(DAY)
    await archive.run(JobType.HISTORICAL, hours=(12, 13))
    assert await _seen(archive) == 3 * FRAMES


@pytest.mark.parametrize("first", [2 * FRAMES, FRAMES], ids=["control", "as-many"])
async def test_some_hours_do_not_replace_other_hours(
    archive: Archive, first: int
) -> None:
    """Fetch 02:00, then 12:00, of one day with Keep images off."""
    await archive.fill(DAY, first_hour=2)
    if first > FRAMES:
        await archive.fill(DAY, first_hour=3)
    await archive.run(JobType.HISTORICAL, hours=(2, 4))
    await archive.fill(DAY)
    job = await archive.run(JobType.HISTORICAL, hours=(12, 13))
    assert job.status == JobStatus.COMPLETED
    assert await _seen(archive) == first + FRAMES


@pytest.mark.parametrize("mixed", [False, True], ids=["control", "png-and-jpg"])
async def test_a_day_of_both_formats(archive: Archive, mixed: bool) -> None:
    await archive.fill(DAY, "png", first_hour=2)
    if mixed:
        await archive.fill(DAY, "jpg", first_hour=12)
    await archive.run()
    first = await _seen(archive)
    left = await archive.images()
    await archive.run()
    assert await _seen(archive) + len(await archive.images()) >= first + len(left)


async def test_a_ranges_message_says_what_a_day_of_both_formats_lost(
    panel: Panel,
) -> None:
    await keep_images(panel, False)
    await panel.archive.fill(DAY, "png", first_hour=2)
    await panel.archive.fill(DAY, "jpg", first_hour=12)
    await panel.archive.fill(LAST)
    text = await panel.preview(start_date=str(DAY), end_date=str(LAST))
    await panel.create_range()
    (job,) = await panel.finish()
    async with panel.archive.maker() as db:
        (video,) = await db.scalars(select(Timelapse))
    assert f"Images {video.frame_count} " in text or job.message != "Completed", (
        text,
        video.frame_count,
        job.message,
    )


@pytest.mark.parametrize("keep", [True, False], ids=["control-kept", "deleted"])
async def test_the_night_does_not_replace_what_was_made_at_noon(
    archive: Archive, monkeypatch: pytest.MonkeyPatch, keep: bool
) -> None:
    """Create for today at noon; the nightly run makes the day again from the afternoon."""
    monkeypatch.setattr(nightly, "get_job_processor", lambda: archive.processor)
    await archive.fill(DAY, first_hour=8)
    await archive.run(keep_images=keep)
    noon = datetime.now(UTC)
    drawn = await asyncio.to_thread(draw, archive.root / "late", 3, "jpg", "64x48")
    for n, image in enumerate(drawn):
        await archive.add(datetime(2026, 10, 1, 15, n, tzinfo=UTC), image)
    await nightly.NightlyTimelapseService()._create_timelapses_for_date(
        datetime(2026, 10, 1, tzinfo=UTC),
        enabled_intervals=[60],
        keep_images=keep,
        due_at=noon,
        missed=True,
    )
    async with archive.maker() as db:
        assert len(list(await db.scalars(select(Job)))) == 2
    frames = await _seen(archive)
    assert frames >= FRAMES, (
        f"the video has {frames}; {len(await archive.images())} images left"
    )


@pytest.mark.parametrize("left", ["control", "settling", "no-row"])
async def test_what_a_video_left_behind_does_not_replace_it(
    archive: Archive, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    """An image left out as too recent, or whose row was never written, is still on disk."""
    now = datetime.now(UTC)
    drawn = await asyncio.to_thread(
        draw, archive.root / "d", FRAMES + 1, "jpg", "64x48"
    )
    day = (now - timedelta(minutes=20)).date()
    for n, image in enumerate(drawn[:FRAMES]):
        await archive.add(now - timedelta(minutes=20, seconds=-n), image)
    if left == "settling":
        await archive.add(now, drawn[-1])
    elif left == "no-row":
        path = await archive.add(now - timedelta(minutes=10), drawn[-1])
        async with archive.maker() as db:
            await db.execute(delete(Capture).where(Capture.file_name == path.name))
            await db.commit()
    await archive.run(day=day)
    first = await _seen(archive)
    assert first >= FRAMES
    monkeypatch.setattr(worker, "SETTLING_SECONDS", -5)
    await archive.run(day=day)
    assert await _seen(archive) >= first


async def test_some_hours_do_not_replace_a_video_whose_count_is_not_known(
    archive: Archive,
) -> None:
    await archive.fill(DAY, first_hour=2)
    await archive.fill(DAY, first_hour=3)
    await archive.run()
    async with archive.maker() as db:
        await db.execute(update(Timelapse).values(frame_count=0))
        await db.commit()
    await archive.fill(DAY)
    await archive.run(JobType.HISTORICAL, hours=(12, 13))
    assert await _seen(archive) == 3 * FRAMES


@pytest.mark.parametrize("missing", [False, True], ids=["control", "file-gone"])
async def test_a_recorded_video_whose_file_is_gone_can_be_made(
    archive: Archive, missing: bool
) -> None:
    async with archive.maker() as db:
        await scheduler_settings_crud.update_settings(
            db, obj_in={"recreate_existing": False}
        )
        await db.commit()
    await archive.fill(DAY)
    first = await archive.run(keep_images=True)
    if missing:
        await asyncio.to_thread(Path(str(first.output_file)).unlink)
    job = await archive.run(keep_images=True)
    exists = await asyncio.to_thread(Path(str(first.output_file)).exists)
    assert exists or job.status == JobStatus.FAILED, (
        job.status,
        job.message,
        job.output_file,
    )


@pytest.mark.parametrize("two", [False, True], ids=["control", "two-in-one-file"])
@pytest.mark.parametrize("mode", ["day", "range"])
async def test_a_file_of_two_images_does_not_hide_a_missing_one(
    archive: Archive, two: bool, mode: str
) -> None:
    images = await archive.fill(DAY)
    data = await asyncio.to_thread(images[1].read_bytes)
    if two:
        await asyncio.to_thread(images[1].write_bytes, data + data)
    await asyncio.to_thread(images[4].write_bytes, bytes(4096))
    job = await archive.run(
        JobType.LIVE_DAILY if mode == "day" else JobType.HISTORICAL_COMBINED, last=DAY
    )
    assert images[4].exists(), (job.total_frames, job.message)


@pytest.mark.parametrize("queued", [False, True], ids=["control", "behind-the-day"])
async def test_a_range_that_lacks_a_whole_day_says_so(
    panel: Panel, queued: bool
) -> None:
    """The day's own job goes first and deletes its images; the range was promised them."""
    async with panel.archive.maker() as db:
        await scheduler_settings_crud.update_settings(
            db, obj_in={"keep_images": False, "concurrent_jobs": 1}
        )
        await db.commit()
    await panel.archive.fill(DAY)
    await panel.archive.fill(LAST)
    if queued:
        await panel.create(date=str(DAY))
    await panel.create_range()
    job = (await panel.finish())[-1]
    assert (job.total_frames == 2 * FRAMES) is not queued
    assert not queued or job.message != "Completed", (
        job.status,
        job.total_frames,
        job.message,
    )


async def test_a_cancel_during_the_removal_changes_nothing(
    archive: Archive, monkeypatch: pytest.MonkeyPatch
) -> None:
    await archive.fill(DAY)
    monkeypatch.setattr(worker, "DELETE_BATCH", 3)
    made = asyncio.create_task(archive.run())
    while not await archive.videos():
        await asyncio.sleep(0.02)
    async with archive.maker() as db:
        (job_id,) = await db.scalars(select(Job.job_id))
        await JobCoreService(db).cancel_job(job_id)
        await db.commit()
    job = await made
    assert job.status == JobStatus.COMPLETED
    assert await _seen(archive) == FRAMES
    assert await archive.images() == set()


async def test_who_is_no_administrator_makes_no_range(panel: Panel) -> None:
    await panel.archive.fill(DAY)
    async with panel.archive.maker() as db:
        await user_crud.create_user(
            db, username="guest", password="a-long-enough-password", is_admin=False
        )
        await db.commit()
    await panel.client.post(
        "/login", data={"username": "guest", "password": "a-long-enough-password"}
    )
    answer = await panel.client.post(
        "/timelapses/create",
        data={
            "camera_id": "id-a",
            "interval": 60,
            "start_date": str(DAY),
            "end_date": str(LAST),
        },
    )
    assert answer.status_code in (302, 303, 401, 403), answer.status_code
    assert await panel.jobs() == []


@pytest.mark.parametrize("stored", ["same", "other-root", "other-folder"])
async def test_a_row_stored_another_way(archive: Archive, stored: str) -> None:
    """A row whose path has another root goes; one that names another day's folder is not this one."""
    images = await archive.fill(DAY)
    new = {
        "same": str(images[0]),
        "other-root": str(images[0]).replace(str(archive.root), "/old/root"),
        "other-folder": str(images[0]).replace("/10/01/", "/10/02/"),
    }[stored]
    async with archive.maker() as db:
        await db.execute(
            update(Capture)
            .where(Capture.file_name == images[0].name)
            .values(file_path=new)
        )
        await db.commit()
    await archive.run()
    async with archive.maker() as db:
        rows = len(list(await db.scalars(select(Capture.id))))
    assert (images[0].exists(), rows) == (
        (True, 1) if stored == "other-folder" else (False, 0)
    )


@pytest.mark.parametrize("odd", ["gray", "yuv444p", "yuvj422p"])
async def test_a_run_whose_colours_change(archive: Archive, odd: str) -> None:
    images = await archive.fill(DAY)
    await archive.fill(DAY + timedelta(days=1), "png")
    path = archive.root / "odd.jpg"
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(images[4]),
            "-pix_fmt",
            odd,
            "-strict",
            "-1",
            str(path),
        ],
        check=True,
    )
    await asyncio.to_thread(
        images[4].write_bytes, await asyncio.to_thread(path.read_bytes)
    )
    job = await archive.run(
        JobType.HISTORICAL_COMBINED, last=DAY + timedelta(days=1), keep_images=True
    )
    assert job.total_frames == 2 * FRAMES, (job.status, job.message, job.error)

    def raw() -> bytes:
        return subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(job.output_file),
                "-f",
                "rawvideo",
                "-pix_fmt",
                "gray",
                "-",
            ],
            capture_output=True,
            check=True,
        ).stdout

    out = await asyncio.to_thread(raw)
    size = 64 * 48
    a, b = out[4 * size : 5 * size], out[12 * size : 13 * size]
    diff = sum(abs(x - y) for x, y in zip(a, b, strict=True)) / size
    assert diff < 15


@pytest.mark.parametrize("other", [False, True], ids=["control", "after-another"])
async def test_taking_the_nightly_turn_leaves_this_processes_jobs_alone(
    archive: Archive, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, other: bool
) -> None:
    """`main timelapse` holds the turn; a user's job is under way here when it ends."""
    monkeypatch.setattr(nightly, "DATABASE_DIR", tmp_path)
    monkeypatch.setattr(nightly, "TURN_SECONDS", 0.1)
    lock = (tmp_path / nightly.LOCK_FILE).open("a")
    if other:
        fcntl.flock(lock, fcntl.LOCK_EX)
    service = nightly.NightlyTimelapseService()
    service.running = True
    loop = asyncio.create_task(service._run_creation_loop())
    await asyncio.sleep(0.6)
    await archive.fill(DAY)
    day_lock = archive.processor._video_lock("cam_a", 60, str(DAY))
    await day_lock.acquire()
    made = asyncio.create_task(archive.run())
    await asyncio.sleep(0.6)
    lock.close()
    await asyncio.sleep(0.6)
    day_lock.release()
    job = await made
    loop.cancel()
    await asyncio.gather(loop, return_exceptions=True)
    assert job.status == JobStatus.COMPLETED, job.error


@pytest.mark.parametrize("at_once", [False, True], ids=["control", "rewritten"])
async def test_a_frame_fetched_again_after_the_encode_stays(
    archive: Archive, monkeypatch: pytest.MonkeyPatch, at_once: bool
) -> None:
    """A range's recordings fetch writes a day's frames while that day's own job ends."""
    images = await archive.fill(DAY)
    real = worker.TimelapseService.delete_spent_images

    async def later(self: Any, *a: Any) -> None:
        if at_once:
            await asyncio.sleep(0.02)
            await asyncio.to_thread(images[2].write_bytes, b"fetched again")
        await real(self, *a)

    monkeypatch.setattr(worker.TimelapseService, "delete_spent_images", later)
    await archive.run()
    assert images[2].exists() == at_once


# --- What ffmpeg makes of real files


@pytest.mark.parametrize("where", [0, 3, FRAMES - 1])
@pytest.mark.parametrize("bad", [b"junk" * 50, b"\0" * 4096, "truncated", "png-inside"])
@pytest.mark.parametrize("mode", ["day", "range", "runs"])
async def test_a_damaged_image_is_never_deleted_unseen(
    archive: Archive, where: int, bad: Any, mode: str
) -> None:
    images = await archive.fill(DAY)
    whole = await asyncio.to_thread(images[where].read_bytes)
    if bad == "truncated":
        bad = whole[:200]
    elif bad == "png-inside":
        (bad,) = await asyncio.to_thread(draw, archive.root / "odd", 1, "png", "64x48")
    await asyncio.to_thread(images[where].write_bytes, bad)
    if mode == "runs":
        await archive.fill(DAY + timedelta(days=1), "png", "128x96")
    job = await archive.run(
        JobType.LIVE_DAILY if mode == "day" else JobType.HISTORICAL_COMBINED,
        last=DAY + timedelta(days=1),
    )
    gone = not images[where].exists()
    if gone:
        assert job.total_frames == FRAMES * (2 if mode == "runs" else 1)


@pytest.mark.parametrize(
    "sizes", [("64x48", "64x48"), ("64x48", "160x120"), ("160x120", "64x48")]
)
async def test_a_run_whose_size_changes_is_shown_right(
    archive: Archive, sizes: tuple[str, str]
) -> None:
    """JPG days of two sizes, then a PNG day: every frame is near its source."""
    for n, (ext, size) in enumerate(
        [("jpg", sizes[0]), ("jpg", sizes[1]), ("png", "64x48")]
    ):
        await archive.fill(DAY + timedelta(days=n), ext, size)
    job = await archive.run(JobType.HISTORICAL_COMBINED, last=LAST, keep_images=False)
    assert job.status == JobStatus.COMPLETED, job.error
    assert job.total_frames == 3 * FRAMES, job.message

    def raw(video: str) -> bytes:
        return subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                video,
                "-vf",
                "scale=32:24",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "gray",
                "-",
            ],
            capture_output=True,
            check=True,
        ).stdout

    out = await asyncio.to_thread(raw, str(job.output_file))
    size = 32 * 24
    shots = [out[i : i + size] for i in range(0, len(out), size)]
    assert len(shots) == 3 * FRAMES
    diffs = []
    for n in range(FRAMES):
        for later in (FRAMES, 2 * FRAMES):
            diffs.append(
                sum(abs(a - b) for a, b in zip(shots[n], shots[n + later], strict=True))
                / size
            )
    assert max(diffs) < 25


# --- The panel


@pytest.mark.parametrize(
    "days",
    [
        ("2026-10-01", "2026-10-03"),
        ("0001-01-01", "2026-10-03"),
        ("2026-10-01", "9999-12-31"),
    ],
)
@pytest.mark.parametrize("zone", ["UTC", "America/Chicago", "Asia/Tokyo"])
async def test_far_dates_are_an_answer(
    panel: Panel, monkeypatch: pytest.MonkeyPatch, days: tuple[str, str], zone: str
) -> None:
    await panel.archive.fill(DAY)
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", zone)
    try:
        answer = await panel.client.post(
            "/timelapses/create",
            data={
                "camera_id": "id-a",
                "interval": 60,
                "start_date": days[0],
                "end_date": days[1],
            },
        )
    except OverflowError as e:
        pytest.fail(f"500: {e!r}")
    assert answer.status_code < 500
    (job,) = await panel.jobs()
    try:
        async with asyncio.timeout(10):
            (job,) = await panel.finish()
    except TimeoutError:
        for task in panel.archive.processor._jobs_in_flight:
            task.cancel()
        pytest.fail("the job is still looking for days after 10 s")
    assert job.status == JobStatus.COMPLETED, job.error


@pytest.mark.parametrize("renamed", [False, True], ids=["control", "renamed"])
async def test_the_preview_of_a_renamed_camera(panel: Panel, renamed: bool) -> None:
    """The first day was captured under the camera's old name."""
    await panel.archive.fill(DAY)
    await panel.archive.fill(LAST)
    if renamed:
        async with panel.archive.maker() as db:
            for row in await db.scalars(
                select(Capture).where(Capture.capture_date == DAY)
            ):
                new = Path(str(row.file_path).replace("cam_a", "old"))
                await asyncio.to_thread(new.parent.mkdir, parents=True, exist_ok=True)
                await asyncio.to_thread(Path(str(row.file_path)).rename, new)
                row.camera_safe_name, row.file_path, row.file_name = (
                    "old",
                    str(new),
                    new.name,
                )
            await db.commit()
    text = await panel.preview(start_date=str(DAY), end_date=str(LAST))
    await panel.create_range()
    (job,) = await panel.finish()
    assert f"Images {job.total_frames} " in text or "of" in (job.message or ""), (
        text,
        job.total_frames,
        job.message,
    )


@pytest.mark.parametrize("shared", [False, True], ids=["control", "shared-name"])
async def test_the_preview_counts_all_the_images_that_go(
    panel: Panel, shared: bool
) -> None:
    """Two cameras with one safe name share a folder."""
    await keep_images(panel, False)
    await panel.archive.fill(DAY, first_hour=2)
    await panel.archive.fill(LAST)
    if shared:
        async with panel.archive.maker() as db:
            await db.execute(
                update(Capture)
                .where(Capture.capture_date == DAY)
                .values(camera_id="id-b")
            )
            await db.commit()
    text = await panel.preview(start_date=str(DAY), end_date=str(LAST))
    await panel.create_range()
    await panel.finish()
    gone = 2 * FRAMES - len(await panel.archive.images())
    assert f"Images {gone} " in text, (gone, text)


# --- Daylight saving


def _minutes(
    start: datetime,
    end: datetime,
    daily_start: time | None = None,
    daily_end: time | None = None,
) -> list[datetime]:
    """Every minute of the spans a fetch covers."""
    return [
        datetime.fromtimestamp(at, UTC)
        for first, last in fetch_windows(
            start_at=start, end_at=end, daily_start=daily_start, daily_end=daily_end
        )
        for at in range(int(first.timestamp()), int(last.timestamp()), 60)
    ]


@pytest.mark.parametrize(
    "day,window,minutes",
    [
        (date(2026, 3, 7), (time(2, 30), time(4, 0)), 90),
        (date(2026, 3, 8), (time(2, 30), time(4, 0)), 60),
        (date(2026, 3, 8), (time(1, 30), time(2, 30)), 30),
        (date(2026, 3, 8), (time(0, 0), time(23, 59)), 22 * 60 + 59),
        (date(2026, 11, 1), (time(0, 0), time(23, 59)), 24 * 60 + 59),
        (date(2026, 11, 1), (time(1, 0), time(2, 0)), 120),
        (date(2026, 11, 1), (time(1, 0), time(1, 30)), 60),
        (date(2026, 11, 1), (time(1, 30), time(3, 0)), 120),
    ],
)
async def test_a_daily_window_across_a_clock_change(
    monkeypatch: pytest.MonkeyPatch, day: date, window: tuple[time, time], minutes: int
) -> None:
    """Every minute whose wall clock is in the window, and no other."""
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", "America/Chicago")
    zone = ZoneInfo("America/Chicago")
    start = datetime.combine(day, time(0), tzinfo=zone).astimezone(UTC)
    end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=zone).astimezone(
        UTC
    )
    got = _minutes(start, end, *window)
    outside = [t for t in got if not window[0] <= t.astimezone(zone).time() < window[1]]
    assert (len(got), len(outside)) == (minutes, 0)


async def test_a_mid_day_range_keeps_each_day_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", "America/Chicago")
    zone = ZoneInfo("America/Chicago")
    for first in (date(2026, 3, 7), date(2026, 10, 31)):
        start = datetime.combine(first, time(14, 7), tzinfo=zone).astimezone(UTC)
        end = datetime.combine(
            first + timedelta(days=2), time(9), tzinfo=zone
        ).astimezone(UTC)
        got = _minutes(start, end)
        assert len({t.timestamp() for t in got}) == (end - start).total_seconds() / 60
        windows = fetch_windows(
            start_at=start, end_at=end, daily_start=None, daily_end=None
        )
        assert all(
            a[1].timestamp() == b[0].timestamp()
            for a, b in zip(windows, windows[1:], strict=False)
        )


@pytest.mark.parametrize("where", [0, 3])
@pytest.mark.parametrize("mode", ["control-day", "range"])
async def test_one_damaged_image_costs_a_range_no_more_than_a_day(
    archive: Archive, mode: str, where: int
) -> None:
    images = await archive.fill(DAY)
    await asyncio.to_thread(images[where].write_bytes, b"junk" * 50)
    job = await archive.run(
        JobType.HISTORICAL_COMBINED if mode == "range" else JobType.LIVE_DAILY, last=DAY
    )
    assert (job.status, job.total_frames) == (JobStatus.COMPLETED, FRAMES - 1), (
        job.error,
        job.message,
    )


@pytest.mark.parametrize(
    ("zone", "day", "minutes"),
    [
        ("America/Chicago", date(2026, 11, 1), 1500),
        ("Africa/Cairo", date(2026, 10, 29), 1500),
        ("Africa/Cairo", date(2026, 10, 28), 1440),
    ],
)
def test_a_day_ends_where_the_next_one_begins(
    monkeypatch: pytest.MonkeyPatch, zone: str, day: date, minutes: int
) -> None:
    """Cairo sets its clocks back at midnight, so its day has two hours from 23:00."""
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", zone)
    last = end_of_business_day(day)
    assert business_day(last) == day
    length = last - start_of_business_day(day) + timedelta.resolution
    assert length == timedelta(minutes=minutes)
