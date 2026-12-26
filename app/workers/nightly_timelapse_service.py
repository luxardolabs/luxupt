"""The nightly timelapse run: when a night is due, what it makes, and nights that were missed."""

import asyncio
import contextlib
import fcntl
import logging
import os
import signal
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from functools import partial
from pathlib import Path
from typing import IO, TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.scheduler_settings_model import SchedulerSettings

import httpx
from sqlalchemy.exc import OperationalError

from app.clients.camera_manager import Camera as ProtectCamera
from app.clients.camera_manager import CameraManager, CameraManagerSettings
from app.core import config
from app.crud import (
    activity_crud,
    camera_crud,
    capture_crud,
    job_crud,
    timelapse_crud,
)
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.crud.scheduler_settings_crud import scheduler_settings_crud
from app.db.database import DATABASE_DIR, get_db_context
from app.db.post_commit import after_commit
from app.models.enum_model import (
    ActivityType,
    HistoricalFailure,
    JobStatus,
    ScheduleSource,
)
from app.services.core.job_core_service import (
    end_stale_jobs,
    get_job_processor,
    jobs_here,
    record_failures,
)
from app.utils import ffmpeg
from app.utils.async_fs import remove_file
from app.utils.nightly_schedule import day_made_by, due_runs
from app.utils.timezones import display_zone, to_display
from app.workers.timelapse_service import files_of_a_stopped_job

logger = logging.getLogger(__name__)

# A nightly run not finished this long after it was due counts as missed.
MISSED_AFTER = timedelta(minutes=10)
# How long a failed nightly run waits before it is tried again.
RETRY_AFTER = timedelta(minutes=15)
# The longest wait, reached by doubling, while Protect does not give the recordings.
LONGEST_RETRY = timedelta(hours=4)
# How often one camera's video of a night is tried before it is given up.
MAX_TRIES = 4
# The same while Protect does not give the recordings: over 15 hours, with the waits above.
MAX_PROTECT_TRIES = 8
# One process at a time makes the nights, the one that holds a lock on this file, which its end
# releases. Another looks for its turn this often.
LOCK_FILE = "nightly.lock"
TURN_SECONDS = 60

# What one job makes: (camera_id, camera_safe_name, interval)
type Target = tuple[str, str, int]
# How a job ended, or stands, and why it failed when that is known
type Outcome = tuple[JobStatus, object]


class NightNotDoneError(RuntimeError):
    """Some of a night's videos are still to be made; the message says why, in plain words."""


class ProtectUnansweredError(NightNotDoneError):
    """Protect gave none of what is still to be made."""


def _reason(error: Exception) -> str:
    """Why a run failed, for the activity log, which every signed-in user can read.

    Never the exception's own text: Protect's names its address.
    """
    if isinstance(error, NightNotDoneError):
        return str(error)
    if isinstance(error, httpx.HTTPStatusError):
        return f"Protect refused with status {error.response.status_code}"
    if isinstance(error, (httpx.RequestError, ConnectionError)):
        return "Protect did not answer"
    return "the log has the details"


class NightlyTimelapseService:
    """Starts each night's timelapse jobs once they are due, and makes up missed nights."""

    def __init__(self) -> None:
        """Start with nothing waiting."""
        self.running = False
        self.creation_task: asyncio.Task[None] | None = None
        # When a failed run is tried again, and why it failed
        self._retry_at: datetime | None = None
        self._run_error: str | None = None
        # The run being made, how often each (day, camera, interval) failed, and those done with:
        # given up, or cancelled by a person
        self._run: datetime | None = None
        self._failures: Counter[tuple[date, str, int]] = Counter()
        self._done_with: set[tuple[date, str, int]] = set()
        # How many tries in a row Protect did not answer
        self._unanswered = 0
        # Whether a video of the run is made, and whether another run waits behind it
        self._made_some = False
        self._run_behind = False
        # Held open while this process is the one that makes the nights
        self._turn: IO[str] | None = None

    async def _load_camera_manager_settings(self) -> CameraManagerSettings:
        """Load settings for CameraManager from database."""
        async with get_db_context(read_only=True) as session:
            fetch_settings = await fetch_settings_crud.get_settings(session)

            return CameraManagerSettings(
                base_url=config.UNIFI_PROTECT_BASE_URL or fetch_settings.base_url or "",
                api_key=config.UNIFI_PROTECT_API_KEY or fetch_settings.api_key or "",
                verify_ssl=(
                    config.UNIFI_PROTECT_VERIFY_SSL
                    if config.UNIFI_PROTECT_BASE_URL
                    else fetch_settings.verify_ssl
                ),
                request_timeout=fetch_settings.request_timeout,
                rate_limit=fetch_settings.rate_limit,
                rate_limit_buffer=fetch_settings.rate_limit_buffer,
                min_offset_seconds=fetch_settings.min_offset_seconds,
                max_offset_seconds=fetch_settings.max_offset_seconds,
                camera_refresh_interval=fetch_settings.camera_refresh_interval,
            )

    async def start(self) -> None:
        """Start the time-lapse service."""
        if self.running:
            logger.debug("Timelapse service is already running")
            return

        self.running = True

        try:
            # Start creation task
            self.creation_task = asyncio.create_task(self._run_creation_loop())
            await self.creation_task

        finally:
            await self.stop()

    async def stop(self) -> None:
        """Stop the time-lapse service."""
        if not self.running:
            return

        self.running = False

        # Cancel creation task
        if self.creation_task and not self.creation_task.done():
            self.creation_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.creation_task

        logger.info("Timelapse service stopped")

    def _take_turn(self) -> bool:
        """Lock the file that names the process making the nights. False while another has it."""
        lock = (DATABASE_DIR / LOCK_FILE).open("a", encoding="utf-8")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            return False
        except OSError as e:
            logger.warning(
                "This disk has no file locks; run the nightly timelapses in one process only",
                extra={"error_type": type(e).__name__},
            )
        self._turn = lock
        return True

    async def _wait_for_turn(self) -> None:
        """Wait while another process makes the nights: its jobs are not left over from a restart."""
        said = False
        while self.running and not await asyncio.to_thread(self._take_turn):
            if not said:
                logger.warning(
                    "Another LuxUPT process makes the nightly timelapses; waiting for it to end"
                )
                said = True
            await asyncio.sleep(TURN_SECONDS)

    async def _cleanup_stale_jobs(self, db: AsyncSession) -> None:
        """Mark any running/pending jobs as failed on startup and kill orphaned FFmpeg processes.

        Jobs in these states at startup are stale from a previous run
        that was interrupted (e.g., by a restart). Those this process is making are not: another
        process may have had the turn since it started.
        """
        # First, get all running jobs to kill their FFmpeg processes
        running_jobs = await job_crud.get_running_with_pids(db)
        for job in running_jobs:
            if job.pid and job.job_id not in jobs_here:
                try:
                    os.kill(job.pid, signal.SIGTERM)
                    logger.info(
                        "Killed orphaned FFmpeg process on startup",
                        extra={"job_id": job.job_id, "pid": job.pid},
                    )
                # swallowed-exceptions: the process already exited, which is what killing it wanted
                except ProcessLookupError:
                    pass
                except Exception as e:
                    logger.warning(
                        "Failed to kill orphaned FFmpeg",
                        extra={"pid": job.pid, "error_type": type(e).__name__},
                        exc_info=True,
                    )

        # Mark all stale jobs as failed and clear PIDs
        stale = await end_stale_jobs(db, "Killed on restart", but_not=jobs_here)
        if not stale:
            return
        leftovers = [
            path
            for job in stale
            if job.started_at
            for path in await asyncio.to_thread(
                files_of_a_stopped_job,
                job,
                {
                    video.file_name or Path(video.file_path or "").name
                    for video in await timelapse_crud.get_day_videos(
                        db,
                        camera_safe_name=job.camera_safe_name,
                        day=job.target_date,
                        interval=job.interval,
                    )
                },
            )
        ]
        for path in leftovers:
            after_commit(db, partial(remove_file, path))
        logger.info(
            "Cleaned up stale jobs from previous run",
            extra={"count": len(stale), "files": len(leftovers)},
        )

    async def _run_creation_loop(self) -> None:
        """Make the nights while it is this process's turn to."""
        await self._wait_for_turn()
        try:
            await self._make_nights()
        finally:
            if self._turn:
                self._turn.close()
                self._turn = None

    async def _make_nights(self) -> None:
        """Make each night's timelapses once they are due, and the nights missed before that.

        Wakes up every minute and reads the settings from the database, so a change to them
        takes effect quickly.
        """
        db_ready = False

        while self.running:
            ran = False
            try:
                settings = await self._read_schedule(start=not db_ready)
                if settings is None:
                    await asyncio.sleep(5)
                    continue
                db_ready = True
                if settings.enabled:
                    ran = await self._run_next_due(settings)
            except Exception as e:
                logger.exception(
                    "Error in scheduler loop", extra={"error_type": type(e).__name__}
                )

            # Another missed night may be waiting behind the one just made
            if not ran:
                await asyncio.sleep(60)

    async def _read_schedule(self, *, start: bool) -> SchedulerSettings | None:
        """The scheduler settings, or None while the database has no tables yet.

        At `start` it also clears the jobs an earlier run left behind.
        """
        # A failed read ends its transaction here, and with it the write lock the migrations
        # creating that table need, before the caller waits for them.
        try:
            async with get_db_context() as db:
                settings = await scheduler_settings_crud.get_settings(db)
                if start:
                    logger.info("Scheduler connected to database")
                    await self._cleanup_stale_jobs(db)
                return settings
        except OperationalError as db_error:
            if "no such table" not in str(db_error).lower():
                raise
            logger.info("Waiting for database to be initialized")
            return None

    async def _run_next_due(self, settings: SchedulerSettings) -> bool:
        """Make the oldest night that is due and not made yet. True when one was dealt with.

        A night counts as dealt with only once its run has finished, so one that failed, or was
        cut off by a restart, is due again.
        """
        now = datetime.now(UTC)
        settled = settings.settled_until
        if settled is None or settled > now:
            await self._settle(now, ran=False)
            return False

        due = due_runs(settings.run_time, settled, now)
        if not due or (self._retry_at and now < self._retry_at):
            return False

        missed = [run for run in due if now - run > MISSED_AFTER]
        run = due[0]
        if run != self._run:
            self._run = run
            self._run_error = None
            self._made_some = False
            self._unanswered = 0
        self._run_behind = len(due) > 1
        await self._report_missed(missed, settings)

        day = day_made_by(run, settings.days_ago)
        logger.info("Starting scheduled timelapse creation", extra={"date": str(day)})
        try:
            await record_failures()
            await self._make_night(run, settings, missed=run in missed)
        except Exception as e:
            wait = RETRY_AFTER
            if isinstance(e, ProtectUnansweredError):
                if self._run_behind and not self._made_some:
                    await self._try_latest(due[-1], settings)
                wait = min(RETRY_AFTER * 2**self._unanswered, LONGEST_RETRY)
                self._unanswered += 1
            self._retry_at = datetime.now(UTC) + wait
            self._run_error = _reason(e)
            logger.exception(
                "Scheduled timelapse creation failed; trying again later",
                extra={"error_type": type(e).__name__, "date": str(day)},
            )
            return False

        self._retry_at = None
        self._run_error = None
        await self._settle(run, ran=True)
        self._failures.clear()
        self._done_with = {key for key in self._done_with if key[0] > day}
        duration = (datetime.now(UTC) - now).total_seconds()
        logger.info(
            "Scheduled timelapse creation completed",
            extra={"date": str(day), "duration": ffmpeg.format_duration(duration)},
        )
        return True

    async def _make_night(
        self, run: datetime, settings: SchedulerSettings, *, missed: bool
    ) -> None:
        """Make the videos of one run; raises while some are still to be made."""
        day = day_made_by(run, settings.days_ago)
        await self._create_timelapses_for_date(
            datetime.combine(day, dt_time(0, 0), tzinfo=display_zone()),
            enabled_cameras=settings.enabled_cameras,
            enabled_intervals=settings.enabled_intervals,
            keep_images=settings.keep_images,
            due_at=run,
            missed=missed,
        )

    async def _try_latest(self, run: datetime, settings: SchedulerSettings) -> None:
        """Make the latest waiting night while Protect does not give the oldest one.

        When that works Protect is there, and the oldest night's failures count from then on, so
        one day it cannot read does not hold up the others for good.
        """
        try:
            await self._make_night(run, settings, missed=True)
        except Exception as e:
            logger.info(
                "The latest night cannot be made either",
                extra={"error_type": type(e).__name__},
                exc_info=True,
            )

    async def _settle(self, until: datetime, *, ran: bool) -> None:
        """Record that the nightly runs due up to `until` are dealt with."""
        async with get_db_context() as db:
            await scheduler_settings_crud.settle(db, until, ran=ran)

    async def _report_missed(
        self, missed: list[datetime], settings: SchedulerSettings
    ) -> None:
        """Write missed runs to the activity log, once until another one is missed."""
        reported = settings.reported_until
        if not missed or (reported and missed[-1] <= reported):
            return
        first, last = (
            day_made_by(run, settings.days_ago) for run in (missed[0], missed[-1])
        )
        which = f"for {first}" if first == last else f"for {first} to {last}"
        why = f" ({self._run_error})" if self._run_error else ""
        message = (
            f"The nightly timelapse {which} did not run or finish{why}. "
            "Making it from what is still available."
        )
        logger.warning(
            "Nightly timelapse missed",
            extra={"nights": len(missed), "first": str(first), "last": str(last)},
        )
        async with get_db_context() as db:
            await activity_crud.log(
                db,
                activity_type=ActivityType.ERROR,
                message=message,
                details={
                    "nights": len(missed),
                    "first": str(first),
                    "last": str(last),
                },
            )
            await scheduler_settings_crud.set_reported(db, missed[-1])

    async def _list_cameras(self) -> list[ProtectCamera]:
        """The cameras Protect has now, asked with the address and key saved now."""
        cm_settings = await self._load_camera_manager_settings()
        if not (cm_settings.base_url and cm_settings.api_key):
            return []
        async with CameraManager(cm_settings) as camera_manager:
            return await camera_manager.get_cameras()

    async def _available_targets(
        self,
        intervals: list[int],
        captured: list[Target],
        *,
        historical: bool,
        missed: bool,
    ) -> list[Target]:
        """What a day can be made from.

        Live capture needs only the images on disk (`captured`). A missed day is made from the
        cameras that have some, and so is any day while Protect does not answer. A camera Protect
        no longer lists still gets a video of the images it has.

        Raises:
            Exception: Protect did not answer, or has no cameras, and nothing can be made
                without it.
        """
        if missed and not historical:
            return captured
        try:
            listed = [(c.id, c.safe_name) for c in await self._list_cameras()]
        except Exception as e:
            if historical or not captured:
                raise
            logger.warning(
                "Protect did not answer; using the cameras that have images",
                extra={"error_type": type(e).__name__},
            )
            return captured
        if historical and not listed:
            # The recordings need only the Protect login; the list needs the API key too
            async with get_db_context(read_only=True) as db:
                listed = [
                    (c.camera_id, c.safe_name) for c in await camera_crud.get_active(db)
                ]
            if not listed:
                raise NightNotDoneError("no cameras are known yet")
        targets = [(*camera, interval) for camera in listed for interval in intervals]
        if historical:
            return targets
        named = {target[1:] for target in targets}
        return targets + [target for target in captured if target[1:] not in named]

    async def _targets(
        self,
        day: date,
        intervals: list[int],
        enabled_cameras: list[str] | None,
        *,
        historical: bool,
        due_at: datetime | None,
        missed: bool,
    ) -> tuple[list[Target], set[tuple[str, int]]]:
        """What to make for a day, as chosen and not made yet; and which of it must succeed.

        A camera with no images that day is tried once, so its job says so, and never again.
        """
        async with get_db_context(read_only=True) as db:
            captured = await capture_crud.get_captured_on(db, day)
            made = (
                await job_crud.completed_since(db, target_date=day, since=due_at)
                if due_at
                else set()
            )
        self._made_some |= bool(made)
        available = await self._available_targets(
            intervals, captured, historical=historical, missed=missed
        )
        targets = [
            (camera_id, safe_name, interval)
            for camera_id, safe_name, interval in available
            if interval in intervals
            and (not enabled_cameras or safe_name in enabled_cameras)
            and (safe_name, interval) not in made
            and (day, safe_name, interval) not in self._done_with
        ]
        # One video per name: a camera replaced that day has images under two IDs
        targets = list({target[1:]: target for target in targets}.values())
        possible = targets if historical else captured
        return targets, {(safe_name, interval) for _, safe_name, interval in possible}

    async def _create_timelapses_for_date(
        self,
        target_date: datetime,
        enabled_cameras: list[str] | None = None,
        enabled_intervals: list[int] | None = None,
        keep_images: bool | None = None,
        *,
        due_at: datetime | None = None,
        missed: bool = False,
    ) -> None:
        """Create time-lapses for a specific date.

        Args:
            target_date: The date to create timelapses for.
            enabled_cameras: List of camera safe_names to process, or None for all.
            enabled_intervals: List of intervals to process, or None for all.
            keep_images: Whether to keep source images after successful creation (default:
                the scheduler's Keep Source Images setting).
            due_at: When the nightly run was due. A timelapse completed since then is left alone:
                its images may be deleted already, and what is left would replace it with less.
            missed: The run is being made up late.
        """
        # Load settings from database if not provided
        async with get_db_context(read_only=True) as db:
            settings = await scheduler_settings_crud.get_settings(db)
            fetch_settings = await fetch_settings_crud.get_settings(db)
        if keep_images is None:
            keep_images = settings.keep_images

        # The scheduler source decides how the day's frames are obtained: live captures (default)
        # or an on-the-fly fetch from Protect's recordings for that day.
        historical = settings.source == ScheduleSource.HISTORICAL
        intervals = enabled_intervals or fetch_settings.get_intervals()
        targets, required = await self._targets(
            target_date.date(),
            intervals,
            enabled_cameras,
            historical=historical,
            due_at=due_at,
            missed=missed,
        )

        date_str = target_date.strftime("%Y-%m-%d")
        if not targets:
            logger.info("No timelapses to create", extra={"date": date_str})
            return
        logger.info(
            "Creating timelapses", extra={"date": date_str, "count": len(targets)}
        )

        await self._run_jobs(
            targets,
            required,
            target_date,
            historical=historical,
            keep_images=keep_images,
        )

    async def _outcome(self, job_id: str) -> Outcome:
        """How a job ended. One a person deleted counts as cancelled."""
        async with get_db_context(read_only=True) as db:
            job = await job_crud.get_by_job_id(db, job_id)
        if job is None:
            return JobStatus.CANCELLED, None
        return job.status, (job.result_details or {}).get("reason")

    async def _run_jobs(
        self,
        targets: list[Target],
        required: set[tuple[str, int]],
        target_date: datetime,
        *,
        historical: bool,
        keep_images: bool,
    ) -> None:
        """Run one job per target, each with its own sessions.

        A failure at Protect's end is not counted as a try, or an outage would cost the night.
        It is once a later night waits and other cameras have theirs: then it is this camera's.
        A camera Protect has no recordings of is not tried again.

        Raises:
            Exception: one of `required` could not be run, failed with tries left, or is still
                being made by someone else's job.
        """
        create = (
            self._create_historical_job_with_job
            if historical
            else self._create_timelapse_with_job
        )
        results = await asyncio.gather(
            *(
                create(name, interval, target_date, keep_images, camera_id=camera_id)
                for camera_id, name, interval in targets
            ),
            return_exceptions=True,
        )
        errors: list[Exception] = []
        ended: Counter[JobStatus] = Counter()
        failed: list[str] = []
        given_up: list[str] = []
        busy: list[str] = []
        unanswered = False
        for result in results:
            if isinstance(result, tuple) and result[0] == JobStatus.COMPLETED:
                self._made_some = True
        for (_, name, interval), result in zip(targets, results, strict=True):
            key = (target_date.date(), name, interval)
            if isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result
                logger.error(
                    "Timelapse task failed",
                    extra={"error_type": type(result).__name__, "camera": name},
                    exc_info=result,
                )
                errors.append(result)
                continue
            status, reason = result
            ended[status] += 1
            if status in (JobStatus.PENDING, JobStatus.RUNNING):
                busy.append(name)
            elif status == JobStatus.FAILED and (
                key[1:] in required and reason != HistoricalFailure.NO_RECORDING
            ):
                if reason == HistoricalFailure.PROTECT_FAILED:
                    unanswered = True
                if reason != HistoricalFailure.PROTECT_FAILED or (
                    self._made_some and self._run_behind
                ):
                    self._failures[key] += 1
                tries = (
                    MAX_PROTECT_TRIES
                    if reason == HistoricalFailure.PROTECT_FAILED
                    else MAX_TRIES
                )
                if self._failures[key] < tries:
                    failed.append(name)
                else:
                    self._done_with.add(key)
                    given_up.append(name)
            else:
                self._done_with.add(key)
        logger.info(
            "Timelapse creation summary",
            extra={
                "successful": ended[JobStatus.COMPLETED],
                "failed": ended[JobStatus.FAILED] + len(errors),
                "busy": len(busy),
            },
        )
        if given_up:
            await self._report_given_up(given_up, target_date.date())
        if errors:
            raise errors[0]
        if failed:
            names = ", ".join(sorted(set(failed)))
            if unanswered:
                raise ProtectUnansweredError(
                    f"Protect did not give the recordings of {names}"
                )
            raise NightNotDoneError(f"failed for {names}")
        if busy:
            raise NightNotDoneError(
                f"another job is still making {', '.join(sorted(set(busy)))}"
            )

    async def _report_given_up(self, names: list[str], day: date) -> None:
        """Write to the activity log that a day's video will not be tried again."""
        cameras = ", ".join(sorted(set(names)))
        async with get_db_context() as db:
            await activity_crud.log(
                db,
                activity_type=ActivityType.ERROR,
                message=f"The nightly timelapse for {day} was given up for {cameras} "
                f"after several tries. The Jobs tab has the reason.",
                details={"date": str(day), "cameras": sorted(set(names))},
            )

    async def _create_timelapse_with_job(
        self,
        camera_safe_name: str,
        interval: int,
        target_date: datetime,
        keep_images: bool,
        *,
        camera_id: str = "",
    ) -> Outcome:
        """Create a timelapse with job tracking for the scheduler.

        Uses the shared JobProcessor to ensure consistent behavior between
        scheduled and manual timelapse creation. Returns how the job ended, or the state of the
        job that is already making this video.
        """
        date_str = target_date.strftime("%Y-%m-%d")
        title = f"{camera_safe_name}_{date_str}_{interval}s"

        # Check if job already exists
        async with get_db_context() as db:
            existing = await job_crud.get_job_for_camera_date(
                db,
                camera_safe_name=camera_safe_name,
                target_date=target_date.date(),
                interval=interval,
            )
            if existing:
                logger.debug("Job already exists, skipping", extra={"title": title})
                return existing.status, None

            # Create job record
            job = await job_crud.create_job(
                db,
                title=title,
                camera_safe_name=camera_safe_name,
                camera_id=camera_id,
                target_date=target_date.date(),
                interval=interval,
                keep_images=keep_images,
            )
            job_id = job.job_id

        # Use JobProcessor for consistent processing (same as manual jobs)
        # But we need to run it synchronously within our scheduler context
        job_processor = get_job_processor()

        # Process the job directly (not in background since we're already async)
        await job_processor._process_job(job_id, date_str, camera_safe_name, interval)

        return await self._outcome(job_id)

    async def _create_historical_job_with_job(
        self,
        camera_safe_name: str,
        interval: int,
        target_date: datetime,
        keep_images: bool,
        *,
        camera_id: str = "",
    ) -> Outcome:
        """Create and run a historical job for one camera/day (scheduler source=historical).

        Fetches that day's frames from Protect's recordings and renders through the same
        JobProcessor the on-demand historical UI uses — so the result lands in the browser
        and jobs list identically to a live_daily run.
        """
        date_str = target_date.strftime("%Y-%m-%d")
        title = f"{camera_safe_name}_{date_str}_{interval}s_historical"

        day = target_date.date()
        # Whole day; the historical fetch clamps any too-recent timestamps (recording lag).
        # Business zone: `day` names a local calendar day (it is the date in the title
        # and the archive folder), so its bounds are that day's local midnight-to-23:59
        # expressed as UTC instants — not 00:00 UTC, which would be the wrong day.
        zone = display_zone()
        start_at = datetime.combine(day, dt_time(0, 0), tzinfo=zone).astimezone(UTC)
        end_at = datetime.combine(day, dt_time(23, 59), tzinfo=zone).astimezone(UTC)

        async with get_db_context() as db:
            existing = await job_crud.get_job_for_camera_date(
                db,
                camera_safe_name=camera_safe_name,
                target_date=day,
                interval=interval,
            )
            if existing:
                logger.debug("Job already exists, skipping", extra={"title": title})
                return existing.status, None

            job = await job_crud.create_job(
                db,
                title=title,
                camera_safe_name=camera_safe_name,
                camera_id=camera_id,
                target_date=day,
                interval=interval,
                keep_images=keep_images,
                job_type="historical",
                start_at=start_at,
                end_at=end_at,
                daily_window_start=dt_time(0, 0),
                daily_window_end=dt_time(23, 59),
            )
            job_id = job.job_id

        # Same processor path as live + on-demand historical; it dispatches on job_type.
        job_processor = get_job_processor()
        await job_processor._process_job(job_id, date_str, camera_safe_name, interval)

        return await self._outcome(job_id)

    async def create_timelapse_now(self, days_ago: int = 1) -> None:
        """
        Create time-lapses immediately for testing purposes.

        Args:
            days_ago: Number of days ago to create time-lapses for (default: 1)
        """
        # Display zone: target_date NAMES a day (it becomes the archive folder and the
        # timelapse title), so it is resolved against the local calendar.
        target_date = to_display(datetime.now(UTC)) - timedelta(days=days_ago)

        await self._create_timelapses_for_date(target_date)
