"""What must hold for the nightly run: bounded work, no blocked nights, no lost rows."""

import asyncio
import types
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.clients.protect_client as private_api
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
    JobType,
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
        self.broken_day: date | None = None
        self.broken_status = 500
        self.hold: asyncio.Event | None = None
        self.fetching = asyncio.Event()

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

            async def historical_snapshot(self, camera_id: str, ts: datetime) -> bytes:
                console.asked += 1
                console.fetching.set()
                if console.hold:
                    await console.hold.wait()
                if to_display(ts).date() == console.broken_day:
                    raise ProtectRequestError(
                        "recording-snapshot failed: HTTP 404 - Recording not found"
                        if console.broken_status == 404
                        else "recording-snapshot failed: HTTP 500 - Internal error"
                    )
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

    async def create(_self: object, *a: Path, **k: object) -> bool:
        if a:
            return await fake.create_video(a[0], a[1], str(a[2]))
        output, frames = k["output_path"], k["frame_files"]
        assert isinstance(output, Path)
        assert isinstance(frames, list)
        await asyncio.to_thread(output.write_text, f"{len(frames)} frames")
        return True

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


async def _made_already(maker: Maker, due: datetime) -> None:
    """The night due at `due` ran on time and made its video."""
    async with maker() as db:
        job = await job_crud.create_job(
            db, title="t", camera_safe_name="cam_a", target_date=_day(1), interval=60
        )
        await job_crud.complete_job(db, job.job_id)
        job.completed_at = due + timedelta(minutes=5)
        await db.commit()


@pytest.mark.parametrize("tries", [1, 8], ids=["control", "two-hours"])
async def test_a_refused_password_does_not_fill_the_database(
    durable_db: Maker,
    protect: _Protect,
    encoder: _Encoder,
    monkeypatch: pytest.MonkeyPatch,
    tries: int,
) -> None:
    """The real Protect client; the console lists its cameras and refuses the account."""
    logins = 0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal logins
        logins += request.url.path == "/api/auth/login"
        return httpx.Response(401, text="no")

    real = httpx.AsyncClient

    def client(**_kwargs: object) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(answer))

    monkeypatch.setattr(hist, "ProtectClient", private_api.ProtectClient)
    monkeypatch.setattr(
        private_api,
        "httpx",
        types.SimpleNamespace(
            AsyncClient=client, Timeout=httpx.Timeout, Limits=httpx.Limits
        ),
    )
    await _setup(
        durable_db,
        interval=3600,
        enabled_intervals=[3600],
        source=ScheduleSource.HISTORICAL,
    )
    await _ticks(NightlyTimelapseService(), tries)
    async with durable_db() as db:
        rows = await db.scalar(select(func.count()).select_from(Capture))
    # A refused login ends the fetch, and a repeated fetch replaces its rows.
    assert rows is not None
    assert (rows <= 8, logins <= 8 * tries) == (True, True), (rows, logins)


@pytest.mark.parametrize("status", [404, 500], ids=["control", "server-error"])
async def test_one_unreadable_day_does_not_block_the_nights_after_it(
    durable_db: Maker, protect: _Protect, encoder: _Encoder, status: int
) -> None:
    """One camera. Protect cannot read day 3 and has days 2 and 1 in full."""
    await _setup(
        durable_db,
        nights_behind=3,
        interval=3600,
        enabled_intervals=[3600],
        source=ScheduleSource.HISTORICAL,
    )
    protect.broken_day, protect.broken_status = _day(3), status
    await _ticks(NightlyTimelapseService(), 12)
    videos = sorted(p.name for p in config.VIDEO_OUTPUT_PATH.rglob("*.mp4"))
    assert videos == [f"cam_a_{_day(ago):%Y%m%d}_3600s.mp4" for ago in (2, 1)]


@pytest.mark.parametrize("case", ["control-on", "control-no-edit", "edit-while-off"])
async def test_a_run_time_edited_while_off_does_not_make_the_night_again(
    durable_db: Maker, protect: _Protect, made: list[tuple[str, str]], case: str
) -> None:
    """Today's run is done. Off, a run time already past, and on again within minutes."""
    due = await _setup(durable_db, nights_behind=0, captured=(1,))
    await _made_already(durable_db, due)
    old, new = (to_display(due + timedelta(minutes=m)).time() for m in (0, 30))
    saves = {
        "control-on": [(True, new)],
        "control-no-edit": [(False, old), (True, old)],
        "edit-while-off": [(False, old), (False, new), (True, new)],
    }[case]
    for enabled, run_time in saves:
        async with durable_db() as db:
            await SettingsCoreService(db).update_scheduler_settings(
                {"enabled": enabled, "run_time": run_time}
            )
            await db.commit()
    await _ticks(NightlyTimelapseService(), 1)
    assert made == []


@pytest.mark.parametrize("missing", [False, True], ids=["control", "no-password"])
async def test_a_missing_protect_password_does_not_give_up_the_night(
    durable_db: Maker, protect: _Protect, encoder: _Encoder, missing: bool
) -> None:
    due = await _setup(
        durable_db,
        interval=3600,
        enabled_intervals=[3600],
        source=ScheduleSource.HISTORICAL,
    )
    protect.wrong_password = not missing
    if missing:
        async with durable_db() as db:
            await fetch_settings_crud.update_settings(db, obj_in={"password": None})
            await db.commit()
    service = NightlyTimelapseService()
    await _ticks(service, 5)
    assert await _settled(durable_db) < due, (await _errors(durable_db))[-1]


@pytest.mark.parametrize("ids", [1, 2], ids=["control", "replaced-that-day"])
async def test_a_day_with_images_of_two_cameras_of_one_name_is_made_at_once(
    durable_db: Maker, protect: _Protect, encoder: _Encoder, ids: int
) -> None:
    due = await _setup(durable_db, captured=(1,))
    if ids == 2:
        async with durable_db() as db:
            last = await db.scalar(select(Capture).order_by(Capture.id.desc()))
            assert last is not None
            last.camera_id = "id-new"
            await db.commit()
    await _tick(NightlyTimelapseService())
    assert await _settled(durable_db) == due, await _jobs(durable_db)


@pytest.mark.parametrize("moved", [False, True], ids=["control", "elsewhere"])
async def test_a_kept_video_stays_listed_with_its_file(
    durable_db: Maker, protect: _Protect, encoder: _Encoder, moved: bool
) -> None:
    """Recreate is off and the day has a recorded video, stored under another folder."""
    await _setup(durable_db, captured=(1,), recreate_existing=False)
    day = _day(1)
    folder = config.VIDEO_OUTPUT_PATH / f"{day:%Y/%m}" / "cam_a"
    path = (folder if moved else folder / "60s") / f"cam_a_{day:%Y%m%d}_60s.mp4"
    path.parent.mkdir(parents=True)
    path.write_text("1440 frames")
    async with durable_db() as db:
        db.add(
            Timelapse(
                camera_id="id-cam_a",
                camera_safe_name="cam_a",
                timelapse_date=day,
                interval=60,
                frame_count=1440,
                frame_rate=30,
                duration_seconds=48.0,
                status="completed",
                file_path=str(path),
                file_name=path.name,
            )
        )
        await db.commit()
    await _tick(NightlyTimelapseService())
    async with durable_db() as db:
        listed = list(await db.scalars(select(Timelapse.file_path)))
    assert str(path) in listed, (listed, await _jobs(durable_db))


async def test_a_combined_job_leaves_the_days_own_video_alone(
    durable_db: Maker, protect: _Protect, encoder: _Encoder
) -> None:
    await _setup(durable_db, nights_behind=2, captured=(2, 1))
    await _ticks(NightlyTimelapseService(), 1)
    zone = display_zone()
    async with durable_db() as db:
        job = await job_crud.create_job(
            db,
            title="c",
            camera_safe_name="cam_a",
            camera_id="id-cam_a",
            target_date=_day(2),
            interval=60,
            keep_images=False,
            job_type=JobType.HISTORICAL_COMBINED,
            start_at=datetime.combine(_day(2), time(0), tzinfo=zone).astimezone(UTC),
            end_at=datetime.combine(_day(1), time(23, 59), tzinfo=zone).astimezone(UTC),
            daily_window_start=time(0),
            daily_window_end=time(23, 59),
        )
        await db.commit()
    await JobProcessor()._process_job(job.job_id, str(_day(2)), "cam_a", 60)
    async with durable_db() as db:
        rows = list(await db.scalars(select(Timelapse)))
    assert sorted((r.timelapse_date, r.end_date is None) for r in rows) == [
        (_day(2), False),
        (_day(2), True),
        (_day(1), True),
    ]
    assert len({r.file_path for r in rows}) == 3
    files = [Path(r.file_path or "missing") for r in rows]
    assert await asyncio.to_thread(lambda: all(f.is_file() for f in files))


@pytest.mark.parametrize("replaced", [False, True], ids=["control", "recreate"])
async def test_a_fetch_replaced_by_recreate_existing_stops(
    durable_db: Maker, protect: _Protect, encoder: _Encoder, replaced: bool
) -> None:
    """Recreate existing cancels and deletes the running job in one transaction."""
    due = await _setup(
        durable_db,
        interval=3600,
        enabled_intervals=[3600],
        source=ScheduleSource.HISTORICAL,
    )
    protect.hold = asyncio.Event()
    run = asyncio.create_task(_tick(NightlyTimelapseService()))
    await asyncio.wait_for(protect.fetching.wait(), 10)
    async with durable_db() as db:
        job = (await db.scalars(select(Job))).one()
        assert await JobCoreService(db).cancel_job(job.job_id)
        if replaced:
            assert await JobCoreService(db).delete_job(job.job_id)
        await db.commit()
    protect.hold.set()
    await run
    assert await _settled(durable_db) == due
    async with durable_db() as db:
        rows = [(r.camera_id, r.file_name) for r in await db.scalars(select(Timelapse))]
    assert rows == []
