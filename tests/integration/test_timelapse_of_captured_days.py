"""One video of a range of days, from the images already captured, with no fetch from Protect."""

import asyncio
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.services.views.timelapses_view_service as timelapses_view
from app.crud import job_crud, scheduler_settings_crud
from app.crud.user_crud import user_crud
from app.db.database import engine
from app.models import Camera, Capture, Job, Timelapse
from app.models.enum_model import CaptureStatus, JobStatus, JobType
from app.services.core import job_core_service
from tests.integration.test_images_the_video_lacks import (
    DAY,
    FRAMES,
    Archive,
    open_archive,
)

Maker = async_sessionmaker[AsyncSession]
LAST = DAY + timedelta(days=2)
PASSWORD = "a-long-enough-password"


class Panel:
    """The create panel as an administrator uses it, over a real archive and a real encoder."""

    def __init__(self, archive: Archive, client: AsyncClient) -> None:
        self.archive = archive
        self.client = client

    async def create(self, **fields: object) -> str:
        form = {"camera_id": "id-a", "interval": 60} | fields
        answer = await self.client.post("/timelapses/create", data=form)
        assert answer.status_code == 200, answer.text[:300]
        return " ".join(answer.text.split())

    async def create_range(self, start: date = DAY, end: date = LAST) -> str:
        return await self.create(start_date=str(start), end_date=str(end))

    async def preview(self, **query: object) -> str:
        params = {"camera_id": "id-a", "interval": 60} | query
        answer = await self.client.get("/timelapses/partials/preview", params=params)
        assert answer.status_code == 200
        return " ".join(re.sub("<[^>]+>", " ", answer.text).split())

    async def finish(self) -> list[Job]:
        while tasks := list(self.archive.processor._jobs_in_flight):
            await asyncio.gather(*tasks)
        return await self.jobs()

    async def jobs(self) -> list[Job]:
        async with self.archive.maker() as db:
            return list(await db.scalars(select(Job).order_by(Job.id)))


@pytest.fixture
async def panel(
    durable_db: Maker,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Panel:
    archive = await open_archive(durable_db, monkeypatch, tmp_path)

    async def fetch(*_a: object) -> object:
        raise AssertionError("a range of captured images fetches nothing")

    monkeypatch.setattr(
        job_core_service.HistoricalFetchCoreService, "run_historical_job", fetch
    )
    monkeypatch.setattr(timelapses_view, "get_job_processor", lambda: archive.processor)
    async with durable_db() as db:
        db.add(
            Camera(
                camera_id="id-a",
                name="Front Door",
                safe_name="cam_a",
                video_mode="default",
                supports_full_hd_snapshot=False,
                state="CONNECTED",
            )
        )
        await user_crud.create_user(db, username="boss", password=PASSWORD)
        await db.commit()
    answer = await client.post(
        "/login", data={"username": "boss", "password": PASSWORD}
    )
    assert answer.status_code in (302, 303)
    return Panel(archive, client)


async def keep_images(panel: Panel, keep: bool) -> None:
    async with panel.archive.maker() as db:
        await scheduler_settings_crud.update_settings(db, obj_in={"keep_images": keep})
        await db.commit()


@pytest.mark.parametrize("keep", [True, False])
async def test_a_range_makes_one_video_and_follows_keep_source_images(
    panel: Panel, keep: bool
) -> None:
    """The middle day has no images, and the day after the range is not touched."""
    await keep_images(panel, keep)
    images = await panel.archive.fill(DAY) + await panel.archive.fill(LAST)
    outside = await panel.archive.fill(LAST + timedelta(days=1))

    said = await panel.create_range()
    (job,) = await panel.finish()

    assert "Timelapse job created" in said
    assert "2026-10-01 to 2026-10-03" in said
    assert (job.status, job.job_type) == (
        JobStatus.COMPLETED,
        JobType.COMBINED_EXISTING,
    )
    async with panel.archive.maker() as db:
        (video,) = await db.scalars(select(Timelapse))
    assert (video.timelapse_date, video.end_date) == (DAY, LAST)
    assert video.frame_count == 2 * FRAMES
    assert await asyncio.to_thread(Path(str(video.file_path)).is_file)
    kept = {path.name for path in outside} | (
        {path.name for path in images} if keep else set()
    )
    assert await panel.archive.images() == kept


async def test_the_preview_counts_the_images_and_says_what_happens_to_them(
    panel: Panel,
) -> None:
    await panel.archive.fill(DAY)
    await panel.archive.fill(LAST)
    async with panel.archive.maker() as db:
        failed = await db.scalar(select(Capture.id).limit(1))
        await db.execute(
            update(Capture)
            .where(Capture.id == failed)
            .values(status=CaptureStatus.FAILED)
        )
        await db.commit()
    dates = {"start_date": str(DAY), "end_date": str(LAST)}

    await keep_images(panel, True)
    text = await panel.preview(**dates)
    assert f"Images {2 * FRAMES - 1} " in text
    assert "2026-10-01 to 2026-10-03" in text
    assert "Front Door" in text
    assert "The images are kept" in text
    assert f"Images {FRAMES - 1} " in await panel.preview(date=str(DAY))

    await keep_images(panel, False)
    for query in (dates, {"date": str(DAY)}):
        assert "deleted once the video is finished" in await panel.preview(**query)
    empty = {"start_date": "2026-01-01", "end_date": "2026-01-31"}
    assert "No images" in await panel.preview(**empty)


async def test_a_range_without_images_or_the_wrong_way_round_is_refused(
    panel: Panel,
) -> None:
    await panel.archive.fill(DAY)
    empty = await panel.create_range(DAY + timedelta(days=1), LAST)
    assert "There are no images" in empty
    turned = await panel.create_range(LAST, DAY)
    assert "The last day is before the first day" in turned
    assert await panel.jobs() == []


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"start_date": "2026-10-01"},
        {"end_date": "2026-10-01"},
        {"start_date": "2026-10-01", "end_date": "2026-13-01"},
    ],
)
async def test_a_range_needs_both_of_its_days(
    panel: Panel, fields: dict[str, str]
) -> None:
    form = {"camera_id": "id-a", "interval": 60} | fields
    answer = await panel.client.post("/timelapses/create", data=form)
    assert answer.status_code == 422
    assert await panel.jobs() == []


async def test_a_range_of_one_day_is_that_days_own_video(panel: Panel) -> None:
    await panel.archive.fill(DAY)
    await panel.create_range(DAY, DAY)
    (job,) = await panel.finish()
    assert (job.status, job.job_type) == (JobStatus.COMPLETED, JobType.LIVE_DAILY)


async def test_a_range_and_its_first_day_are_made_side_by_side(panel: Panel) -> None:
    """The same range twice is refused; the day's own job is another video."""
    await panel.archive.fill(DAY)
    await panel.archive.fill(LAST)
    await panel.create_range()
    again = await panel.create_range()
    day = await panel.create(date=str(DAY))

    assert "already waiting or being made" in again
    assert "Timelapse job created" in day
    jobs = await panel.finish()
    assert [job.status for job in jobs] == [JobStatus.COMPLETED] * 2
    async with panel.archive.maker() as db:
        videos = list(await db.scalars(select(Timelapse.file_name)))
    assert len(set(videos)) == 2


async def test_the_panel_reads_no_captures_for_a_range(panel: Panel) -> None:
    """A half-year at 60 seconds is 260,000 captures: the counts come from the totals."""
    await panel.archive.fill(DAY)
    statements: list[str] = []

    def note(_c: object, _cur: object, statement: str, *_a: object) -> None:
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", note)
    try:
        dates = {"start_date": str(DAY), "end_date": str(LAST)}
        await panel.preview(**dates)
        for path in ("dates", "intervals"):
            answer = await panel.client.get(
                f"/timelapses/partials/{path}",
                params={"camera_id": "id-a", "by_range": "true"} | dates,
            )
            assert answer.status_code == 200
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", note)
    assert any("FROM capture_totals" in text for text in statements)
    assert not [text for text in statements if re.search(r"FROM captures\b", text)]


async def test_choosing_a_camera_offers_its_days_and_its_intervals(
    panel: Panel,
) -> None:
    await panel.archive.fill(DAY)
    await panel.archive.fill(LAST)

    async def get(path: str, **query: str) -> str:
        params = {"camera_id": "id-a"} | query
        answer = await panel.client.get(f"/timelapses/partials/{path}", params=params)
        assert answer.status_code == 200
        return answer.text

    one = await get("dates", by_range="false")
    assert '<option value="2026-10-01"' in one
    assert 'name="start_date"' not in one
    several = await get("dates", by_range="true")
    assert 'min="2026-10-01"' in several
    assert 'max="2026-10-03"' in several
    assert '<option value="60"' in await get(
        "intervals", start_date="2026-10-01", end_date="2026-10-02"
    )
    assert '<option value="60"' not in await get(
        "intervals", start_date="2026-10-02", end_date="2026-10-02"
    )


async def test_the_jobs_tab_shows_a_ranges_last_day_and_missing_images(
    panel: Panel,
) -> None:
    images = await panel.archive.fill(DAY)
    await panel.archive.fill(LAST)
    await asyncio.to_thread(images[2].write_bytes, b"\xff\xd8\xff but no image")
    await panel.create_range()
    await panel.finish()
    page = (await panel.client.get("/timelapses/partials/completed")).text
    assert "2026-10-01 to 2026-10-03" in " ".join(page.split())
    assert "The video has 15 of 16 images." in page


async def test_a_later_days_frame_is_shown_from_its_own_folder(panel: Panel) -> None:
    at = datetime(2026, 10, 3, 18, tzinfo=UTC)
    async with panel.archive.maker() as db:
        job = await job_crud.create_job(
            db,
            title="t",
            camera_safe_name="cam_a",
            target_date=DAY,
            interval=60,
            job_type=JobType.COMBINED_EXISTING,
        )
        await job_crud.start_job(db, job.job_id)
        await job_crud.update_progress(
            db, job.job_id, progress=50, current_image=str(int(at.timestamp()))
        )
        await db.commit()
    card = await panel.client.get(f"/timelapses/partials/job/{job.job_id}")
    assert "/cam_a/60/2026-10-03/" in card.text


async def test_a_running_range_does_not_hold_up_its_first_days_job(
    db: AsyncSession,
) -> None:
    for job_type in (JobType.COMBINED_EXISTING, JobType.HISTORICAL_COMBINED):
        await job_crud.create_job(
            db,
            title="t",
            camera_safe_name="cam_a",
            target_date=DAY,
            interval=60,
            job_type=job_type,
        )
    found = await job_crud.get_job_for_camera_date(
        db, camera_safe_name="cam_a", target_date=DAY, interval=60
    )
    assert found is None
