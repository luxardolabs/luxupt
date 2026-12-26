"""A historical job on a daylight-saving day fetches only inside its window, and a keep-off job
deletes every frame and failed fetch it made.

The real HistoricalFetchCoreService runs against a fake Protect client (the HTTP boundary);
it has no recording of every 4th.
"""

import asyncio
from datetime import UTC, date, datetime, time
from pathlib import Path
from types import TracebackType
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.services.core.historical_fetch_core_service as fetch_mod
import app.services.core.job_core_service as job_mod
from app.clients.protect_client import ProtectAuthError, ProtectRequestError
from app.core import config
from app.crud import job_crud, scheduler_settings_crud
from app.models.camera_model import Camera
from app.models.capture_model import Capture
from app.models.enum_model import CaptureMethod
from app.schemas.historical_fetch_schema import HistoricalFetchResult
from app.services.core.historical_fetch_core_service import HistoricalFetchCoreService
from app.services.core.job_core_service import JobCoreService, JobProcessor
from app.workers.timelapse_service import TimelapseService

INTERVAL = 600
CHICAGO = ZoneInfo("America/Chicago")
SPRING = date(2026, 3, 8)  # America/Chicago springs forward 02:00 -> 03:00
FALL = date(2026, 11, 1)  # falls back 02:00 -> 01:00
PLAIN = date(2026, 3, 1)


class _Protect:
    """Fake Protect: records each requested instant; it has no recording of every 4th."""

    requested: list[datetime] = []

    def __init__(self, **_kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> _Protect:
        return self

    async def __aexit__(
        self,
        _type: type[BaseException] | None,
        _value: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        return None

    async def historical_snapshot(self, _camera_id: str, ts: datetime) -> bytes:
        _Protect.requested.append(ts)
        if len(_Protect.requested) % 4 == 1:
            raise ProtectRequestError("HTTP 404: Recording not found")
        return b"\xff\xd8\xff"


@pytest.fixture
def stack(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(config, "IMAGE_OUTPUT_PATH", tmp_path / "images")
    monkeypatch.setattr(config, "VIDEO_OUTPUT_PATH", tmp_path / "videos")
    monkeypatch.setattr(config, "THUMBNAIL_CACHE_PATH", tmp_path / "thumbs")
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", "America/Chicago")
    monkeypatch.setattr(config, "UNIFI_PROTECT_BASE_URL", "https://protect.test")
    monkeypatch.setattr(config, "UNIFI_PROTECT_USERNAME", "user")
    monkeypatch.setattr(config, "UNIFI_PROTECT_PASSWORD", "pass")
    monkeypatch.setattr(fetch_mod, "ProtectClient", _Protect)
    _Protect.requested = []

    async def encoded(*args: object, **kwargs: object) -> bool:
        for arg in (*args, *kwargs.values()):
            if isinstance(arg, Path) and arg.suffix == ".mp4":
                await asyncio.to_thread(arg.touch)
        return True

    async def finalize(*_args: object) -> bool:
        return True

    monkeypatch.setattr(TimelapseService, "_create_video", encoded)
    monkeypatch.setattr(JobProcessor, "_finalize_successful_job", finalize)


async def _job(db: AsyncSession, day: date, start: time, end: time) -> str:
    settings = await scheduler_settings_crud.get_settings(db)
    settings.keep_images = True
    db.add(
        Camera(
            camera_id="cam-1",
            name="Cam A",
            safe_name="cam_a",
            video_mode="default",
            supports_full_hd_snapshot=False,
            state="CONNECTED",
        )
    )
    job = await JobCoreService(db).create(
        title="cam_a_hist",
        camera_safe_name="cam_a",
        target_date=day,
        interval=INTERVAL,
        keep_images=False,
        job_type="historical",
        start_at=datetime.combine(day, start, tzinfo=CHICAGO),
        end_at=datetime.combine(day, end, tzinfo=CHICAGO),
        daily_window_start=start,
        daily_window_end=end,
    )
    await db.flush()
    return job.job_id


@pytest.mark.parametrize(
    ("day", "start", "end"),
    [
        (PLAIN, time(1, 30), time(3, 30)),
        (FALL, time(0, 30), time(2, 30)),
        (SPRING, time(1, 30), time(3, 30)),
        (SPRING, time(2, 30), time(4, 0)),
    ],
)
async def test_a_keep_off_historical_job_deletes_every_frame_it_fetched(
    db: AsyncSession,
    stack: None,
    monkeypatch: pytest.MonkeyPatch,
    day: date,
    start: time,
    end: time,
) -> None:
    job_id = await _job(db, day, start, end)
    # One fetch at a time: the test harness binds one connection.
    fetched = await HistoricalFetchCoreService().run_historical_job(
        job_id, concurrency=1
    )

    class _Fetched:
        async def run_historical_job(self, _job_id: str) -> HistoricalFetchResult:
            return fetched

    monkeypatch.setattr(job_mod, "HistoricalFetchCoreService", _Fetched)
    assert await db.scalar(
        select(Capture.id).where(
            Capture.capture_method == CaptureMethod.PROTECT_HISTORICAL
        )
    )

    await JobProcessor()._process_job(job_id, day.isoformat(), "cam_a", INTERVAL)

    left = list(await db.scalars(select(Capture.timestamp)))
    # Files go after the commit, in a worker thread.
    for _ in range(100):
        files = await asyncio.to_thread(
            lambda: list(config.IMAGE_OUTPUT_PATH.rglob("*.jpg"))
        )
        if not files:
            break
        await asyncio.sleep(0.02)
    assert (left, files) == ([], [])


async def test_the_spring_forward_fetch_stays_inside_its_window(
    db: AsyncSession, stack: None
) -> None:
    job_id = await _job(db, SPRING, time(1, 30), time(3, 30))

    await HistoricalFetchCoreService().run_historical_job(job_id, concurrency=1)

    start_at = datetime.combine(SPRING, time(1, 30), tzinfo=CHICAGO).timestamp()
    end_at = datetime.combine(SPRING, time(3, 30), tzinfo=CHICAGO).timestamp()
    instants = sorted(ts.astimezone(UTC).timestamp() for ts in _Protect.requested)
    # 01:30 CST to 03:30 CDT is one real hour: six 10-minute frames.
    assert len(instants) == 6
    assert all(start_at <= t < end_at for t in instants)
    assert all(
        later - earlier == INTERVAL
        for earlier, later in zip(instants, instants[1:], strict=False)
    )


async def test_every_frame_is_in_the_folder_of_the_day_its_row_says(
    db: AsyncSession, stack: None
) -> None:
    """The first day's fetch begins at 20:00 local, which is the next day in UTC."""
    job_id = await _job(db, PLAIN, time(20, 0), time(23, 0))
    job = await job_crud.get_by_job_id(db, job_id)
    assert job is not None
    job.daily_window_start = job.daily_window_end = None
    await db.commit()

    await HistoricalFetchCoreService().run_historical_job(job_id, concurrency=1)

    rows = (
        await db.execute(
            select(Capture.capture_date, Capture.file_path).where(
                Capture.file_path.is_not(None)
            )
        )
    ).all()
    assert {day for day, _ in rows} == {PLAIN}
    assert {"/".join(Path(path).parts[-4:-1]) for _, path in rows} == {"2026/03/01"}


HOST = "nvr-console.invalid"


@pytest.mark.parametrize(
    ("error", "kept"),
    [
        (httpx.ConnectError(f"certificate is not valid for '{HOST}'"), "ConnectError"),
        (httpx.ReadTimeout(f"{HOST} timed out"), "did not answer in time"),
        (httpx.InvalidURL(f"bad {HOST}"), "InvalidURL"),
        (OSError(28, "No space left on device", f"/mnt/{HOST}/a.jpg"), "No space left"),
        (ProtectAuthError("login failed: HTTP 429", 429), "HTTP 429"),
        (ProtectRequestError(f"HTTP 502 - no route to {HOST}", 502), "HTTP 502"),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else "",
)
async def test_a_failed_fetch_says_why_without_naming_the_console(
    db: AsyncSession,
    stack: None,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    kept: str,
) -> None:
    """Every signed-in user reads the stored reason on the Cameras page."""
    answered = _Protect.historical_snapshot

    async def snapshot(self: _Protect, camera_id: str, ts: datetime) -> bytes:
        if len(_Protect.requested) == 3:
            _Protect.requested.append(ts)
            raise error
        return await answered(self, camera_id, ts)

    monkeypatch.setattr(_Protect, "historical_snapshot", snapshot)
    job_id = await _job(db, PLAIN, time(1, 30), time(3, 30))
    await HistoricalFetchCoreService().run_historical_job(job_id, concurrency=1)

    said = [
        reason
        for reason in await db.scalars(select(Capture.error_message))
        if reason and "Recording not found" not in reason
    ]
    assert len(said) == 1
    assert kept in said[0]
    assert HOST not in said[0]
