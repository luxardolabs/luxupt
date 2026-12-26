"""CRUD operations for Job model."""

from collections.abc import Collection
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.crud.base_crud import CRUDBase
from app.models.enum_model import COMBINED_JOB_TYPES, JobStatus, JobType
from app.models.job_model import Job
from app.schemas.job_schema import JobCreate, JobUpdate
from app.utils.timezones import end_of_business_day, start_of_business_day


class CRUDJob(CRUDBase[Job, JobCreate, JobUpdate]):
    """CRUD operations for Job model."""

    async def get_by_job_id(self, db: AsyncSession, job_id: str) -> Job | None:
        """Get a job by its UUID."""
        result = await db.execute(select(Job).where(Job.job_id == job_id))
        return result.scalar_one_or_none()

    async def get_active(self, db: AsyncSession) -> list[Job]:
        """Get all active (pending or running) jobs."""
        result = await db.execute(
            select(Job)
            .where(
                or_(Job.status == JobStatus.PENDING, Job.status == JobStatus.RUNNING)
            )
            .order_by(Job.created_at.asc())
        )
        return list(result.scalars().all())

    async def count_active_before(self, db: AsyncSession, *, before: date) -> int:
        """How many waiting or running jobs are for a day earlier than `before`."""
        result = await db.execute(
            select(func.count())
            .select_from(Job)
            .where(
                Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
                Job.target_date < before,
            )
        )
        return result.scalar() or 0

    async def get_pending(self, db: AsyncSession) -> list[Job]:
        """Get all pending jobs."""
        # unbounded-reads: the jobs still waiting: they leave this state as they are made (added 2026-12-26)
        result = await db.execute(
            select(Job)
            .where(Job.status == JobStatus.PENDING)
            .order_by(Job.created_at.asc())
        )
        return list(result.scalars().all())

    async def get_running(self, db: AsyncSession) -> list[Job]:
        """Get all running jobs."""
        # unbounded-reads: the jobs being made now: the concurrent-jobs setting starts them, so a few (added 2026-12-26)
        result = await db.execute(
            select(Job)
            .where(Job.status == JobStatus.RUNNING)
            .order_by(Job.started_at.asc())
        )
        return list(result.scalars().all())

    async def get_running_with_pids(self, db: AsyncSession) -> list[Job]:
        """Get all running jobs that have PIDs (for process cleanup)."""
        result = await db.execute(
            select(Job).where(Job.status == JobStatus.RUNNING, Job.pid.isnot(None))
        )
        return list(result.scalars().all())

    async def mark_stale_failed(
        self, db: AsyncSession, error: str, *, but_not: Collection[str] = ()
    ) -> list[Job]:
        """Mark all running/pending jobs, `but_not` these, as failed and clear PIDs. Returns them."""
        result = await db.execute(
            update(Job)
            .where(
                Job.status.in_([JobStatus.RUNNING, JobStatus.PENDING]),
                Job.job_id.not_in(but_not),
            )
            .values(
                status=JobStatus.FAILED,
                error=error,
                pid=None,
                completed_at=datetime.now(UTC),
            )
            .returning(Job)
        )
        return list(result.scalars())

    async def get_completed(
        self,
        db: AsyncSession,
        *,
        limit: int = config.DEFAULT_PAGE_SIZE,
    ) -> list[Job]:
        """Get recently completed jobs."""
        result = await db.execute(
            select(Job)
            .where(
                or_(Job.status == JobStatus.COMPLETED, Job.status == JobStatus.FAILED)
            )
            .order_by(Job.completed_at.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def create_job(
        self,
        db: AsyncSession,
        *,
        title: str,
        camera_safe_name: str,
        target_date: date,
        interval: int,
        camera_id: str | None = None,
        keep_images: bool = True,
        job_type: str = "live_daily",
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        daily_window_start: time | None = None,
        daily_window_end: time | None = None,
        total_frames: int = 0,
    ) -> Job:
        """Create a new timelapse job.

        For historical jobs, pass job_type='historical' plus start_at/end_at
        (required) and optional daily_window_start/end.
        """
        job = Job(
            title=title,
            camera_safe_name=camera_safe_name,
            camera_id=camera_id,
            target_date=target_date,
            interval=interval,
            keep_images=keep_images,
            job_type=job_type,
            start_at=start_at,
            end_at=end_at,
            daily_window_start=daily_window_start,
            daily_window_end=daily_window_end,
            total_frames=total_frames,
            status=JobStatus.PENDING,
            progress=0.0,
            created_at=datetime.now(UTC),
        )
        db.add(job)
        await db.flush()
        await db.refresh(job)
        return job

    async def start_job(self, db: AsyncSession, job_id: str) -> Job | None:
        """Mark a waiting job as started; None when it was cancelled or deleted meanwhile."""
        result = await db.execute(
            update(Job)
            .where(Job.job_id == job_id, Job.status == JobStatus.PENDING)
            .values(
                status=JobStatus.RUNNING,
                started_at=datetime.now(UTC),
                message="Processing...",
            )
            .returning(Job)
        )
        return result.scalar_one_or_none()

    async def update_progress(
        self,
        db: AsyncSession,
        job_id: str,
        *,
        progress: float,
        message: str | None = None,
        current_frame: int | None = None,
        total_frames: int | None = None,
        current_image: str | None = None,
    ) -> Job | None:
        """Update job progress."""
        job = await self.get_by_job_id(db, job_id)
        if not job:
            return None

        job.progress = min(progress, 100.0)
        if message:
            job.message = message
        if current_frame is not None:
            job.current_frame = current_frame
        if total_frames is not None:
            job.total_frames = total_frames
        if current_image is not None:
            job.current_image = current_image

        db.add(job)
        await db.flush()
        await db.refresh(job)
        return job

    async def complete_job(
        self,
        db: AsyncSession,
        job_id: str,
        *,
        output_file: str | None = None,
        result_details: dict[str, Any] | None = None,
        total_frames: int | None = None,
        message: str | None = None,
    ) -> Job | None:
        """Mark a waiting or running job as completed; one that has ended stays as it ended.

        None when it had ended (a cancel the user was told of) or is gone.
        """
        result = await db.execute(
            update(Job)
            .where(
                Job.job_id == job_id,
                Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
            )
            .values(
                status=JobStatus.COMPLETED,
                progress=100.0,
                completed_at=datetime.now(UTC),
                message=message or "Completed",
                pid=None,
                output_file=output_file,
                result_details=result_details,
                total_frames=func.coalesce(total_frames, Job.total_frames),
            )
            .returning(Job)
        )
        return result.scalar_one_or_none()

    async def fail_job(
        self,
        db: AsyncSession,
        job_id: str,
        *,
        error: str,
        result_details: dict[str, Any] | None = None,
    ) -> Job | None:
        """Mark a waiting or running job as failed; one that has ended stays as it ended."""
        result = await db.execute(
            update(Job)
            .where(
                Job.job_id == job_id,
                Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
            )
            .values(
                status=JobStatus.FAILED,
                completed_at=datetime.now(UTC),
                pid=None,
                error=error,
                result_details=result_details,
                # A message that already explains the failure is kept
                message=case(
                    (
                        or_(
                            func.coalesce(Job.message, "") == "",
                            Job.message.startswith("Encoding:"),
                            Job.message == "Processing...",
                        ),
                        error,
                    ),
                    else_=Job.message,
                ),
            )
            .returning(Job)
        )
        return result.scalar_one_or_none()

    async def cancel_job(self, db: AsyncSession, job_id: str) -> Job | None:
        """Cancel a pending or running job.

        The status check and the write are one statement, so a cancel racing the
        worker's completion (or a second cancel) cannot both win: the loser
        matches no row and gets None.
        """
        result = await db.execute(
            update(Job)
            .where(
                Job.job_id == job_id,
                Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
            )
            .values(
                status=JobStatus.CANCELLED,
                completed_at=datetime.now(UTC),
                message="Cancelled",
                pid=None,  # Clear PID on cancel
            )
            .returning(Job)
        )
        return result.scalar_one_or_none()

    async def update_pid(self, db: AsyncSession, job_id: str, pid: int) -> Job | None:
        """Store the FFmpeg process ID for a running job."""
        job = await self.get_by_job_id(db, job_id)
        if not job:
            return None

        job.pid = pid
        db.add(job)
        await db.flush()
        await db.refresh(job)
        return job

    async def clear_pid(self, db: AsyncSession, job_id: str) -> Job | None:
        """Clear the PID when job completes or fails."""
        job = await self.get_by_job_id(db, job_id)
        if not job:
            return None

        job.pid = None
        db.add(job)
        await db.flush()
        await db.refresh(job)
        return job

    async def get_pid(self, db: AsyncSession, job_id: str) -> int | None:
        """Get the PID for a job (for killing the process)."""
        job = await self.get_by_job_id(db, job_id)
        return job.pid if job else None

    async def get_job_for_camera_date(
        self,
        db: AsyncSession,
        *,
        camera_safe_name: str,
        target_date: date,
        interval: int,
    ) -> Job | None:
        """The waiting or running job for a camera and interval's own video of a day, if any."""
        result = await db.execute(
            select(Job).where(
                Job.camera_safe_name == camera_safe_name,
                Job.target_date == target_date,
                Job.interval == interval,
                Job.job_type.not_in(COMBINED_JOB_TYPES),
                or_(Job.status == JobStatus.PENDING, Job.status == JobStatus.RUNNING),
            )
        )
        return result.scalar_one_or_none()

    async def completed_since(
        self, db: AsyncSession, *, target_date: date, since: datetime
    ) -> set[tuple[str, int]]:
        """The (camera, interval) pairs of a day whose whole-day video has completed since `since`.

        A combined video, or one of a few hours of the day, does not stand for the day's.
        """
        day_end = end_of_business_day(target_date) - timedelta(minutes=1)
        whole_day = and_(
            Job.job_type == JobType.HISTORICAL,
            Job.start_at <= start_of_business_day(target_date),
            Job.end_at >= day_end,
            func.coalesce(Job.daily_window_start, time(0, 0)) == time(0, 0),
            func.coalesce(Job.daily_window_end, time(23, 59)) >= time(23, 59),
        )
        result = await db.execute(
            select(Job.camera_safe_name, Job.interval).where(
                Job.target_date == target_date,
                Job.status == JobStatus.COMPLETED,
                Job.completed_at >= since,
                or_(Job.job_type == JobType.LIVE_DAILY, whole_day),
            )
        )
        return {(row.camera_safe_name, row.interval) for row in result}

    async def get_active_combined_job(
        self,
        db: AsyncSession,
        *,
        camera_safe_name: str,
        interval: int,
        start_at: datetime,
        end_at_min: datetime,
        end_at_max: datetime,
        job_type: JobType = JobType.HISTORICAL_COMBINED,
    ) -> Job | None:
        """Find a pending/running combined job for camera/interval/range (fuzzy end bound)."""
        result = await db.execute(
            select(Job).where(
                Job.camera_safe_name == camera_safe_name,
                Job.interval == interval,
                Job.job_type == job_type,
                Job.start_at == start_at,
                Job.end_at >= end_at_min,
                Job.end_at <= end_at_max,
                Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
            )
        )
        return result.scalar_one_or_none()

    async def get_summary(self, db: AsyncSession) -> dict[str, Any]:
        """Get job summary statistics."""
        active = await self.get_active(db)
        pending = [j for j in active if j.status == JobStatus.PENDING]
        running = [j for j in active if j.status == JobStatus.RUNNING]

        completed_result = await db.execute(
            select(func.count())
            .select_from(Job)
            .where(Job.status == JobStatus.COMPLETED)
        )
        completed_count = completed_result.scalar() or 0

        failed_result = await db.execute(
            select(func.count()).select_from(Job).where(Job.status == JobStatus.FAILED)
        )
        failed_count = failed_result.scalar() or 0

        return {
            "active_jobs": len(active),
            "pending_jobs": len(pending),
            "running_jobs": len(running),
            "completed_jobs": completed_count,
            "failed_jobs": failed_count,
        }


job_crud = CRUDJob(Job)
