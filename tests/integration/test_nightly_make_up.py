"""A night the scheduler missed is reported and made up; one it dealt with is left alone."""

import asyncio
import types
from datetime import UTC, date, datetime, time, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.workers.nightly_timelapse_service as worker
from app.clients.camera_manager import CameraManagerSettings
from app.core import config
from app.crud import job_crud, scheduler_settings_crud
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.models import Activity, Capture, Job, SchedulerSettings
from app.models.enum_model import (
    ActivityType,
    CaptureStatus,
    HealthStatus,
    JobStatus,
    ScheduleSource,
)
from app.services.core.health_core_service import HealthCoreService
from app.services.core.retention_core_service import RetentionCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.utils.timezones import business_day
from app.workers.nightly_timelapse_service import NightlyTimelapseService

Maker = async_sessionmaker[AsyncSession]
OLD = "https://old.invalid/v1"
NEW = "https://new.invalid/v1"


class _Protect:
    """A Protect console that answers only at the address it has now."""

    asked: list[str]

    def __init__(self) -> None:
        self.address = NEW
        self.asked = []

    def manager(self, settings: CameraManagerSettings) -> object:
        console = self

        class _Manager:
            async def __aenter__(self) -> _Manager:
                return self

            async def __aexit__(self, *_exc: object) -> None:
                return None

            async def get_cameras(self) -> list[object]:
                console.asked.append(settings.base_url)
                if settings.base_url != console.address:
                    raise ConnectionError("no route to the console")
                return [types.SimpleNamespace(id="cam-1", safe_name="cam_a")]

        return _Manager()


@pytest.fixture
def protect(monkeypatch: pytest.MonkeyPatch) -> _Protect:
    console = _Protect()
    monkeypatch.setattr(worker, "CameraManager", console.manager)
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", "UTC")
    monkeypatch.setattr(config, "UNIFI_PROTECT_BASE_URL", "")
    monkeypatch.setattr(config, "UNIFI_PROTECT_API_KEY", "")
    return console


@pytest.fixture
def made(monkeypatch: pytest.MonkeyPatch, durable_db: Maker) -> list[tuple[str, str]]:
    """Finish each job at once; record the (day, camera) it was for."""
    calls: list[tuple[str, str]] = []

    async def process(job_id: str, day: str, camera: str, _interval: int) -> None:
        calls.append((day, camera))
        async with durable_db() as db:
            await job_crud.complete_job(db, job_id)
            await db.commit()

    monkeypatch.setattr(
        worker,
        "get_job_processor",
        lambda: types.SimpleNamespace(_process_job=process),
    )
    return calls


NOW = datetime.now(UTC)
TODAY = business_day(NOW)


def _day(ago: int) -> date:
    return (NOW - timedelta(days=ago)).date()


async def _setup(
    maker: Maker,
    *,
    nights_behind: int,
    base_url: str = NEW,
    captured: tuple[int, ...] = (),
    source: ScheduleSource = ScheduleSource.CAPTURED,
    enabled: bool = True,
) -> SchedulerSettings:
    """A scheduler whose run was due an hour ago, `nights_behind` nights unsettled."""
    due = NOW - timedelta(hours=1)
    async with maker() as db:
        await scheduler_settings_crud.seed_default(db)
        await fetch_settings_crud.seed_default(db)
        await fetch_settings_crud.update_settings(
            db, obj_in={"base_url": base_url, "api_key": "k", "intervals": [60]}
        )
        settings = await scheduler_settings_crud.update_settings(
            db,
            obj_in={
                "enabled": enabled,
                "source": source,
                "days_ago": 1,
                "run_time": time(due.hour, due.minute),
                "settled_until": due - timedelta(days=nights_behind, minutes=-1),
            },
        )
        for ago in captured:
            at = datetime.combine(_day(ago), time(12), tzinfo=UTC)
            db.add(
                Capture(
                    camera_id="cam-1",
                    camera_safe_name="cam_a",
                    timestamp=int(at.timestamp()),
                    capture_datetime=at,
                    capture_date=_day(ago),
                    interval=60,
                    status=CaptureStatus.SUCCESS,
                    file_path=f"/nowhere/{ago}.jpg",
                    file_size=1,
                )
            )
        await db.commit()
    return settings


async def _tick(service: NightlyTimelapseService) -> bool:
    settings = await service._read_schedule(start=False)
    assert settings is not None
    return await service._run_next_due(settings)


async def _forget_reports(maker: Maker) -> None:
    async with maker() as db:
        await scheduler_settings_crud.update_settings(
            db, obj_in={"reported_until": None}
        )
        await db.commit()


async def _missed_entries(maker: Maker) -> list[str]:
    async with maker() as db:
        return list(
            await db.scalars(
                select(Activity.message)
                .where(Activity.activity_type == ActivityType.ERROR)
                .order_by(Activity.id)
            )
        )


async def test_a_run_uses_the_protect_address_saved_after_the_service_started(
    durable_db: Maker,
    protect: _Protect,
    made: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An on-time run asks Protect for the cameras.
    monkeypatch.setattr(worker, "MISSED_AFTER", timedelta(days=1))
    await _setup(durable_db, nights_behind=1, base_url=OLD)
    service = NightlyTimelapseService()
    assert not await _tick(service)

    async with durable_db() as db:
        await fetch_settings_crud.update_settings(db, obj_in={"base_url": NEW})
        await db.commit()
    service._retry_at = None

    assert await _tick(service)
    assert protect.asked[-1] == NEW
    assert made == [(str(_day(1)), "cam_a")]


async def test_missed_nights_are_reported_once_and_made_from_their_images(
    durable_db: Maker, protect: _Protect, made: list[tuple[str, str]]
) -> None:
    protect.address = "gone"
    await _setup(durable_db, nights_behind=3, captured=(3, 1))
    service = NightlyTimelapseService()

    while await _tick(service):
        pass

    # The day between has no images, so it gets no video and no failed job.
    assert made == [(str(_day(3)), "cam_a"), (str(_day(1)), "cam_a")]
    entries = await _missed_entries(durable_db)
    assert len(entries) == 1
    assert f"{_day(3)} to {_day(1)}" in entries[0]


async def test_a_failed_run_is_tried_again_and_says_why(
    durable_db: Maker,
    protect: _Protect,
    made: list[tuple[str, str]],
) -> None:
    protect.address = "gone"
    await _setup(durable_db, nights_behind=1, source=ScheduleSource.HISTORICAL)
    service = NightlyTimelapseService()
    assert not await _tick(service)
    asked = len(protect.asked)

    assert not await _tick(service)
    assert len(protect.asked) == asked, "it waits before it tries again"

    service._retry_at = None
    await _forget_reports(durable_db)
    protect.address = NEW
    assert await _tick(service)
    assert made == [(str(_day(1)), "cam_a")]
    assert "Protect did not answer" in (await _missed_entries(durable_db))[-1]


async def test_a_video_finished_since_the_run_was_due_is_not_made_again(
    durable_db: Maker, protect: _Protect, made: list[tuple[str, str]]
) -> None:
    await _setup(durable_db, nights_behind=1, captured=(1,))
    async with durable_db() as db:
        job = await job_crud.create_job(
            db,
            title="t",
            camera_safe_name="cam_a",
            target_date=_day(1),
            interval=60,
        )
        await job_crud.complete_job(db, job.job_id)
        await db.commit()

    assert await _tick(NightlyTimelapseService())
    assert made == []


async def test_a_night_cut_off_by_a_restart_is_made_again(
    durable_db: Maker, protect: _Protect, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _setup(durable_db, nights_behind=1, captured=(1,))
    started = asyncio.Event()

    async def encoding(*_args: object) -> None:
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        worker,
        "get_job_processor",
        lambda: types.SimpleNamespace(_process_job=encoding),
    )
    run = asyncio.create_task(_tick(NightlyTimelapseService()))
    await asyncio.wait_for(started.wait(), 5)
    run.cancel()
    await asyncio.gather(run, return_exceptions=True)

    calls: list[str] = []

    async def process(job_id: str, day: str, *_rest: object) -> None:
        calls.append(day)
        async with durable_db() as db:
            await job_crud.complete_job(db, job_id)
            await db.commit()

    monkeypatch.setattr(
        worker,
        "get_job_processor",
        lambda: types.SimpleNamespace(_process_job=process),
    )
    service = NightlyTimelapseService()
    assert await service._read_schedule(start=True)
    assert await _tick(service)
    assert calls == [str(_day(1))]


async def test_turning_the_scheduler_on_makes_up_nothing(
    durable_db: Maker, protect: _Protect, made: list[tuple[str, str]]
) -> None:
    await _setup(durable_db, nights_behind=10, captured=(3, 2, 1), enabled=False)
    async with durable_db() as db:
        await SettingsCoreService(db).update_scheduler_settings({"enabled": True})
        await db.commit()

    assert not await _tick(NightlyTimelapseService())
    assert made == []


@pytest.mark.parametrize("settled", [None, NOW + timedelta(days=400)])
async def test_a_schedule_with_no_usable_start_begins_now(
    durable_db: Maker,
    protect: _Protect,
    made: list[tuple[str, str]],
    settled: datetime | None,
) -> None:
    await _setup(durable_db, nights_behind=1, captured=(1,))
    async with durable_db() as db:
        await scheduler_settings_crud.update_settings(
            db, obj_in={"settled_until": settled}
        )
        await db.commit()

    assert not await _tick(NightlyTimelapseService())
    async with durable_db() as db:
        stored = (await scheduler_settings_crud.get_settings(db)).settled_until
    assert stored is not None
    assert NOW <= stored <= datetime.now(UTC)
    assert made == []


@pytest.mark.parametrize(
    ("nights", "job", "status"),
    [
        (0, None, HealthStatus.HEALTHY),
        (1, JobStatus.RUNNING, HealthStatus.HEALTHY),
        (1, None, HealthStatus.DEGRADED),
        (2, JobStatus.RUNNING, HealthStatus.DEGRADED),
    ],
)
async def test_health_counts_the_missed_nights(
    durable_db: Maker,
    protect: _Protect,
    monkeypatch: pytest.MonkeyPatch,
    nights: int,
    job: JobStatus | None,
    status: HealthStatus,
) -> None:
    monkeypatch.setattr(
        "app.services.core.health_core_service.NIGHTLY_GRACE", timedelta(minutes=30)
    )
    await _setup(durable_db, nights_behind=nights)
    async with durable_db() as db:
        if job:
            row = await job_crud.create_job(
                db, title="t", camera_safe_name="c", target_date=_day(1), interval=60
            )
            row.status = job
            await db.flush()
        check = await HealthCoreService().check_nightly_timelapse(db)
        await db.rollback()
    assert check["status"] == status
    assert check["nights_missed"] == (nights if status == HealthStatus.DEGRADED else 0)


async def test_retention_keeps_the_images_of_nights_not_made_yet(
    durable_db: Maker, protect: _Protect
) -> None:
    await _setup(durable_db, nights_behind=5)
    async with durable_db() as db:
        needed = await RetentionCoreService(db).days_still_needed()
    # Five nights behind: the oldest day to make is five days before today.
    assert TODAY - timedelta(days=needed) < _day(5)


async def test_a_job_row_is_kept_for_each_night(
    durable_db: Maker, protect: _Protect, made: list[tuple[str, str]]
) -> None:
    await _setup(durable_db, nights_behind=2, captured=(2, 1))
    service = NightlyTimelapseService()
    while await _tick(service):
        pass
    async with durable_db() as db:
        days = list(await db.scalars(select(Job.target_date).order_by(Job.target_date)))
        settings = await scheduler_settings_crud.get_settings(db)
    assert days == [_day(2), _day(1)]
    assert settings.last_run_at is not None


async def test_a_night_whose_job_could_not_be_created_is_still_due(
    durable_db: Maker,
    protect: _Protect,
    made: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(durable_db, nights_behind=1, captured=(1,))
    service = NightlyTimelapseService()
    with monkeypatch.context() as broken:

        async def refuse(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("the job could not be created")

        broken.setattr(job_crud, "create_job", refuse)
        assert not await _tick(service)

    service._retry_at = None
    assert await _tick(service)
    assert made == [(str(_day(1)), "cam_a")]
