"""What must hold for the nightly run around Protect outages, cancelled jobs and schedule edits."""

import asyncio
import subprocess
import types
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.services.core.historical_fetch_core_service as hist
import app.workers.nightly_timelapse_service as worker
from app.clients.camera_manager import CameraManagerSettings
from app.clients.protect_client import ProtectAuthError, ProtectRequestError
from app.core import config
from app.crud import job_crud, scheduler_settings_crud
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.models import Activity, Camera, Capture, Job, Timelapse
from app.models.enum_model import (
    ActivityType,
    CaptureStatus,
    JobStatus,
    ScheduleSource,
)
from app.services.core.job_core_service import JobCoreService, JobProcessor
from app.services.core.settings_core_service import SettingsCoreService
from app.utils import ffmpeg
from app.utils.timezones import display_zone, to_display
from app.workers.nightly_timelapse_service import NightlyTimelapseService
from app.workers.timelapse_service import TimelapseService

Maker = async_sessionmaker[AsyncSession]
FRAMES = 6


class _Protect:
    """Protect: its camera list, and its recordings (24 frames a day at 3600s)."""

    def __init__(self) -> None:
        self.names = ["cam_a"]
        self.down = False
        self.recordings_down = False
        self.wrong_password = False
        self.no_recordings: set[str] = set()
        self.goes_away_after: int | None = None
        self.asked = 0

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

    def client(self, **_kwargs: object) -> object:
        console = self

        class _Client:
            async def __aenter__(self) -> _Client:
                return self

            async def __aexit__(self, *_exc: object) -> None:
                return None

            async def historical_snapshot(self, camera_id: str, _ts: datetime) -> bytes:
                console.asked += 1
                if console.wrong_password:
                    raise ProtectAuthError("login failed: HTTP 401", 401)
                if console.down or console.recordings_down:
                    raise ConnectionError("no route to the console")
                if (
                    console.goes_away_after is not None
                    and console.asked > console.goes_away_after
                ):
                    raise ConnectionError("no route to the console")
                if camera_id in console.no_recordings:
                    raise ProtectRequestError(
                        "recording-snapshot failed: HTTP 404 - Recording not found"
                    )
                return b"\xff\xd8\xff"

        return _Client()


@pytest.fixture
def protect(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Protect:
    console = _Protect()
    behind = datetime.now(UTC).hour - 12
    monkeypatch.setattr(worker, "CameraManager", console.manager)
    monkeypatch.setattr(hist, "ProtectClient", console.client)
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", f"Etc/GMT{behind:+d}")
    for name in ("BASE_URL", "API_KEY", "USERNAME", "PASSWORD"):
        monkeypatch.setattr(config, f"UNIFI_PROTECT_{name}", "")
    monkeypatch.setattr(config, "IMAGE_OUTPUT_PATH", tmp_path / "images")
    monkeypatch.setattr(config, "VIDEO_OUTPUT_PATH", tmp_path / "videos")
    return console


@pytest.fixture
def made(monkeypatch: pytest.MonkeyPatch, durable_db: Maker) -> list[tuple[str, str]]:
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
        self.hold: asyncio.Event | None = None
        self.waiting = asyncio.Event()
        self.corrupt = False

    async def create_video(self, images: Path, output: Path, camera: str) -> bool:
        if self.hold:
            self.waiting.set()
            await self.hold.wait()
        await asyncio.to_thread(
            lambda: output.write_text(
                f"{len(list(images.glob(f'{camera}_*.jpg')))} frames"
            )
        )
        return True


@pytest.fixture
def encoder(monkeypatch: pytest.MonkeyPatch) -> _Encoder:
    fake = _Encoder()
    processor = JobProcessor()

    async def create(_self: object, *a: Path, **_k: object) -> bool:
        return await fake.create_video(a[0], a[1], str(a[2]))

    async def decodes(*_a: object) -> bool:
        return not fake.corrupt

    async def probe(*_a: object) -> tuple[float, str, int]:
        return 1.0, "1x1", 1

    async def thumbnail(*_a: object) -> bool:
        return False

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
    cameras: tuple[str, ...] = ("cam_a",),
    interval: int = 60,
    frame: bytes = b"\xff\xd8\xff",
    frames: int = FRAMES,
    **scheduler: object,
) -> datetime:
    due = (datetime.now(UTC) - timedelta(hours=1)).replace(second=0, microsecond=0)
    async with maker() as db:
        await scheduler_settings_crud.seed_default(db)
        await fetch_settings_crud.seed_default(db)
        await fetch_settings_crud.update_settings(
            db,
            obj_in={
                "base_url": "https://protect.invalid",
                "api_key": "k",
                "username": "u",
                "password": "p",
                "intervals": [interval],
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
        for name in cameras:
            db.add(
                Camera(
                    camera_id=f"id-{name}",
                    name=name,
                    safe_name=name,
                    video_mode="default",
                    supports_full_hd_snapshot=False,
                    state="CONNECTED",
                )
            )
            for ago in captured:
                day = _day(ago)
                folder = (
                    config.IMAGE_OUTPUT_PATH / name / f"{interval}s" / f"{day:%Y/%m/%d}"
                )
                folder.mkdir(parents=True)
                noon = datetime.combine(day, time(12), tzinfo=display_zone())
                for number in range(frames):
                    at = noon + timedelta(minutes=number)
                    path = folder / f"{name}_{int(at.timestamp())}.jpg"
                    path.write_bytes(frame)
                    db.add(
                        Capture(
                            camera_id=f"id-{name}",
                            camera_safe_name=name,
                            timestamp=int(at.timestamp()),
                            capture_datetime=at,
                            capture_date=day,
                            interval=interval,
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


async def _ticks(service: NightlyTimelapseService, tries: int) -> None:
    """The loop over `tries` quarters of an hour."""
    for _ in range(tries):
        service._retry_at = None
        while await _tick(service):
            pass


async def _jobs(maker: Maker) -> list[tuple[str, str]]:
    async with maker() as db:
        rows = list(await db.scalars(select(Job).order_by(Job.id)))
    return [(r.camera_safe_name, str(JobStatus(r.status).value)) for r in rows]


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


async def _active_job(maker: Maker, camera: str) -> str:
    async with maker() as db:
        job = await db.scalar(
            select(Job).where(Job.camera_safe_name == camera).order_by(Job.id.desc())
        )
    assert job is not None
    return job.job_id


async def _cancel(maker: Maker, job_id: str) -> None:
    async with maker() as db:
        assert await JobCoreService(db).cancel_job(job_id)
        await db.commit()


# --- 1. a person cancels the night's job ----------------------------------------------------


@pytest.mark.parametrize("cancel", [False, True], ids=["control", "cancel"])
async def test_cancelling_a_running_encode_is_final(
    durable_db: Maker, protect: _Protect, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    """Real ffmpeg: cancel kills it, as the Cancel button does."""
    processor = JobProcessor()
    monkeypatch.setattr(worker, "get_job_processor", lambda: processor)
    jpeg = (
        await asyncio.to_thread(
            subprocess.run,
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=s=1280x720",
                "-frames:v",
                "1",
                "-f",
                "mjpeg",
                "-",
            ],
            capture_output=True,
            check=True,
        )
    ).stdout
    due = await _setup(
        durable_db,
        captured=(1,),
        frame=jpeg,
        frames=300 if cancel else 10,
        preset="veryslow" if cancel else "ultrafast",
    )
    service = NightlyTimelapseService()
    run = asyncio.create_task(_tick(service))
    if cancel:
        for _ in range(400):
            await asyncio.sleep(0.05)
            async with durable_db() as db:
                pid = await db.scalar(select(Job.pid))
            if pid:
                break
        assert pid, "ffmpeg never started"
        await _cancel(durable_db, await _active_job(durable_db, "cam_a"))
    await run
    left = [p.name for p in config.VIDEO_OUTPUT_PATH.rglob("*.mp4")]
    if not cancel:
        assert left == [f"cam_a_{_day(1):%Y%m%d}_60s.mp4"]
        assert await _jobs(durable_db) == [("cam_a", "completed")]
        return
    assert left == []
    async with durable_db() as db:
        await scheduler_settings_crud.update_settings(
            db, obj_in={"preset": "ultrafast"}
        )
        await db.commit()
    await _ticks(service, 1)
    assert [p.name for p in config.VIDEO_OUTPUT_PATH.rglob("*.mp4")] == [], (
        "the cancelled video was made all the same"
    )
    assert (await _jobs(durable_db), await _settled(durable_db) == due) == (
        [("cam_a", "cancelled")],
        True,
    )


@pytest.mark.parametrize("cancel", [False, True], ids=["control", "cancel"])
async def test_cancelling_a_waiting_job_of_the_night_is_final(
    durable_db: Maker, protect: _Protect, encoder: _Encoder, cancel: bool
) -> None:
    protect.names = ["cam_a", "cam_b"]
    await _setup(
        durable_db, captured=(1,), cameras=("cam_a", "cam_b"), concurrent_jobs=1
    )
    encoder.hold = asyncio.Event()
    run = asyncio.create_task(_tick(NightlyTimelapseService()))
    await asyncio.wait_for(encoder.waiting.wait(), 10)
    if cancel:
        async with durable_db() as db:
            waiting = await db.scalar(
                select(Job).where(Job.status == JobStatus.PENDING)
            )
        assert waiting is not None
        await _cancel(durable_db, waiting.job_id)
    encoder.hold.set()
    await run
    states = sorted(state for _, state in await _jobs(durable_db))
    assert states == (["cancelled", "completed"] if cancel else ["completed"] * 2)


@pytest.mark.parametrize("delete", [False, True], ids=["control", "cancel-and-delete"])
async def test_a_job_cancelled_and_deleted_does_not_come_back(
    durable_db: Maker, protect: _Protect, monkeypatch: pytest.MonkeyPatch, delete: bool
) -> None:
    """Two clicks on the same button of the Jobs tab, while the job runs."""
    started: list[str] = []

    async def process(job_id: str, *_a: object) -> None:
        started.append(job_id)
        await _cancel(durable_db, job_id)
        if delete:
            async with durable_db() as db:
                assert await JobCoreService(db).delete_job(job_id)
                await db.commit()

    monkeypatch.setattr(
        worker, "get_job_processor", lambda: types.SimpleNamespace(_process_job=process)
    )
    await _setup(durable_db, captured=(1,))
    await _ticks(NightlyTimelapseService(), 6)
    assert len(started) == 1


# --- 2. Protect's recordings ----------------------------------------------------------------


@pytest.mark.parametrize("case", ["control", "no-api-key", "wrong-password", "stream"])
async def test_an_hour_without_protect_does_not_give_up_a_recordings_night(
    durable_db: Maker, protect: _Protect, encoder: _Encoder, case: str
) -> None:
    due = await _setup(
        durable_db,
        interval=3600,
        enabled_intervals=[3600],
        source=ScheduleSource.HISTORICAL,
    )
    if case == "no-api-key":
        async with durable_db() as db:
            await fetch_settings_crud.update_settings(db, obj_in={"api_key": None})
            await db.commit()
    protect.down = case in ("control", "no-api-key")
    protect.recordings_down = case == "stream"
    protect.wrong_password = case == "wrong-password"
    service = NightlyTimelapseService()
    await _ticks(service, 5)
    assert await _settled(durable_db) < due, (await _errors(durable_db))[-1]

    protect.down = protect.recordings_down = protect.wrong_password = False
    await _ticks(service, 1)
    assert (await _jobs(durable_db))[-1] == ("cam_a", "completed")


@pytest.mark.parametrize("offline", [False, True], ids=["control", "offline"])
async def test_a_camera_without_recordings_is_tried_once(
    durable_db: Maker,
    protect: _Protect,
    encoder: _Encoder,
    monkeypatch: pytest.MonkeyPatch,
    offline: bool,
) -> None:
    """One unplugged camera, a normal night: Protect answers 404 for all of its frames."""
    monkeypatch.setattr(worker, "MISSED_AFTER", timedelta(days=1))
    protect.names = ["cam_a", "cam_off"]
    due = await _setup(
        durable_db,
        cameras=("cam_a", "cam_off"),
        interval=3600,
        enabled_intervals=[3600],
        source=ScheduleSource.HISTORICAL,
    )
    if offline:
        protect.no_recordings = {"id-cam_off"}
    service = NightlyTimelapseService()
    await _tick(service)
    first = await _settled(durable_db) == due
    await _ticks(service, 5)
    jobs = [j for j in await _jobs(durable_db) if j[0] == "cam_off"]
    assert (first, len(jobs), await _errors(durable_db)) == (True, 1, [])


@pytest.mark.parametrize("after", [None, 4], ids=["control", "after-4-frames"])
async def test_protect_going_away_halfway_does_not_settle_the_night(
    durable_db: Maker, protect: _Protect, encoder: _Encoder, after: int | None
) -> None:
    await _setup(
        durable_db,
        interval=3600,
        enabled_intervals=[3600],
        source=ScheduleSource.HISTORICAL,
    )
    protect.goes_away_after = after
    service = NightlyTimelapseService()
    await _tick(service)
    protect.goes_away_after = None
    await _ticks(service, 1)
    (video,) = config.VIDEO_OUTPUT_PATH.rglob("*.mp4")
    assert video.read_text() == "24 frames"


@pytest.mark.parametrize("outage", [False, True], ids=["control", "outage"])
async def test_an_outage_after_one_camera_is_made_does_not_cost_the_other_its_night(
    durable_db: Maker, protect: _Protect, encoder: _Encoder, outage: bool
) -> None:
    """Two nights wait. The first camera's video is made, and then Protect gives nothing."""
    protect.names = ["cam_a", "cam_b"]
    await _setup(
        durable_db,
        nights_behind=2,
        cameras=("cam_a", "cam_b"),
        interval=3600,
        enabled_intervals=[3600],
        source=ScheduleSource.HISTORICAL,
        concurrent_jobs=1,
    )
    protect.goes_away_after = 24 if outage else None
    service = NightlyTimelapseService()
    await _ticks(service, 5)
    protect.goes_away_after = None
    await _ticks(service, 2)
    first = f"{_day(2):%Y%m%d}"
    made = sorted(p.name for p in config.VIDEO_OUTPUT_PATH.rglob(f"*{first}*.mp4"))
    assert made == [f"cam_{n}_{first}_3600s.mp4" for n in "ab"]
    assert not [text for text in await _errors(durable_db) if "given up" in text]


# --- 3. the operator edits the schedule while a night waits ---------------------------------


@pytest.mark.parametrize("minutes", [0, 30], ids=["control", "half-an-hour-later"])
async def test_a_later_run_time_while_a_night_waits_does_not_make_the_one_before_again(
    durable_db: Maker, protect: _Protect, made: list[tuple[str, str]], minutes: int
) -> None:
    """Yesterday's run made day 2. Today's is still waiting when its time is moved."""
    due = await _setup(durable_db, captured=(2, 1))
    async with durable_db() as db:
        job = await job_crud.create_job(
            db,
            title="t",
            camera_safe_name="cam_a",
            target_date=_day(2),
            interval=60,
        )
        await job_crud.complete_job(db, job.job_id)
        job.completed_at = due - timedelta(days=1, minutes=-5)
        await scheduler_settings_crud.update_settings(
            db, obj_in={"settled_until": due - timedelta(days=1)}
        )
        local = to_display(due + timedelta(minutes=minutes))
        await SettingsCoreService(db).update_scheduler_settings(
            {"enabled": True, "run_time": time(local.hour, local.minute)}
        )
        await db.commit()
    await _ticks(NightlyTimelapseService(), 1)
    assert made == [(str(_day(1)), "cam_a")], await _errors(durable_db)


# --- 4. a remake, and a camera replaced by one of the same name -----------------------------


@pytest.mark.parametrize("corrupt", [False, True], ids=["control", "corrupt"])
async def test_a_remake_that_fails_its_check_keeps_the_video_there_was(
    durable_db: Maker, protect: _Protect, encoder: _Encoder, corrupt: bool
) -> None:
    due = await _setup(durable_db, captured=(1,))
    assert await _tick(NightlyTimelapseService())
    async with durable_db() as db:
        await scheduler_settings_crud.update_settings(
            db, obj_in={"settled_until": due - timedelta(minutes=1)}
        )
        for job in await db.scalars(select(Job)):
            job.completed_at = due - timedelta(minutes=1)
        await db.commit()
    encoder.corrupt = corrupt
    await _tick(NightlyTimelapseService())
    async with durable_db() as db:
        rows = await db.scalar(select(func.count()).select_from(Timelapse))
    assert (rows, len(list(config.VIDEO_OUTPUT_PATH.rglob("*.mp4")))) == (1, 1)


@pytest.mark.parametrize("replaced", [False, True], ids=["control", "replaced"])
async def test_a_camera_replaced_under_its_name_still_gets_its_night(
    durable_db: Maker, protect: _Protect, encoder: _Encoder, replaced: bool
) -> None:
    due = await _setup(durable_db, captured=(1,))
    if replaced:
        async with durable_db() as db:
            db.add(
                Camera(
                    camera_id="id-new",
                    name="cam_a",
                    safe_name="cam_a",
                    video_mode="default",
                    supports_full_hd_snapshot=False,
                    state="CONNECTED",
                )
            )
            await db.commit()
    await _tick(NightlyTimelapseService())
    assert (await _jobs(durable_db), await _settled(durable_db) == due) == (
        [("cam_a", "completed")],
        True,
    )


@pytest.mark.parametrize("recreate", [True, False], ids=["control", "no-recreate"])
async def test_a_video_that_exists_is_listed_once(
    durable_db: Maker, protect: _Protect, encoder: _Encoder, recreate: bool
) -> None:
    due = await _setup(durable_db, captured=(1,), recreate_existing=recreate)
    for _ in range(2):
        async with durable_db() as db:
            await scheduler_settings_crud.update_settings(
                db, obj_in={"settled_until": due - timedelta(minutes=1)}
            )
            for job in await db.scalars(select(Job)):
                job.completed_at = due - timedelta(minutes=1)
            await db.commit()
        assert await _tick(NightlyTimelapseService())
    async with durable_db() as db:
        rows = await db.scalar(select(func.count()).select_from(Timelapse))
    assert rows == 1


# --- 5. jobs that end badly -----------------------------------------------------------------


@pytest.mark.parametrize("unwritable", [False, True], ids=["control", "disk-full"])
async def test_a_job_whose_failure_could_not_be_written_does_not_stop_the_nights(
    durable_db: Maker,
    protect: _Protect,
    encoder: _Encoder,
    monkeypatch: pytest.MonkeyPatch,
    unwritable: bool,
) -> None:
    """The disk is full while night 2 is made, then has room again."""
    due = await _setup(durable_db, nights_behind=2, captured=(2, 1))
    service = NightlyTimelapseService()

    async def refused(*_a: object, **_k: object) -> None:
        raise OperationalError("UPDATE jobs", {}, Exception("disk is full"))

    with monkeypatch.context() as full:
        full.setattr(JobProcessor, "_finalize_successful_job", refused)
        if unwritable:
            full.setattr(job_crud, "fail_job", refused)
        await _tick(service)
    await _ticks(service, 6)
    assert await _settled(durable_db) == due, await _jobs(durable_db)


@pytest.mark.parametrize("raises", [False, True], ids=["control", "raises"])
async def test_a_camera_that_raises_does_not_give_another_more_tries(
    durable_db: Maker,
    protect: _Protect,
    monkeypatch: pytest.MonkeyPatch,
    raises: bool,
) -> None:
    async def process(job_id: str, _day: str, camera: str, _interval: int) -> None:
        if camera == "cam_b" and raises:
            raise RuntimeError("no")
        async with durable_db() as db:
            await job_crud.fail_job(db, job_id, error="no")
            await db.commit()

    monkeypatch.setattr(
        worker, "get_job_processor", lambda: types.SimpleNamespace(_process_job=process)
    )
    await _setup(durable_db, captured=(1,), cameras=("cam_a", "cam_b"))
    await _ticks(NightlyTimelapseService(), 7)
    tried = [name for name, _ in await _jobs(durable_db)]
    assert tried.count("cam_a") == worker.MAX_TRIES


@pytest.mark.parametrize("what", ["control", "timelapse", "job"])
async def test_deleting_while_the_night_is_due(
    durable_db: Maker, protect: _Protect, encoder: _Encoder, what: str
) -> None:
    """cam_a is made and cam_b's job hangs elsewhere; a person then deletes cam_a's row."""
    protect.names = ["cam_a", "cam_b"]
    await _setup(
        durable_db, captured=(1,), cameras=("cam_a", "cam_b"), keep_images=False
    )
    async with durable_db() as db:
        await job_crud.create_job(
            db, title="t", camera_safe_name="cam_b", target_date=_day(1), interval=60
        )
        await db.commit()
    service = NightlyTimelapseService()
    assert not await _tick(service)
    async with durable_db() as db:
        if what == "timelapse":
            await db.delete((await db.scalars(select(Timelapse))).one())
        if what == "job":
            await db.delete(
                (
                    await db.scalars(select(Job).where(Job.camera_safe_name == "cam_a"))
                ).one()
            )
        await db.commit()
    await _ticks(service, 2)
    async with durable_db() as db:
        rows = await db.scalar(select(func.count()).select_from(Timelapse))
    assert rows == (0 if what == "timelapse" else 1)
    (video,) = config.VIDEO_OUTPUT_PATH.rglob("*.mp4")
    assert video.read_text() == f"{FRAMES} frames"
