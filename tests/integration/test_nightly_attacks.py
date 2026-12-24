"""What must hold for the nightly run when things go wrong around it, each with its control."""

import asyncio
import types
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.services.core.capture_cleanup_core_service as cleanup_mod
import app.workers.nightly_timelapse_service as worker
from app.clients.camera_manager import CameraManager, CameraManagerSettings
from app.core import config
from app.crud import job_crud, scheduler_settings_crud
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.models import Activity, Camera, Capture, Job, Timelapse
from app.models.enum_model import (
    ActivityType,
    CaptureStatus,
    ScheduleSource,
)
from app.services.core.health_core_service import HealthCoreService
from app.services.core.historical_fetch_core_service import HistoricalFetchCoreService
from app.services.core.job_core_service import JobProcessor
from app.services.core.settings_core_service import SettingsCoreService
from app.utils import ffmpeg
from app.utils.timezones import display_zone, to_display
from app.workers.nightly_timelapse_service import NightlyTimelapseService
from app.workers.supervisor import ServiceSupervisor
from app.workers.timelapse_service import TimelapseService

Maker = async_sessionmaker[AsyncSession]
FRAMES = 6


class _Protect:
    """What Protect answers when it is asked for its cameras."""

    def __init__(self) -> None:
        self.names = ["cam_a"]
        self.down = False

    def manager(self, _settings: CameraManagerSettings) -> object:
        console = self

        class _Manager:
            async def __aenter__(self) -> _Manager:
                return self

            async def __aexit__(self, *_exc: object) -> None:
                return None

            async def get_cameras(self) -> list[object]:
                if console.down:
                    raise ConnectionError("no route to the console")
                return [
                    types.SimpleNamespace(id=f"id-{name}", safe_name=name)
                    for name in console.names
                ]

        return _Manager()


@pytest.fixture
def protect(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Protect:
    """Protect, a display zone where it is now about noon, and empty output folders."""
    console = _Protect()
    behind = datetime.now(UTC).hour - 12
    monkeypatch.setattr(worker, "CameraManager", console.manager)
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", f"Etc/GMT{behind:+d}")
    monkeypatch.setattr(config, "UNIFI_PROTECT_BASE_URL", "")
    monkeypatch.setattr(config, "UNIFI_PROTECT_API_KEY", "")
    monkeypatch.setattr(config, "IMAGE_OUTPUT_PATH", tmp_path / "images")
    monkeypatch.setattr(config, "VIDEO_OUTPUT_PATH", tmp_path / "videos")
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
        worker, "get_job_processor", lambda: types.SimpleNamespace(_process_job=process)
    )
    return calls


class _Encoder:
    """The real job processor with ffmpeg replaced: a video is the number of its frames."""

    def __init__(self) -> None:
        self.hang_in_encode = False
        self.hang_in_check = False
        self.fails = False
        self.waiting = asyncio.Event()

    async def _hang(self) -> None:
        self.waiting.set()
        await asyncio.Event().wait()

    async def create_video(
        self, images: Path, output: Path, camera: str, *_a: object, **_k: object
    ) -> bool:
        if self.fails:
            return False
        if self.hang_in_encode:
            await asyncio.to_thread(output.write_text, "truncated")
            await self._hang()
        await asyncio.to_thread(
            lambda: output.write_text(
                f"{len(list(images.glob(f'{camera}_*.jpg')))} frames"
            )
        )
        return True

    async def decodes(self, output: Path, _timeout: int) -> bool:
        if self.hang_in_check:
            await self._hang()
        return await asyncio.to_thread(output.read_text) != "truncated"


@pytest.fixture
def encoder(monkeypatch: pytest.MonkeyPatch) -> _Encoder:
    fake = _Encoder()
    processor = JobProcessor()

    async def create(_self: object, *a: Path, **k: object) -> bool:
        return await fake.create_video(a[0], a[1], str(a[2]), **k)

    async def decodes(_self: object, output: Path, timeout: int) -> bool:
        return await fake.decodes(output, timeout)

    async def probe(*_a: object) -> tuple[float, str, int]:
        return 1.0, "1x1", 1

    async def thumbnail(*_a: object) -> None:
        return None

    monkeypatch.setattr(TimelapseService, "_create_video", create)
    monkeypatch.setattr(JobProcessor, "_validate_decodable", decodes)
    monkeypatch.setattr(ffmpeg, "probe_video_metadata", probe)
    monkeypatch.setattr(ffmpeg, "generate_thumbnail", thumbnail)
    monkeypatch.setattr(worker, "get_job_processor", lambda: processor)
    return fake


def _day(ago: int) -> date:
    return to_display(datetime.now(UTC)).date() - timedelta(days=ago)


async def _setup(
    maker: Maker,
    *,
    nights_behind: int = 1,
    captured: tuple[int, ...] = (),
    **scheduler: object,
) -> datetime:
    """A nightly run due an hour ago, `nights_behind` nights not settled. Returns when it was due."""
    due = (datetime.now(UTC) - timedelta(hours=1)).replace(second=0, microsecond=0)
    async with maker() as db:
        await scheduler_settings_crud.seed_default(db)
        await fetch_settings_crud.seed_default(db)
        await fetch_settings_crud.update_settings(
            db,
            obj_in={
                "base_url": "https://protect.invalid",
                "api_key": "k",
                "intervals": [60],
            },
        )
        local = to_display(due)
        await scheduler_settings_crud.update_settings(
            db,
            obj_in={
                "enabled": True,
                "days_ago": 1,
                "run_time": time(local.hour, local.minute),
                "settled_until": due - timedelta(days=nights_behind, minutes=-1)
                if nights_behind
                else due,
            }
            | scheduler,
        )
        db.add(
            Camera(
                camera_id="id-cam_a",
                name="cam a",
                safe_name="cam_a",
                video_mode="default",
                supports_full_hd_snapshot=False,
                state="CONNECTED",
            )
        )
        for ago in captured:
            day = _day(ago)
            folder = config.IMAGE_OUTPUT_PATH / "cam_a" / "60s" / f"{day:%Y/%m/%d}"
            folder.mkdir(parents=True)
            noon = datetime.combine(day, time(12), tzinfo=display_zone())
            for number in range(FRAMES):
                at = noon + timedelta(minutes=number)
                stamp = int(at.timestamp())
                path = folder / f"cam_a_{stamp}.jpg"
                path.write_bytes(b"x")
                db.add(
                    Capture(
                        camera_id="id-cam_a",
                        camera_safe_name="cam_a",
                        timestamp=stamp,
                        capture_datetime=at,
                        capture_date=day,
                        interval=60,
                        status=CaptureStatus.SUCCESS,
                        file_path=str(path),
                        file_name=path.name,
                        file_size=1,
                    )
                )
        await db.commit()
    return due


async def _tick(service: NightlyTimelapseService) -> bool:
    settings = await service._read_schedule(start=False)
    assert settings is not None
    return await service._run_next_due(settings)


async def _all_ticks(service: NightlyTimelapseService) -> None:
    while await _tick(service):
        pass


async def _cut_off(waiting: asyncio.Event) -> None:
    """Start the run, and stop the app once it has reached `waiting`."""
    run = asyncio.create_task(_tick(NightlyTimelapseService()))
    await asyncio.wait_for(waiting.wait(), 10)
    await asyncio.sleep(0.3)  # the image files are deleted by a task of their own
    run.cancel()
    await asyncio.gather(run, return_exceptions=True)


async def _start_again() -> NightlyTimelapseService:
    service = NightlyTimelapseService()
    assert await service._read_schedule(start=True)
    return service


async def _videos(maker: Maker) -> list[tuple[date, str]]:
    """Each video the browser lists: its day and what is in its file."""
    async with maker() as db:
        rows = list(await db.scalars(select(Timelapse).order_by(Timelapse.id)))
    return [
        (r.timelapse_date, await asyncio.to_thread(Path(r.file_path or "").read_text))
        for r in rows
    ]


async def _errors(maker: Maker) -> list[str]:
    async with maker() as db:
        return list(
            await db.scalars(
                select(Activity.message).where(
                    Activity.activity_type == ActivityType.ERROR
                )
            )
        )


async def _settled(maker: Maker) -> datetime:
    async with maker() as db:
        settled = (await scheduler_settings_crud.get_settings(db)).settled_until
    assert settled is not None
    return settled


# --- a restart in the middle of a run -------------------------------------------------------


@pytest.mark.parametrize("keep_images", [True, False], ids=["control", "delete"])
async def test_a_restart_while_a_finished_video_is_checked_does_not_lose_it(
    durable_db: Maker, protect: _Protect, encoder: _Encoder, keep_images: bool
) -> None:
    await _setup(durable_db, captured=(1,), keep_images=keep_images)
    encoder.hang_in_check = True
    await _cut_off(encoder.waiting)

    encoder.hang_in_check = False
    await _all_ticks(await _start_again())
    assert await _videos(durable_db) == [(_day(1), f"{FRAMES} frames")]


@pytest.mark.parametrize("keep_images", [True, False], ids=["control", "delete"])
async def test_a_restart_while_images_are_deleted_does_not_replace_the_video(
    durable_db: Maker,
    protect: _Protect,
    encoder: _Encoder,
    monkeypatch: pytest.MonkeyPatch,
    keep_images: bool,
) -> None:
    # The restart comes within ten minutes of the run time, and halfway through the deletion.
    monkeypatch.setattr(worker, "MISSED_AFTER", timedelta(days=1))
    await _setup(durable_db, captured=(1,), keep_images=keep_images)
    delete = cleanup_mod.delete_capture_files
    monkeypatch.setattr(
        cleanup_mod,
        "delete_capture_files",
        lambda files: delete(files[: len(files) // 2]),
    )
    encoder.hang_in_check = True
    await _cut_off(encoder.waiting)
    (video,) = config.VIDEO_OUTPUT_PATH.rglob("*.mp4")
    assert video.read_text() == f"{FRAMES} frames"

    encoder.hang_in_check = False
    await _all_ticks(await _start_again())
    assert video.read_text() == f"{FRAMES} frames"


@pytest.mark.parametrize("recreate", [True, False], ids=["control", "no-recreate"])
async def test_a_restart_during_an_encode_makes_the_night_again(
    durable_db: Maker, protect: _Protect, encoder: _Encoder, recreate: bool
) -> None:
    await _setup(durable_db, captured=(1,), recreate_existing=recreate)
    encoder.hang_in_encode = True
    await _cut_off(encoder.waiting)

    encoder.hang_in_encode = False
    await _all_ticks(await _start_again())
    assert await _videos(durable_db) == [(_day(1), f"{FRAMES} frames")]


async def test_a_miss_is_written_once_across_restarts(
    durable_db: Maker, protect: _Protect, made: list[tuple[str, str]]
) -> None:
    protect.down = True
    await _setup(durable_db, source=ScheduleSource.HISTORICAL)
    service = NightlyTimelapseService()
    await _tick(service)
    service._retry_at = None
    await _tick(service)
    assert len(await _errors(durable_db)) == 1, "control: once without a restart"

    await _tick(await _start_again())
    assert len(await _errors(durable_db)) == 1


# --- a run that did not make the night -------------------------------------------------------


@pytest.mark.parametrize("fails", ["camera-list", "recordings"])
async def test_a_night_is_still_due_when_protect_goes_away(
    durable_db: Maker,
    protect: _Protect,
    encoder: _Encoder,
    monkeypatch: pytest.MonkeyPatch,
    fails: str,
) -> None:
    """Protect is away already for the camera list, or goes away after it."""
    due = await _setup(durable_db, source=ScheduleSource.HISTORICAL)
    protect.down = fails == "camera-list"

    async def unreachable(*_a: object, **_k: object) -> None:
        raise ConnectionError("no route to the console")

    monkeypatch.setattr(HistoricalFetchCoreService, "run_historical_job", unreachable)
    await _tick(NightlyTimelapseService())

    assert await _videos(durable_db) == []
    async with durable_db() as db:
        check = await HealthCoreService().check_nightly_timelapse(db)
        await db.rollback()
    assert await _settled(durable_db) < due, f"given up; /health: {check['message']}"


async def test_a_night_is_still_due_when_its_encode_failed(
    durable_db: Maker, protect: _Protect, encoder: _Encoder
) -> None:
    due = await _setup(durable_db, captured=(1,))
    encoder.fails = True
    await _tick(NightlyTimelapseService())
    assert await _settled(durable_db) < due


@pytest.mark.parametrize("case", ["control", "no-api-key", "empty-list"])
async def test_a_recordings_night_without_a_camera_list_is_not_given_up(
    durable_db: Maker, protect: _Protect, made: list[tuple[str, str]], case: str
) -> None:
    due = await _setup(durable_db, source=ScheduleSource.HISTORICAL)
    if case == "no-api-key":
        async with durable_db() as db:
            await fetch_settings_crud.update_settings(db, obj_in={"api_key": None})
            await db.commit()
    if case == "empty-list":
        protect.names = []
    await _tick(NightlyTimelapseService())
    assert made or await _settled(durable_db) < due


@pytest.mark.parametrize("missed", [True, False], ids=["control", "on-time"])
async def test_a_camera_protect_no_longer_lists_still_gets_its_last_day(
    durable_db: Maker,
    protect: _Protect,
    made: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    missed: bool,
) -> None:
    if not missed:
        monkeypatch.setattr(worker, "MISSED_AFTER", timedelta(days=1))
    await _setup(durable_db, captured=(1,))
    protect.names = ["cam_a_renamed"]
    await _all_ticks(NightlyTimelapseService())
    assert (str(_day(1)), "cam_a") in made


# --- jobs a person started -------------------------------------------------------------------


@pytest.mark.parametrize(
    "case", ["control", "historical_combined", "historical-two-hours"]
)
async def test_another_kind_of_video_does_not_stand_for_the_nights(
    durable_db: Maker, protect: _Protect, made: list[tuple[str, str]], case: str
) -> None:
    await _setup(durable_db, captured=(1,))
    if case != "control":
        start = datetime.combine(_day(1), time(8), tzinfo=display_zone())
        combined = case == "historical_combined"
        async with durable_db() as db:
            job = await job_crud.create_job(
                db,
                title="by hand",
                camera_safe_name="cam_a",
                target_date=_day(1),
                interval=60,
                job_type="historical_combined" if combined else "historical",
                start_at=start,
                end_at=start + timedelta(hours=26 if combined else 2),
            )
            await job_crud.complete_job(db, job.job_id)
            await db.commit()
    await _all_ticks(NightlyTimelapseService())
    assert made == [(str(_day(1)), "cam_a")]


@pytest.mark.parametrize("by_hand", [False, True], ids=["control", "manual-job"])
async def test_a_manual_job_that_is_cancelled_does_not_cost_the_night(
    durable_db: Maker, protect: _Protect, made: list[tuple[str, str]], by_hand: bool
) -> None:
    await _setup(durable_db, captured=(1,))
    service = NightlyTimelapseService()
    if by_hand:
        async with durable_db() as db:
            job = await job_crud.create_job(
                db,
                title="by hand",
                camera_safe_name="cam_a",
                target_date=_day(1),
                interval=60,
            )
            await db.commit()
        await _all_ticks(service)
        async with durable_db() as db:
            assert await job_crud.cancel_job(db, job.job_id)
            await db.commit()
    service._retry_at = None
    await _all_ticks(service)
    assert made == [(str(_day(1)), "cam_a")]


# --- the operator edits the schedule ---------------------------------------------------------


@pytest.mark.parametrize("minutes", [0, 30], ids=["control", "half-an-hour-later"])
async def test_a_new_run_time_already_past_does_not_make_the_night_again(
    durable_db: Maker, protect: _Protect, made: list[tuple[str, str]], minutes: int
) -> None:
    """The night was made an hour ago; the run time is moved to half an hour ago."""
    due = await _setup(durable_db, nights_behind=0, captured=(1,))
    async with durable_db() as db:
        job = await job_crud.create_job(
            db,
            title="t",
            camera_safe_name="cam_a",
            target_date=_day(1),
            interval=60,
        )
        await job_crud.complete_job(db, job.job_id)
        job.completed_at = due + timedelta(minutes=5)
        local = to_display(due + timedelta(minutes=minutes))
        await SettingsCoreService(db).update_scheduler_settings(
            {"enabled": True, "run_time": time(local.hour, local.minute)}
        )
        await db.commit()
    await _all_ticks(NightlyTimelapseService())
    assert (made, await _errors(durable_db)) == ([], [])


@pytest.mark.parametrize("toggled", [False, True], ids=["control", "off-and-on"])
async def test_turning_the_scheduler_off_and_on_keeps_nights_missed_while_on(
    durable_db: Maker, protect: _Protect, made: list[tuple[str, str]], toggled: bool
) -> None:
    await _setup(durable_db, nights_behind=2, captured=(2, 1))
    for enabled in (False, True) if toggled else (True,):
        async with durable_db() as db:
            await SettingsCoreService(db).update_scheduler_settings(
                {"enabled": enabled}
            )
            await db.commit()
    await _all_ticks(NightlyTimelapseService())
    assert [day for day, _ in made] == [str(_day(2)), str(_day(1))]


# --- what reaches the activity log, the write lock, and shutdown -------------------------------


@pytest.mark.parametrize("status", [None, 401], ids=["control", "refused"])
async def test_the_activity_log_does_not_show_the_protect_url(
    durable_db: Maker,
    protect: _Protect,
    monkeypatch: pytest.MonkeyPatch,
    status: int | None,
) -> None:
    """Every signed-in user reads the log; only an admin sees the Protect address."""

    class _Real(CameraManager):
        async def __aenter__(self) -> CameraManager:
            manager = await super().__aenter__()
            await manager.client.aclose()
            manager.client = httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda _request: httpx.Response(status or 200, json=[])
                )
            )
            return manager

    monkeypatch.setattr(worker, "CameraManager", _Real)
    await _setup(durable_db, source=ScheduleSource.HISTORICAL)
    async with durable_db() as db:
        await fetch_settings_crud.update_settings(
            db, obj_in={"base_url": "https://admin:sekret@protect.invalid/v1"}
        )
        await db.commit()
    service = NightlyTimelapseService()
    await _tick(service)
    service._retry_at = None
    async with durable_db() as db:
        await scheduler_settings_crud.update_settings(
            db, obj_in={"reported_until": None}
        )
        await db.commit()
    await _tick(service)
    written = " ".join(await _errors(durable_db))
    assert ("sekret" in written, "protect.invalid" in written) == (False, False)


async def test_the_write_lock_is_free_while_protect_is_asked(
    durable_db: Maker,
    protect: _Protect,
    made: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    write_lock_free: Callable[[], Awaitable[bool]],
) -> None:
    free: list[bool] = []
    listed = NightlyTimelapseService._list_cameras

    async def slow(self: NightlyTimelapseService) -> object:
        free.append(await write_lock_free())
        return await listed(self)

    monkeypatch.setattr(NightlyTimelapseService, "_list_cameras", slow)
    await _setup(durable_db, source=ScheduleSource.HISTORICAL)
    assert await _tick(NightlyTimelapseService())
    assert free == [True]


async def test_shutdown_in_the_middle_of_a_run_ends_at_once(
    durable_db: Maker, protect: _Protect, encoder: _Encoder
) -> None:
    due = await _setup(durable_db, captured=(1,))
    encoder.hang_in_encode = True
    services = ServiceSupervisor()
    services.start("timelapse", NightlyTimelapseService())
    await asyncio.wait_for(encoder.waiting.wait(), 10)
    await asyncio.wait_for(services.stop(), 5)
    assert all(task.done() for task in services._tasks)
    assert await _settled(durable_db) < due


async def test_a_video_that_keeps_failing_is_given_up_and_said_so(
    durable_db: Maker, protect: _Protect, encoder: _Encoder
) -> None:
    due = await _setup(durable_db, captured=(1,))
    encoder.fails = True
    service = NightlyTimelapseService()
    for attempt in range(1, worker.MAX_TRIES + 1):
        service._retry_at = None
        settled = await _tick(service)
        assert settled == (attempt == worker.MAX_TRIES)
    assert await _settled(durable_db) == due
    assert "given up for cam_a" in (await _errors(durable_db))[-1]


async def test_a_camera_without_images_is_tried_once(
    durable_db: Maker,
    protect: _Protect,
    encoder: _Encoder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker, "MISSED_AFTER", timedelta(days=1))
    protect.names = ["cam_a", "cam_down"]
    await _setup(durable_db, captured=(1,))
    assert await _tick(NightlyTimelapseService())
    assert await _videos(durable_db) == [(_day(1), f"{FRAMES} frames")]
    assert await _errors(durable_db) == []


async def test_a_failed_remake_keeps_the_video_there_was(
    durable_db: Maker, protect: _Protect, encoder: _Encoder
) -> None:
    due = await _setup(durable_db, captured=(1,))
    assert await _tick(NightlyTimelapseService())
    # The next run finds the same day again, and its encode fails.
    async with durable_db() as db:
        await scheduler_settings_crud.update_settings(
            db, obj_in={"settled_until": due - timedelta(minutes=1)}
        )
        for job in await db.scalars(select(Job)):
            job.completed_at = due - timedelta(minutes=1)
        await db.commit()
    encoder.fails = True
    assert not await _tick(NightlyTimelapseService())
    assert await _videos(durable_db) == [(_day(1), f"{FRAMES} frames")]


async def test_a_run_time_moved_earlier_makes_the_day_it_would_skip(
    durable_db: Maker, protect: _Protect, made: list[tuple[str, str]]
) -> None:
    """The run was to come later today; now it is due already, and nothing went wrong."""
    now = datetime.now(UTC)
    later, earlier = (to_display(now + timedelta(hours=h)) for h in (2, -1))
    await _setup(
        durable_db,
        captured=(1,),
        run_time=time(later.hour, later.minute),
        settled_until=now - timedelta(hours=20),
    )
    async with durable_db() as db:
        await SettingsCoreService(db).update_scheduler_settings(
            {"enabled": True, "run_time": time(earlier.hour, earlier.minute)}
        )
        await db.commit()
    await _all_ticks(NightlyTimelapseService())
    assert (made, await _errors(durable_db)) == ([(str(_day(1)), "cam_a")], [])


async def test_nights_the_scheduler_was_off_are_not_made(
    durable_db: Maker, protect: _Protect, made: list[tuple[str, str]]
) -> None:
    await _setup(durable_db, nights_behind=3, captured=(3, 2, 1), enabled=False)
    async with durable_db() as db:
        await scheduler_settings_crud.update_settings(
            db, obj_in={"turned_off_at": datetime.now(UTC) - timedelta(days=2)}
        )
        await SettingsCoreService(db).update_scheduler_settings({"enabled": True})
        await db.commit()
    await _all_ticks(NightlyTimelapseService())
    assert made == []
