"""Historical snapshot fetch service.

Drives a Job(job_type='historical'): iterates the requested timestamps with
bounded concurrency, calls ProtectClient.historical_snapshot() for each, and
writes JPEGs into the existing image tree so the downstream pipeline (the
existing TimelapseService._create_video) can render the MP4 unchanged.

Frame path layout (matches the live capture path):
    output/images/{camera.safe_name}/{interval}s/{YYYY}/{MM}/{DD}/{safe_name}_{ts}.jpg

Capture rows are inserted with status='success' or 'failed' so the image
browser and stats services see historical frames the same as live ones.
"""

from __future__ import annotations

import asyncio
import logging
import time as time_module
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import httpx

from app.clients.protect_client import (
    ProtectAuthError,
    ProtectClient,
    ProtectRequestError,
)
from app.core import config
from app.crud.camera_crud import camera_crud
from app.crud.capture_crud import capture_crud
from app.crud.job_crud import job_crud
from app.db.database import get_db_context
from app.models.enum_model import CaptureMethod, CaptureStatus, JobStatus
from app.schemas.capture_schema import CaptureCreate
from app.schemas.historical_fetch_schema import ERROR_SHARE, HistoricalFetchResult
from app.services.core.settings_core_service import SettingsCoreService
from app.utils.async_fs import path_mkdir
from app.utils.error_text import shown_error
from app.utils.timezones import business_day, display_zone

logger = logging.getLogger(__name__)

DEFAULT_CONCURRENCY = 8
# Recording-write lag — `recording-snapshot?ts=now()` returns 404. Reject any
# requested timestamps within this window of "now" to avoid known failures.
MIN_RECORDING_LAG_SECONDS = 60


def _expand_timestamps(
    *,
    start_at: datetime,
    end_at: datetime,
    interval_seconds: int,
    daily_start: time | None,
    daily_end: time | None,
) -> list[datetime]:
    """Expand a range + optional daily window into the list of timestamps to fetch.

    Steps are taken and compared in real time (UTC): wall-clock arithmetic on an aware datetime
    would step into a daylight-saving gap and past the window's end.
    """
    timestamps: list[datetime] = []
    step = timedelta(seconds=interval_seconds)
    for window_start, window_end in fetch_windows(
        start_at=start_at, end_at=end_at, daily_start=daily_start, daily_end=daily_end
    ):
        cur = window_start
        while cur.timestamp() < window_end.timestamp():
            timestamps.append(cur)
            cur = (cur.astimezone(UTC) + step).astimezone(cur.tzinfo)
    return timestamps


def fetch_windows(
    *,
    start_at: datetime,
    end_at: datetime,
    daily_start: time | None,
    daily_end: time | None,
) -> list[tuple[datetime, datetime]]:
    """The [start, end) spans a historical job fetches: each day's window inside the range.

    A day has two when the clock is set back inside its window's hours.
    """
    windows: list[tuple[datetime, datetime]] = []
    # A daily window is a WALL CLOCK the user set ("capture 08:00-18:00"), so both the
    # day boundaries and the window bounds are resolved in the business zone and then
    # converted back to UTC instants. Resolving them against start_at's own zone would
    # silently mean UTC now that job timestamps are stored aware-UTC.
    zone = display_zone()
    cur_date = business_day(start_at)
    last_date = business_day(end_at)

    while cur_date <= last_date:
        next_day = datetime.combine(cur_date + timedelta(days=1), time(0), tzinfo=zone)
        spans = [(datetime.combine(cur_date, time(0), tzinfo=zone), next_day)]
        if daily_start is not None and daily_end is not None:
            if spans[0][0].utcoffset() != next_day.utcoffset() and (
                daily_start < daily_end
            ):
                spans = _spans_on_a_clock_change(spans[0], daily_start, daily_end)
            else:
                end_day = cur_date
                # If end-of-day rolls past midnight, push to next day
                if daily_end <= daily_start:
                    end_day += timedelta(days=1)
                spans = [
                    (
                        datetime.combine(cur_date, daily_start, tzinfo=zone),
                        datetime.combine(end_day, daily_end, tzinfo=zone),
                    )
                ]
        for span_start, span_end in spans:
            # As instants: two values in one zone compare by wall clock, wrong across DST.
            cur = max(span_start, start_at, key=datetime.timestamp)
            limit = min(span_end, end_at, key=datetime.timestamp)
            if cur.timestamp() < limit.timestamp():
                windows.append((cur, limit))
        cur_date += timedelta(days=1)
    return windows


def _spans_on_a_clock_change(
    day: tuple[datetime, datetime], daily_start: time, daily_end: time
) -> list[tuple[datetime, datetime]]:
    """The spans of a day whose wall clock is inside the daily window, on a day it is changed.

    An hour the clock skips is in none of them, and one it repeats is in them twice.
    """
    minute = timedelta(minutes=1)
    zone = day[0].tzinfo
    spans: list[tuple[datetime, datetime]] = []
    cur, end = (at.astimezone(UTC) for at in day)
    while cur < end:
        if daily_start <= cur.astimezone(zone).time() < daily_end:
            if spans and spans[-1][1] == cur:
                spans[-1] = (spans[-1][0], cur + minute)
            else:
                spans.append((cur, cur + minute))
        cur += minute
    return spans


def _frame_path(safe_name: str, interval: int, ts: datetime) -> Path:
    """Where a frame is written: in the folder of its local day, whatever zone `ts` is in."""
    day = business_day(ts)
    return (
        config.IMAGE_OUTPUT_PATH
        / safe_name
        / f"{interval}s"
        / f"{day.year:04d}"
        / f"{day.month:02d}"
        / f"{day.day:02d}"
        / f"{safe_name}_{int(ts.timestamp())}.jpg"
    )


def _why_no_frame(error: Exception) -> str:
    """What a failed capture says. The client's own text can name the console, and every signed-in
    user reads this; the log has the whole of it."""
    match error:
        case httpx.TimeoutException():
            return "Protect did not answer in time"
        case httpx.HTTPError() | httpx.InvalidURL():
            return f"The connection to Protect failed ({type(error).__name__})"
        case ProtectRequestError():
            answer = f" (HTTP {error.status})" if error.status else ""
            return f"Protect did not give the image{answer}"
        case OSError():
            return f"The image could not be saved: {error.strerror or type(error).__name__}"
        case _:
            return f"{type(error).__name__}: {shown_error(error)[:500]}"


def _write_whole(path: Path, image: bytes) -> None:
    """Write an image in one step, so that one there already is lost only to a whole new one."""
    unfinished = path.with_name(f"{path.name}.part")
    try:
        unfinished.write_bytes(image)
        unfinished.replace(path)
    except OSError:
        unfinished.unlink(missing_ok=True)
        raise


async def _resolve_protect_creds() -> tuple[str, str, str, bool]:
    """(base_url, username, password, verify_ssl) with env-var precedence over DB."""
    async with get_db_context(read_only=True) as session:
        return await SettingsCoreService(session).get_protect_credentials()


async def _is_canceled(job_id: str) -> bool:
    async with get_db_context(read_only=True) as session:
        job = await job_crud.get_by_job_id(session, job_id)
    # A cancelled job may be deleted at once, by a second click or by its replacement
    return job is None or job.status == JobStatus.CANCELLED


class HistoricalJobCanceled(RuntimeError):
    pass


class ProtectNotConfiguredError(RuntimeError):
    """The Protect address, username or password needed for recordings is not set."""


class HistoricalFetchCoreService:
    """Drives Job(job_type='historical'): fetches all frames for a job into the image tree."""

    async def run_historical_job(
        self,
        job_id: str,
        *,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> HistoricalFetchResult:
        """Fetch all historical frames for a job and write them to the image tree.

        Takes the job's ID and refetches, rather than accepting a handed-in ORM ``Job``.
        A core service that accepts a model instance inherits whatever session that
        instance came from — and this method runs long enough (a full day of frames) that
        the caller's session is closed well before it finishes, so every attribute read
        here would be a detached-instance gamble. Refetching also means the job_type and
        window it validates are the ones in the database now, not a snapshot from before
        the fetch started.

        Does NOT render video — the caller (JobProcessor) invokes
        TimelapseService._create_video() afterwards.
        """
        async with get_db_context(read_only=True) as session:
            job = await job_crud.get_by_job_id(session, job_id)
        if job is None:
            raise ValueError(f"job {job_id!r} not found")

        if job.job_type not in ("historical", "historical_combined"):
            raise ValueError(f"run_historical_job called on job_type={job.job_type!r}")
        if job.start_at is None or job.end_at is None:
            raise ValueError(f"historical job {job.job_id} missing start_at/end_at")
        if job.end_at <= job.start_at:
            raise ValueError(f"historical job {job.job_id} has end_at <= start_at")

        # Reject ranges that overlap the recording-write-lag window
        cutoff = datetime.now(tz=job.end_at.tzinfo) - timedelta(
            seconds=MIN_RECORDING_LAG_SECONDS
        )
        if job.end_at > cutoff:
            raise ValueError(
                f"historical job end_at must be at least {MIN_RECORDING_LAG_SECONDS}s in the past "
                f"(recording-snapshot can 404 on too-recent timestamps)"
            )

        # Look up the camera (need camera_id for Protect, camera.id for capture row)
        async with get_db_context(read_only=True) as session:
            camera = await camera_crud.get_by_safe_name(session, job.camera_safe_name)
        if camera is None:
            raise ValueError(f"camera {job.camera_safe_name!r} not found")

        timestamps = _expand_timestamps(
            start_at=job.start_at,
            end_at=job.end_at,
            interval_seconds=job.interval,
            daily_start=job.daily_window_start,
            daily_end=job.daily_window_end,
        )
        if not timestamps:
            raise ValueError(f"historical job {job.job_id} produced 0 timestamps")

        # Update the job's frame counts so the UI shows expected total
        async with get_db_context() as session:
            await job_crud.update_progress(
                session,
                job.job_id,
                progress=0.0,
                message=f"Fetching {len(timestamps)} frames from Protect…",
            )
            await session.commit()

        base_url, username, password, verify_ssl = await _resolve_protect_creds()
        if not (base_url and username and password):
            raise ProtectNotConfiguredError(
                "Protect credentials (base_url + username + password) are not configured"
            )

        semaphore = asyncio.Semaphore(concurrency)
        completed = 0
        succeeded = 0
        no_recording = 0  # HTTP 404 "Recording not found" — gap in Protect's storage
        errors = 0  # everything else (auth, network, malformed response)
        # Set once Protect refuses the login or too many frames failed for a video: the rest
        # would only fail too, each after its own login or timeout
        stopped = False
        canceled = False
        completed_lock = asyncio.Lock()
        started = time_module.time()

        async with ProtectClient(
            base_url=base_url,
            username=username,
            password=password,
            verify_ssl=verify_ssl,
        ) as pc:

            async def fetch_one(ts: datetime) -> None:
                nonlocal completed, succeeded, no_recording, errors
                nonlocal stopped, canceled
                async with semaphore:
                    if stopped or canceled:
                        return
                    if await _is_canceled(job.job_id):
                        canceled = True
                        return

                    path = _frame_path(job.camera_safe_name, job.interval, ts)
                    await path_mkdir(path.parent, parents=True, exist_ok=True)

                    fetch_start = time_module.time()
                    status = CaptureStatus.SUCCESS
                    failure_kind: str | None = None  # "no_recording" | "error"
                    error_msg: str | None = None
                    file_size: int | None = None
                    try:
                        jpg = await pc.historical_snapshot(camera.camera_id, ts)
                        await asyncio.to_thread(_write_whole, path, jpg)
                        file_size = len(jpg)
                    except ProtectRequestError as e:
                        status = CaptureStatus.FAILED
                        # Protect returns HTTP 404 "Recording not found" for timestamps that
                        # fall in a gap (camera offline, not recording, etc). That's not an
                        # error per se — track separately so the UI can be honest about it.
                        if "404" in str(e) and "Recording not found" in str(e):
                            failure_kind = "no_recording"
                            error_msg = "Recording not found"
                        else:
                            failure_kind = "error"
                            error_msg = _why_no_frame(e)
                            logger.warning(
                                "Protect gave no past image",
                                extra={
                                    "camera": camera.name,
                                    "status": e.status,
                                    "error_type": type(e).__name__,
                                },
                                exc_info=True,
                            )
                    except Exception as e:
                        logger.warning(
                            "Historical snapshot failed; recording a failed capture",
                            extra={"camera": camera.name, "timestamp": ts.isoformat()},
                            exc_info=True,
                        )
                        status = CaptureStatus.FAILED
                        failure_kind = "error"
                        error_msg = _why_no_frame(e)
                        stopped = stopped or isinstance(e, ProtectAuthError)

                    # Record capture row
                    try:
                        async with get_db_context() as session:
                            # A repeated fetch replaces what the last one recorded
                            await capture_crud.delete_fetched_frame(
                                session,
                                camera_safe_name=job.camera_safe_name,
                                interval=job.interval,
                                timestamp=int(ts.timestamp()),
                                failed_only=status != CaptureStatus.SUCCESS,
                            )
                            await capture_crud.create(
                                session,
                                obj_in=CaptureCreate(
                                    camera_db_id=camera.id,
                                    camera_id=camera.camera_id,
                                    camera_safe_name=job.camera_safe_name,
                                    timestamp=int(ts.timestamp()),
                                    capture_datetime=ts,
                                    # Business day, not the UTC day — same reason as the
                                    # live path: this must match the folder the frame is
                                    # written to and the day the browse filters query.
                                    capture_date=business_day(ts),
                                    interval=job.interval,
                                    status=status,
                                    capture_method=CaptureMethod.PROTECT_HISTORICAL,
                                    file_path=str(path)
                                    if status == "success"
                                    else None,
                                    file_name=path.name
                                    if status == "success"
                                    else None,
                                    file_size=file_size,
                                    error_message=error_msg,
                                    capture_duration_ms=int(
                                        (time_module.time() - fetch_start) * 1000
                                    ),
                                ),
                            )
                            await session.commit()
                    except Exception as e:
                        logger.warning(
                            "Failed to record capture row",
                            extra={
                                "job_id": job.job_id,
                                "ts": ts.isoformat(),
                                "error_type": type(e).__name__,
                            },
                            exc_info=True,
                        )

                    async with completed_lock:
                        completed += 1
                        if status == "success":
                            succeeded += 1
                        elif failure_kind == "no_recording":
                            no_recording += 1
                        else:
                            errors += 1
                            stopped = stopped or errors > len(timestamps) * ERROR_SHARE

                        # Throttled progress writes: every ~5 frames or every 10%
                        if completed % max(
                            1, len(timestamps) // 20
                        ) == 0 or completed == len(timestamps):
                            parts = [f"{succeeded} ok"]
                            if no_recording:
                                parts.append(f"{no_recording} no-recording")
                            if errors:
                                parts.append(f"{errors} errors")
                            try:
                                async with get_db_context() as session:
                                    await job_crud.update_progress(
                                        session,
                                        job.job_id,
                                        progress=(completed / len(timestamps)) * 100.0,
                                        message=f"Fetched {completed}/{len(timestamps)} ({', '.join(parts)})",
                                        current_image=str(path),
                                    )
                                    await session.commit()
                            except Exception as e:
                                # Progress is advisory: the fetch carries on, but the
                                # failed write is recorded rather than dropped.
                                logger.warning(
                                    "Progress update failed",
                                    extra={
                                        "job_id": job.job_id,
                                        "error_type": type(e).__name__,
                                    },
                                    exc_info=True,
                                )

            await asyncio.gather(*(fetch_one(ts) for ts in timestamps))
        if canceled:
            logger.info(
                "Historical job canceled mid-flight", extra={"job_id": job.job_id}
            )
            raise HistoricalJobCanceled()

        if stopped:
            errors = len(timestamps) - succeeded - no_recording
        elapsed = time_module.time() - started
        logger.info(
            "Historical fetch complete",
            extra={
                "job_id": job.job_id,
                "camera": job.camera_safe_name,
                "frames": len(timestamps),
                "succeeded": succeeded,
                "no_recording": no_recording,
                "errors": errors,
                "elapsed_seconds": round(elapsed, 1),
            },
        )

        return HistoricalFetchResult(
            frames_attempted=len(timestamps),
            frames_succeeded=succeeded,
            no_recording=no_recording,
            errors=errors,
            elapsed_seconds=elapsed,
        )
