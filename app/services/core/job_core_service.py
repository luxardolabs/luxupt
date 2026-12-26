"""Job service for timelapse job management and processing."""

import asyncio
import logging
import os
import signal
import subprocess
from contextlib import nullcontext
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.crud import (
    activity_crud,
    job_crud,
    scheduler_settings_crud,
    timelapse_crud,
)
from app.db.database import get_db_context
from app.models.enum_model import (
    COMBINED_JOB_TYPES,
    HistoricalFailure,
    JobStatus,
    JobType,
)
from app.models.job_model import Job
from app.schemas.job_schema import JobRead
from app.services.core.historical_fetch_core_service import (
    HistoricalFetchCoreService,
    HistoricalJobCanceled,
    ProtectNotConfiguredError,
    fetch_windows,
)
from app.utils import async_fs, ffmpeg
from app.utils.error_text import shown_error
from app.utils.timezones import (
    business_day,
    display_zone,
    end_of_business_day,
    start_of_business_day,
)
from app.workers.timelapse_service import EncodingSettings, TimelapseService

logger = logging.getLogger(__name__)


class JobCoreService:
    """Service for timelapse job management."""

    def __init__(self, db: AsyncSession):
        """Initialize with database session."""
        self.db = db

    async def get_by_id(self, job_id: str) -> JobRead | None:
        """Get a job by its UUID."""
        job = await job_crud.get_by_job_id(self.db, job_id)
        return JobRead.model_validate(job) if job else None

    async def exists_for_camera_date(
        self,
        camera_safe_name: str,
        target_date: date,
        interval: int,
    ) -> JobRead | None:
        """Check if a job already exists for camera/date/interval."""
        job = await job_crud.get_job_for_camera_date(
            self.db,
            camera_safe_name=camera_safe_name,
            target_date=target_date,
            interval=interval,
        )
        return JobRead.model_validate(job) if job else None

    async def get_active_combined_job(
        self,
        *,
        camera_safe_name: str,
        interval: int,
        start_at: datetime,
        end_at_min: datetime,
        end_at_max: datetime,
        job_type: JobType = JobType.HISTORICAL_COMBINED,
    ) -> JobRead | None:
        """Find a pending/running combined job for camera/interval/range (fuzzy end bound)."""
        job = await job_crud.get_active_combined_job(
            self.db,
            camera_safe_name=camera_safe_name,
            interval=interval,
            start_at=start_at,
            end_at_min=end_at_min,
            end_at_max=end_at_max,
            job_type=job_type,
        )
        return JobRead.model_validate(job) if job else None

    async def create(
        self,
        *,
        title: str,
        camera_safe_name: str,
        target_date: date,
        interval: int,
        camera_id: str | None = None,
        keep_images: bool | None = None,
        job_type: str = "live_daily",
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        daily_window_start: time | None = None,
        daily_window_end: time | None = None,
    ) -> JobRead:
        """Create a new timelapse job.

        `keep_images` is recorded on the job, which keeps or deletes its source images by
        it; None records the scheduler's Keep Source Images setting.
        """
        if keep_images is None:
            settings = await scheduler_settings_crud.get_settings(self.db)
            keep_images = settings.keep_images
        job = await job_crud.create_job(
            self.db,
            title=title,
            camera_safe_name=camera_safe_name,
            target_date=target_date,
            interval=interval,
            camera_id=camera_id,
            keep_images=keep_images,
            job_type=job_type,
            start_at=start_at,
            end_at=end_at,
            daily_window_start=daily_window_start,
            daily_window_end=daily_window_end,
        )
        return JobRead.model_validate(job)

    async def get_active(self) -> list[JobRead]:
        """Get all active (pending or running) jobs."""
        return [JobRead.model_validate(j) for j in await job_crud.get_active(self.db)]

    async def get_pending(self) -> list[Job]:
        """Get all pending jobs."""
        return await job_crud.get_pending(self.db)

    async def get_running(self) -> list[Job]:
        """Get all running jobs."""
        return await job_crud.get_running(self.db)

    async def get_completed(
        self, limit: int = config.DEFAULT_PAGE_SIZE
    ) -> list[JobRead]:
        """Get recently completed jobs."""
        rows = await job_crud.get_completed(self.db, limit=limit)
        return [JobRead.model_validate(j) for j in rows]

    async def start_job(self, job_id: str) -> Job | None:
        """Mark a job as started."""
        return await job_crud.start_job(self.db, job_id)

    async def update_progress(
        self,
        job_id: str,
        *,
        progress: float,
        message: str | None = None,
    ) -> Job | None:
        """Update job progress."""
        return await job_crud.update_progress(
            self.db,
            job_id,
            progress=progress,
            message=message,
        )

    async def complete_job(
        self,
        job_id: str,
        *,
        output_file: str | None = None,
        result_details: dict[str, Any] | None = None,
        total_frames: int | None = None,
    ) -> Job | None:
        """Mark a job as completed."""
        return await job_crud.complete_job(
            self.db,
            job_id,
            output_file=output_file,
            result_details=result_details,
            total_frames=total_frames,
        )

    async def fail_job(self, job_id: str, *, error: str) -> Job | None:
        """Mark a job as failed."""
        return await job_crud.fail_job(self.db, job_id, error=error)

    async def cancel_job(self, job_id: str) -> JobRead | None:
        """Cancel a job and kill the FFmpeg process if running."""
        # First get the PID before canceling
        pid = await job_crud.get_pid(self.db, job_id)

        # Kill the FFmpeg process if it's running
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
                logger.info(
                    "Killed FFmpeg process", extra={"job_id": job_id, "pid": pid}
                )
            except ProcessLookupError:
                # Process already finished
                logger.debug(
                    "FFmpeg process already finished",
                    extra={"job_id": job_id, "pid": pid},
                )
            except PermissionError:
                logger.warning(
                    "Permission denied killing FFmpeg",
                    extra={"job_id": job_id, "pid": pid},
                )
            except Exception as e:
                logger.warning(
                    "Failed to kill FFmpeg process",
                    extra={
                        "job_id": job_id,
                        "pid": pid,
                        "error_type": type(e).__name__,
                    },
                    exc_info=True,
                )

        job = await job_crud.cancel_job(self.db, job_id)
        return JobRead.model_validate(job) if job else None

    async def delete_job(self, job_id: str) -> bool:
        """Delete a job by its UUID. Returns True if deleted."""
        job = await job_crud.get_by_job_id(self.db, job_id)
        if not job:
            return False
        await job_crud.delete(self.db, id=job.id)
        return True

    async def mark_stale_jobs_failed(self) -> int:
        """Mark all running/pending jobs as failed and kill their processes. Returns count."""
        # First, get all running jobs to kill their FFmpeg processes
        running_jobs = await job_crud.get_running_with_pids(self.db)
        for job in running_jobs:
            if job.pid:
                try:
                    os.kill(job.pid, signal.SIGTERM)
                    logger.info(
                        "Killed orphaned FFmpeg process",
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

        # Now mark all stale jobs as failed and clear PIDs
        return await job_crud.mark_stale_failed(
            self.db, error="Marked as stale by user"
        )

    async def get_summary(self) -> dict[str, Any]:
        """Get job summary statistics."""
        return await job_crud.get_summary(self.db)


async def get_job_service(db: AsyncSession) -> JobCoreService:
    """Factory function to create JobCoreService instance."""
    return JobCoreService(db)


# =============================================================================
# Job Processing (moved from web_state.py)
# =============================================================================


# Jobs that ended while the database could not be written (a full disk): job_id -> error. Their
# rows still say they are running.
_unrecorded_failures: dict[str, str] = {}


async def record_failures() -> None:
    """Record the failed jobs that could not be recorded when they ended."""
    for job_id, error in list(_unrecorded_failures.items()):
        await _fail(job_id, error)
        del _unrecorded_failures[job_id]


async def _fail(
    job_id: str, error: str, result_details: dict[str, Any] | None = None
) -> None:
    """End a job as failed, in the activity log too, unless it has ended already."""
    async with get_db_context() as db:
        job = await job_crud.fail_job(
            db, job_id, error=error, result_details=result_details
        )
        if job:
            await activity_crud.log_timelapse_failed(
                db,
                camera_safe_name=job.camera_safe_name,
                target_date=JobRead.model_validate(job).days,
                interval=job.interval,
                error_message=error,
            )


def _is_whole_day(day: date, windows: list[tuple[datetime, datetime]] | None) -> bool:
    """Whether a job's fetch windows (None: it fetches nothing) cover the day to its last minute."""
    return windows is None or any(
        start <= start_of_business_day(day)
        and end >= end_of_business_day(day) - timedelta(minutes=1)
        for start, end in windows
    )


class JobProcessor:
    """Handles background job processing for timelapse creation."""

    def __init__(self) -> None:
        self._current_job_id: str | None = None
        # Semaphore to limit concurrent jobs (set from database on first job)
        self._concurrent_limit: int | None = None
        self._semaphore: asyncio.Semaphore | None = None
        # Lock to prevent race conditions when initializing the semaphore
        self._semaphore_init_lock = asyncio.Lock()
        # Strong refs to in-flight background jobs. The event loop only holds a WEAK
        # reference to a task, so a create_task() whose result is discarded can be
        # garbage-collected mid-flight and the job vanishes silently (ruff RUF006).
        self._jobs_in_flight: set[asyncio.Task[None]] = set()

        # One per day video being made; an entry goes when no job holds it
        self._video_locks: WeakValueDictionary[tuple[str, int, str], asyncio.Lock] = (
            WeakValueDictionary()
        )

    async def _ensure_semaphore(self, concurrent_jobs: int) -> asyncio.Semaphore:
        """Ensure semaphore exists with proper concurrency limit. Thread-safe.

        Creates a new semaphore if the concurrent_jobs setting changes.
        Running jobs hold the old semaphore and will finish normally;
        new jobs will use the updated semaphore.
        """
        # Fast path: semaphore exists and value unchanged
        if self._semaphore is not None and self._concurrent_limit == concurrent_jobs:
            return self._semaphore

        # Need to create or recreate semaphore
        async with self._semaphore_init_lock:
            # Double-check after acquiring lock
            if self._semaphore is None or self._concurrent_limit != concurrent_jobs:
                if (
                    self._concurrent_limit is not None
                    and self._concurrent_limit != concurrent_jobs
                ):
                    logger.info(
                        "Updating job processor concurrent limit",
                        extra={"old": self._concurrent_limit, "new": concurrent_jobs},
                    )
                else:
                    logger.info(
                        "Set job processor concurrent limit",
                        extra={"concurrent_jobs": concurrent_jobs},
                    )
                self._concurrent_limit = concurrent_jobs
                self._semaphore = asyncio.Semaphore(concurrent_jobs)
            return self._semaphore

    def _video_lock(self, camera: str, interval: int, date_str: str) -> asyncio.Lock:
        """The lock of one day's video, held by the job that is making it."""
        return self._video_locks.setdefault(
            (camera, interval, date_str), asyncio.Lock()
        )

    def start_job(
        self,
        job_id: str,
        date_str: str,
        camera: str,
        interval: int,
    ) -> None:
        """Queue a job for processing in the background (respects concurrency limit)."""
        task = asyncio.create_task(
            self._process_job(job_id, date_str, camera, interval)
        )
        self._jobs_in_flight.add(task)
        task.add_done_callback(self._jobs_in_flight.discard)

    async def update_job_progress(
        self,
        job_id: str,
        progress: float,
        message: str,
        current_image: str | None = None,
    ) -> None:
        """Update job progress in the database.

        Called every PROGRESS_UPDATE_INTERVAL seconds per job (default 15s).
        Writes are awaited directly (not fire-and-forget) so they never pile up
        or exhaust the connection pool.

        Progress only — it does NOT carry status. It used to accept one, computed by the
        caller and then dropped on the floor here, which read like a status report and was
        not one. The job's status is owned by start_job / complete_job / fail_job.
        """
        try:
            async with get_db_context() as db:
                await job_crud.update_progress(
                    db,
                    job_id,
                    progress=progress,
                    message=message,
                    current_image=current_image,
                )
                await db.commit()
        except Exception as e:
            logger.warning(
                "Failed to update job progress",
                extra={"job_id": job_id, "error_type": type(e).__name__},
                exc_info=True,
            )

    async def _process_job(
        self,
        job_id: str,
        date_str: str,
        camera: str,
        interval: int,
    ) -> None:
        """Process a timelapse job with progress tracking (waits for semaphore).

        The job keeps or deletes its source images as its row's keep_images says.

        Dispatches on Job.job_type:
          - "live_daily" (default): assemble MP4 from existing JPEGs in the image tree
          - "historical": fetch JPEGs from Protect via uiprotect-style recording-snapshot,
            write them into the same image tree, then run the live_daily assembly step.
          - "historical_combined": the same over several days, assembled into one MP4
          - "combined_existing": one MP4 of several days, from the JPEGs in the image tree
        """
        # Get settings and ensure semaphore exists (thread-safe)
        async with get_db_context(read_only=True) as db:
            scheduler_settings = await scheduler_settings_crud.get_settings(db)
            job_obj = await job_crud.get_by_job_id(db, job_id)
        semaphore = await self._ensure_semaphore(scheduler_settings.concurrent_jobs)

        if job_obj is None:
            logger.error("Job not found in DB", extra={"job_id": job_id})
            return

        # Wait for semaphore - job stays pending until we acquire it
        async with semaphore:
            try:
                # Now mark job as running
                async with get_db_context() as db:
                    started = await job_crud.start_job(db, job_id)
                    if started:
                        await activity_crud.log_timelapse_started(
                            db,
                            camera_safe_name=started.camera_safe_name,
                            target_date=JobRead.model_validate(started).days,
                            interval=started.interval,
                        )
                    await db.commit()
                if started is None:
                    logger.info(
                        "Job was cancelled before its turn", extra={"job_id": job_id}
                    )
                    return

                # Create timelapse service instance
                timelapse_service = TimelapseService()
                timelapse_service.set_progress_callback(self, job_id)
                # A calendar day, parsed as one: strptime would build a naive
                # midnight instant whose zone is whatever the process happens to
                # be in. This day is the archive folder and the title.
                day = date.fromisoformat(date_str)
                keep_images = job_obj.keep_images

                # HISTORICAL (single-day or combined-range): pull frames from Protect
                # first, then fall through to assembly. The assembly branch picks the
                # right method based on job_type further down. A day whose video stays is not
                # fetched for images that no video would use and nothing would delete.
                if job_obj.job_type == JobType.HISTORICAL_COMBINED or (
                    job_obj.job_type == JobType.HISTORICAL
                    and (
                        keep_images
                        or scheduler_settings.recreate_existing
                        or not await timelapse_service.has_day_video(
                            camera, day, interval
                        )
                    )
                ):
                    try:
                        result = await HistoricalFetchCoreService().run_historical_job(
                            job_id
                        )
                    except HistoricalJobCanceled:
                        logger.info("Historical job canceled", extra={"job_id": job_id})
                        return
                    if result.protect_failed or result.frames_succeeded == 0:
                        # The images fetched so far stay for the next try
                        why = (
                            HistoricalFailure.PROTECT_FAILED
                            if result.protect_failed
                            else HistoricalFailure.NO_RECORDING
                        )
                        await _fail(
                            job_id,
                            f"Fetched {result.frames_succeeded}/{result.frames_attempted} "
                            f"frames from Protect ({result.errors} errors)",
                            {"reason": why},
                        )
                        return

                # Load encoding settings from database
                encoding_settings = EncodingSettings.from_scheduler_settings(
                    scheduler_settings
                )

                if keep_images and not scheduler_settings.keep_images:
                    await self.update_job_progress(
                        job_id,
                        5,
                        "Keeping images for this job (job override)",
                    )

                date_obj = datetime.combine(day, time(0, 0), tzinfo=display_zone())
                # A historical job deletes only the frames inside the windows it fetched.
                delete_windows = (
                    fetch_windows(
                        start_at=job_obj.start_at,
                        end_at=job_obj.end_at,
                        daily_start=job_obj.daily_window_start,
                        daily_end=job_obj.daily_window_end,
                    )
                    if job_obj.job_type != JobType.COMBINED_EXISTING
                    and job_obj.start_at
                    and job_obj.end_at
                    else None
                )

                # Two jobs for one day's video share its files: a cancelled job that is still ending
                # must be gone before the job that replaces it encodes. A combined video's files
                # carry its job's id, so it waits for none.
                async with (
                    nullcontext()
                    if job_obj.job_type in COMBINED_JOB_TYPES
                    else self._video_lock(camera, interval, date_str)
                ):
                    async with get_db_context(read_only=True) as db:
                        current = await job_crud.get_by_job_id(db, job_id)
                    if current is None or current.status != JobStatus.RUNNING:
                        logger.info(
                            "Job ended before its encode", extra={"job_id": job_id}
                        )
                        return

                    if job_obj.job_type in COMBINED_JOB_TYPES:
                        # Multi-day combined assembly — globs across the date range
                        success = (
                            await timelapse_service.create_combined_timelapse_for_range(
                                camera,
                                interval,
                                start_date=business_day(job_obj.start_at)
                                if job_obj.start_at
                                else date_obj.date(),
                                end_date=business_day(job_obj.end_at)
                                if job_obj.end_at
                                else date_obj.date(),
                                keep_images=keep_images,
                                encoding_settings=encoding_settings,
                                job_id=job_id,
                                delete_windows=delete_windows,
                            )
                        )
                    else:
                        success = await timelapse_service._create_timelapse_for_camera_interval(
                            camera,
                            interval,
                            date_obj,
                            keep_images=keep_images,
                            encoding_settings=encoding_settings,
                            recreate_existing=scheduler_settings.recreate_existing,
                            delete_windows=delete_windows,
                            keep_longer_video=not _is_whole_day(day, delete_windows),
                        )

                    if not success:
                        await _fail(
                            job_id,
                            "There are no images to make a video of"
                            if success is None
                            else "Timelapse creation failed",
                        )
                    elif await self._finalize_successful_job(
                        job_id, camera, date_obj, interval, timelapse_service
                    ):
                        await timelapse_service.delete_spent_images(
                            (lambda day: self._video_lock(camera, interval, str(day)))
                            if job_obj.job_type in COMBINED_JOB_TYPES
                            else None
                        )

            except Exception as e:
                error_msg = shown_error(e)
                details = (
                    {"reason": HistoricalFailure.PROTECT_FAILED}
                    if isinstance(e, ProtectNotConfiguredError)
                    else None
                )
                logger.exception(
                    "Job failed",
                    extra={"job_id": job_id, "error_type": type(e).__name__},
                )
                try:
                    await _fail(job_id, error_msg, details)
                except Exception as db_err:
                    _unrecorded_failures[job_id] = error_msg
                    logger.exception(
                        "Could not record the job as failed; recording it before the next nightly run",
                        extra={"job_id": job_id, "error_type": type(db_err).__name__},
                    )

    async def _finalize_successful_job(
        self,
        job_id: str,
        camera_safe_name: str,
        date_obj: datetime,
        interval: int,
        timelapse_service: TimelapseService,
    ) -> bool:
        """Finalize a successful job - probe metadata, generate thumbnail, save to DB.

        False when the video turned out to be corrupt, and the job failed, or when the job was
        cancelled first. Its source images are then kept.

        Filename layout depends on job_type:
          live_daily / historical:   {camera_safe_name}_{YYYYMMDD}_{interval}s.mp4
          either combined type:      {camera_safe_name}_{YYYYMMDD}_to_{YYYYMMDD}_{interval}s.mp4
        """
        # Pull the job upfront so we can branch on job_type
        async with get_db_context(read_only=True) as db:
            job = await job_crud.get_by_job_id(db, job_id)

        if (
            job is not None
            and job.job_type in COMBINED_JOB_TYPES
            and job.start_at
            and job.end_at
        ):
            start_d = business_day(job.start_at)
            end_d = business_day(job.end_at)
            year = f"{start_d.year:04d}"
            month = f"{start_d.month:02d}"
            # Include job_id prefix so concurrent jobs with the same range produce different files
            job_short = job.job_id[:8] if job.job_id else "x"
            output_filename = f"{camera_safe_name}_{start_d.strftime('%Y%m%d')}_to_{end_d.strftime('%Y%m%d')}_{interval}s_{job_short}.mp4"
        else:
            year = f"{date_obj.year:04d}"
            month = f"{date_obj.month:02d}"
            output_filename = (
                f"{camera_safe_name}_{year}{month}{date_obj.day:02d}_{interval}s.mp4"
            )
        output_path = (
            config.VIDEO_OUTPUT_PATH
            / year
            / month
            / camera_safe_name
            / f"{interval}s"
            / output_filename
        )

        checked_path = timelapse_service.video_to_check(output_path)
        encoded = checked_path != output_path
        # Single async check for existence + size (one thread dispatch instead of 5+ blocking calls)
        output_exists, file_size_raw = await async_fs.file_exists_and_size(
            str(checked_path)
        )
        file_size = file_size_raw if output_exists else None

        # Load encoding settings from database
        async with get_db_context(read_only=True) as db:
            scheduler_settings = await scheduler_settings_crud.get_settings(db)
            frame_rate = scheduler_settings.frame_rate
            probe_timeout = (
                scheduler_settings.ffmpeg_timeout
            )  # Use main timeout for probe too

        # Probe video metadata
        duration_seconds = 0.0
        frame_count = 0
        resolution = None

        if output_exists:
            # Get video metadata
            (
                duration_seconds,
                resolution,
                frame_count,
            ) = await ffmpeg.probe_video_metadata(
                checked_path, frame_rate, probe_timeout
            )

            # Decode-validation: ffprobe only reads container headers. To catch corrupted
            # encoded streams (e.g. from a concurrent write collision), actually decode
            # the file to null and look for errors on stderr.
            decode_ok = await self._validate_decodable(checked_path, probe_timeout)
            if not decode_ok:
                logger.error(
                    "Output file failed decode validation; failing job",
                    extra={"job_id": job_id, "output": str(checked_path)},
                )
                # Delete a corrupt new encode. A video that was already there stays with its
                # record: a slow disk fails this check too. Best-effort: a failure here must not
                # mask the decode failure being reported, but it is logged -- a leftover corrupt
                # file is worth knowing about.
                try:
                    await timelapse_service.discard()
                except OSError as unlink_error:
                    logger.warning(
                        "Could not delete corrupt output file",
                        extra={
                            "output": str(checked_path),
                            "error_type": type(unlink_error).__name__,
                        },
                        exc_info=True,
                    )
                await _fail(
                    job_id,
                    "Output file is corrupted (decode validation failed). The file has been deleted."
                    if encoded
                    else "The day's existing video could not be read to its end. It was left as it is.",
                )
                return False

            await timelapse_service.make_thumbnail(
                output_path, duration_seconds, probe_timeout
            )

        missing_images = timelapse_service.note_missing_images(frame_count)
        if missing_images:
            logger.warning(
                "The video lacks some of its images",
                extra={"job_id": job_id, "frames": frame_count},
            )

        # The job, the video's final name and its record change together: completing the job takes
        # the write lock, so a cancel lands before all of it or finds the job completed. Nothing the
        # job still has to make comes after it, since a completed job is never run again.
        async with get_db_context() as db:
            job = await job_crud.complete_job(
                db,
                job_id,
                output_file=str(output_path) if output_exists else None,
                total_frames=frame_count if frame_count > 0 else None,
                message=missing_images,
            )
            if job is None:
                await timelapse_service.discard()
                logger.info(
                    "Job was cancelled before its video was published",
                    extra={"job_id": job_id},
                )
                return False
            await activity_crud.log_timelapse_completed(
                db,
                camera_safe_name=camera_safe_name,
                target_date=JobRead.model_validate(job).days,
                interval=interval,
                output_file=job.output_file,
            )
            thumbnail_path = await timelapse_service.publish()

            if job.job_type not in COMBINED_JOB_TYPES:
                if not encoded and await timelapse_crud.has_day_video(
                    db,
                    camera_safe_name=camera_safe_name,
                    day=date_obj.date(),
                    interval=interval,
                ):
                    # The video there was is kept, and so is its record
                    return True
                if not encoded and not await async_fs.path_exists(output_path):
                    raise RuntimeError(
                        "The day's video was deleted while the job was checking it"
                    )
                await timelapse_crud.delete_day_video(
                    db,
                    camera_safe_name=camera_safe_name,
                    day=date_obj.date(),
                    interval=interval,
                )
            await timelapse_crud.create_from_dict(
                db,
                data={
                    "camera_id": job.camera_id or "",
                    "camera_safe_name": camera_safe_name,
                    "timelapse_date": date_obj.date(),
                    # For combined-range jobs, record the last day too so the browser
                    # can render the date span instead of pinning it to start_date.
                    "end_date": (
                        business_day(job.end_at)
                        if job.job_type in COMBINED_JOB_TYPES and job.end_at
                        else None
                    ),
                    "interval": interval,
                    "frame_count": frame_count,
                    "frame_rate": frame_rate,
                    "duration_seconds": duration_seconds,
                    "file_path": str(output_path) if output_exists else None,
                    "file_name": output_filename,
                    "file_size": file_size,
                    "resolution": resolution,
                    "thumbnail_path": thumbnail_path,
                    "status": "completed",
                    "completed_at": datetime.now(UTC),
                },
            )
            await db.commit()

        logger.info(
            "Created timelapse record",
            extra={
                "camera": camera_safe_name,
                "date": date_obj.isoformat(),
                "interval": interval,
            },
        )
        return True

    async def _validate_decodable(self, output_path: Path, timeout: int) -> bool:
        """Decode the file to null and check that ffmpeg doesn't report decoding errors.

        ffprobe only reads container headers, so it can report valid metadata
        for files whose encoded streams are garbled (e.g. from a concurrent
        write collision). This method actually decodes every packet and watches
        stderr for the telltale signatures (`Invalid NAL unit size`,
        `Error submitting packet to decoder`, etc.). Slow on long files but
        cheap enough for our typical 10-100MB outputs.
        """

        def run() -> tuple[int, str]:
            try:
                proc = subprocess.run(
                    [
                        "ffmpeg",
                        "-v",
                        "error",
                        "-i",
                        str(output_path),
                        "-f",
                        "null",
                        "-",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
                return proc.returncode, (proc.stderr or "")
            except subprocess.TimeoutExpired:
                return 1, "decode validation timed out"
            except Exception as e:
                logger.exception("Decode validation crashed")
                return 1, f"decode validation crashed: {e!r}"

        rc, stderr = await asyncio.to_thread(run)
        if rc != 0 or stderr.strip():
            logger.warning(
                "Decode validation failed",
                extra={
                    "output": str(output_path),
                    "rc": rc,
                    "stderr_head": stderr[:400],
                },
            )
            return False
        return True


# Global job processor instance
_job_processor: JobProcessor | None = None


def get_job_processor() -> JobProcessor:
    """Get or create the global job processor."""
    global _job_processor
    if _job_processor is None:
        _job_processor = JobProcessor()
    return _job_processor
