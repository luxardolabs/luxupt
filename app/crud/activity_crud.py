"""CRUD operations for Activity model."""

from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.crud.base_crud import CRUDBase
from app.db.dml import execute_rowcount
from app.models.activity_model import Activity
from app.models.enum_model import ActivityType
from app.schemas.activity_schema import ActivityCreate, ActivitySummary


class ActivityUpdate(BaseModel):
    """Placeholder for activity updates (rarely needed)."""


class CRUDActivity(CRUDBase[Activity, ActivityCreate, ActivityUpdate]):
    """CRUD operations for Activity model."""

    async def get_recent(
        self,
        db: AsyncSession,
        *,
        limit: int = config.DEFAULT_PAGE_SIZE,
        skip: int = 0,
        activity_types: list[str] | None = None,
        camera_id: str | None = None,
        since: datetime | None = None,
    ) -> list[Activity]:
        """Get recent activities filtered by any of activity_types (paginated)."""
        query = select(Activity)
        if activity_types:
            query = query.where(Activity.activity_type.in_(activity_types))
        if camera_id:
            query = query.where(Activity.camera_id == camera_id)
        if since:
            query = query.where(Activity.timestamp >= since)
        query = query.order_by(Activity.timestamp.desc()).offset(skip).limit(limit)
        result = await db.execute(query)
        return list(result.scalars().all())

    async def count_by_filters(
        self,
        db: AsyncSession,
        *,
        activity_types: list[str] | None = None,
        camera_id: str | None = None,
        since: datetime | None = None,
    ) -> int:
        """Total activities matching the filters (for pagination)."""
        query = select(func.count()).select_from(Activity)
        if activity_types:
            query = query.where(Activity.activity_type.in_(activity_types))
        if camera_id:
            query = query.where(Activity.camera_id == camera_id)
        if since:
            query = query.where(Activity.timestamp >= since)
        return (await db.execute(query)).scalar() or 0

    async def log(
        self,
        db: AsyncSession,
        *,
        activity_type: str,
        message: str,
        camera_id: str | None = None,
        camera_safe_name: str | None = None,
        interval: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> Activity:
        """Log a new activity event."""
        activity = Activity(
            timestamp=datetime.now(UTC),
            activity_type=activity_type,
            message=message,
            camera_id=camera_id,
            camera_safe_name=camera_safe_name,
            interval=interval,
            details=details,
        )
        db.add(activity)
        await db.flush()
        await db.refresh(activity)
        return activity

    async def log_capture_success(
        self,
        db: AsyncSession,
        *,
        camera_id: str,
        camera_safe_name: str,
        interval: int,
        file_path: str | None = None,
    ) -> Activity:
        """Log a successful capture."""
        return await self.log(
            db,
            activity_type=ActivityType.CAPTURE_SUCCESS,
            message=f"Captured image from {camera_safe_name}",
            camera_id=camera_id,
            camera_safe_name=camera_safe_name,
            interval=interval,
            details={"file_path": file_path} if file_path else None,
        )

    async def log_capture_failed(
        self,
        db: AsyncSession,
        *,
        camera_id: str,
        camera_safe_name: str,
        interval: int,
        error_message: str,
    ) -> Activity:
        """Log a failed capture."""
        return await self.log(
            db,
            activity_type=ActivityType.CAPTURE_FAILED,
            message=f"Failed to capture from {camera_safe_name}: {error_message}",
            camera_id=camera_id,
            camera_safe_name=camera_safe_name,
            interval=interval,
            details={"error": error_message},
        )

    async def log_timelapse_started(
        self,
        db: AsyncSession,
        *,
        camera_safe_name: str,
        target_date: str,
        interval: int,
    ) -> Activity:
        """Log timelapse creation started."""
        return await self.log(
            db,
            activity_type=ActivityType.TIMELAPSE_STARTED,
            message=f"Started timelapse for {camera_safe_name} on {target_date}",
            camera_safe_name=camera_safe_name,
            interval=interval,
            details={"date": target_date},
        )

    async def log_timelapse_completed(
        self,
        db: AsyncSession,
        *,
        camera_safe_name: str,
        target_date: str,
        interval: int,
        output_file: str | None = None,
    ) -> Activity:
        """Log timelapse creation completed."""
        return await self.log(
            db,
            activity_type=ActivityType.TIMELAPSE_COMPLETED,
            message=f"Completed timelapse for {camera_safe_name} on {target_date}",
            camera_safe_name=camera_safe_name,
            interval=interval,
            details={"date": target_date, "output_file": output_file},
        )

    async def log_timelapse_failed(
        self,
        db: AsyncSession,
        *,
        camera_safe_name: str,
        target_date: str,
        interval: int,
        error: str,
    ) -> Activity:
        """Log timelapse creation failed."""
        return await self.log(
            db,
            activity_type=ActivityType.TIMELAPSE_FAILED,
            message=f"Failed timelapse for {camera_safe_name}: {error}",
            camera_safe_name=camera_safe_name,
            interval=interval,
            details={"date": target_date, "error": error},
        )

    async def get_summary(
        self,
        db: AsyncSession,
        *,
        hours: int = 24,
    ) -> ActivitySummary:
        """Get activity summary for the last N hours: one count per type, off the index."""
        since = datetime.now(UTC) - timedelta(hours=hours)
        # unbounded-reads: a COUNT per activity type: one row per type (added 2026-12-26)
        result = await db.execute(
            select(Activity.activity_type, func.count())
            # Naming every type lets the (type, timestamp) index seek each one's window.
            .where(
                Activity.activity_type.in_(list(ActivityType)),
                Activity.timestamp >= since,
            )
            .group_by(Activity.activity_type)
        )
        counts: dict[ActivityType, int] = {row[0]: row[1] for row in result}

        return ActivitySummary(
            total_events=sum(counts.values()),
            capture_success_count=counts.get(ActivityType.CAPTURE_SUCCESS, 0),
            capture_failed_count=counts.get(ActivityType.CAPTURE_FAILED, 0),
            timelapse_started_count=counts.get(ActivityType.TIMELAPSE_STARTED, 0),
            timelapse_completed_count=counts.get(ActivityType.TIMELAPSE_COMPLETED, 0),
            timelapse_failed_count=counts.get(ActivityType.TIMELAPSE_FAILED, 0),
            error_count=counts.get(ActivityType.ERROR, 0),
            cameras_online=counts.get(ActivityType.CAMERA_ONLINE, 0),
            cameras_offline=counts.get(ActivityType.CAMERA_OFFLINE, 0),
        )

    async def count_before(self, db: AsyncSession, *, before: datetime) -> int:
        """How many activities are older than `before`."""
        result = await db.execute(
            select(func.count())
            .select_from(Activity)
            .where(Activity.timestamp < before)
        )
        return result.scalar() or 0

    async def delete_oldest_before(
        self, db: AsyncSession, *, before: datetime, limit: int
    ) -> int:
        """Delete up to `limit` activities older than `before`, oldest first. Returns the count."""
        oldest = (
            select(Activity.id)
            .where(Activity.timestamp < before)
            .order_by(Activity.timestamp)
            .limit(limit)
        )
        return await execute_rowcount(
            db, delete(Activity).where(Activity.id.in_(oldest))
        )


activity_crud = CRUDActivity(Activity)
