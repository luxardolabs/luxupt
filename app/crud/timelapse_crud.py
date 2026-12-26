"""CRUD operations for Timelapse model."""

from datetime import date

from sqlalchemy import case, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core import config
from app.crud.base_crud import CRUDBase
from app.models.enum_model import TimelapseStatus
from app.models.timelapse_model import Timelapse
from app.schemas.timelapse_schema import (
    TimelapseCreate,
    TimelapseStats,
    TimelapseUpdate,
)


def _day_video(
    camera_safe_name: str, day: date, interval: int
) -> tuple[ColumnElement[bool], ...]:
    """One camera's own video of one day, never a combined range's."""
    return (
        Timelapse.camera_safe_name == camera_safe_name,
        Timelapse.timelapse_date == day,
        Timelapse.interval == interval,
        Timelapse.end_date.is_(None),
    )


class CRUDTimelapse(CRUDBase[Timelapse, TimelapseCreate, TimelapseUpdate]):
    """CRUD operations for Timelapse model."""

    async def get_by_filters(
        self,
        db: AsyncSession,
        *,
        camera: str | None = None,
        timelapse_date: date | None = None,
        interval: int | None = None,
        status: str | None = None,
        skip: int = 0,
        limit: int = config.DEFAULT_PAGE_SIZE,
    ) -> list[Timelapse]:
        """Get timelapses with optional filters."""
        query = select(Timelapse)

        if camera:
            query = query.where(Timelapse.camera_id == camera)
        if timelapse_date:
            query = query.where(Timelapse.timelapse_date == timelapse_date)
        if interval:
            query = query.where(Timelapse.interval == interval)
        if status:
            query = query.where(Timelapse.status == status)

        query = query.order_by(
            Timelapse.timelapse_date.desc(), Timelapse.created_at.desc()
        )
        query = query.offset(skip).limit(limit)
        result = await db.execute(query)
        return list(result.scalars().all())

    async def count_by_filters(
        self,
        db: AsyncSession,
        *,
        camera: str | None = None,
        timelapse_date: date | None = None,
        interval: int | None = None,
        status: str | None = None,
    ) -> int:
        """Count timelapses matching filters."""
        query = select(func.count(Timelapse.id))

        if camera:
            query = query.where(Timelapse.camera_id == camera)
        if timelapse_date:
            query = query.where(Timelapse.timelapse_date == timelapse_date)
        if interval:
            query = query.where(Timelapse.interval == interval)
        if status:
            query = query.where(Timelapse.status == status)

        result = await db.execute(query)
        return result.scalar() or 0

    async def get_by_camera_date_interval(
        self,
        db: AsyncSession,
        *,
        camera_id: str,
        timelapse_date: date,
        interval: int,
    ) -> Timelapse | None:
        """Get one day's timelapse by camera, date, and interval; never a combined range's."""
        result = await db.execute(
            select(Timelapse).where(
                Timelapse.camera_id == camera_id,
                Timelapse.timelapse_date == timelapse_date,
                Timelapse.interval == interval,
                Timelapse.end_date.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def has_day_video(
        self, db: AsyncSession, *, camera_safe_name: str, day: date, interval: int
    ) -> bool:
        """Whether a day's video of this camera is recorded as completed."""
        result = await db.execute(
            select(Timelapse.id)
            .where(
                *_day_video(camera_safe_name, day, interval),
                Timelapse.status == TimelapseStatus.COMPLETED,
            )
            .limit(1)
        )
        return result.first() is not None

    async def count_day_video_frames(
        self, db: AsyncSession, *, camera_safe_name: str, day: date, interval: int
    ) -> int:
        """How many images a day's completed video was made from; 0 when there is none."""
        result = await db.execute(
            select(func.max(Timelapse.frame_count)).where(
                *_day_video(camera_safe_name, day, interval),
                Timelapse.status == TimelapseStatus.COMPLETED,
            )
        )
        return result.scalar() or 0

    async def delete_day_video(
        self, db: AsyncSession, *, camera_safe_name: str, day: date, interval: int
    ) -> None:
        """Delete the record of a day's video, which its file name allows only one of."""
        await db.execute(
            delete(Timelapse).where(*_day_video(camera_safe_name, day, interval))
        )

    async def get_latest_by_camera(
        self,
        db: AsyncSession,
        camera_id: str,
    ) -> Timelapse | None:
        """Get the latest completed timelapse for a camera."""
        result = await db.execute(
            select(Timelapse)
            .where(Timelapse.camera_id == camera_id, Timelapse.status == "completed")
            .order_by(Timelapse.timelapse_date.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_available_dates(
        self,
        db: AsyncSession,
        *,
        camera: str | None = None,
        status: str | None = None,
    ) -> list[date]:
        """Get list of dates with timelapses."""
        query = select(Timelapse.timelapse_date).distinct()

        if camera:
            query = query.where(Timelapse.camera_id == camera)
        if status:
            query = query.where(Timelapse.status == status)

        query = query.order_by(Timelapse.timelapse_date.desc())
        result = await db.execute(query)
        return [row[0] for row in result.fetchall()]

    async def get_available_cameras(
        self,
        db: AsyncSession,
        *,
        status: str | None = None,
    ) -> list[str]:
        """Get list of cameras with timelapses."""
        query = select(Timelapse.camera_id).distinct()

        # Filter out empty/null camera_ids (legacy data)
        query = query.where(Timelapse.camera_id.isnot(None), Timelapse.camera_id != "")

        if status:
            query = query.where(Timelapse.status == status)

        query = query.order_by(Timelapse.camera_id)
        result = await db.execute(query)
        return [row[0] for row in result.fetchall()]

    async def get_available_intervals(
        self,
        db: AsyncSession,
        *,
        camera: str | None = None,
        status: str | None = None,
    ) -> list[int]:
        """Get list of intervals with timelapses."""
        query = select(Timelapse.interval).distinct()

        if camera:
            query = query.where(Timelapse.camera_id == camera)
        if status:
            query = query.where(Timelapse.status == status)

        query = query.order_by(Timelapse.interval)
        result = await db.execute(query)
        return [row[0] for row in result.fetchall()]

    async def get_stats(self, db: AsyncSession) -> TimelapseStats:
        """Get overall timelapse statistics in a single query."""
        result = await db.execute(
            select(
                func.count(Timelapse.id).label("total"),
                func.sum(case((Timelapse.status == "completed", 1), else_=0)).label(
                    "completed"
                ),
                func.sum(case((Timelapse.status == "pending", 1), else_=0)).label(
                    "pending"
                ),
                func.sum(case((Timelapse.status == "failed", 1), else_=0)).label(
                    "failed"
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                Timelapse.status == "completed",
                                Timelapse.duration_seconds,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("total_duration"),
                func.coalesce(
                    func.sum(
                        case(
                            (Timelapse.status == "completed", Timelapse.file_size),
                            else_=0,
                        )
                    ),
                    0,
                ).label("total_size"),
            )
        )
        row = result.one()

        return TimelapseStats(
            total_timelapses=row.total or 0,
            completed_timelapses=row.completed or 0,
            pending_timelapses=row.pending or 0,
            failed_timelapses=row.failed or 0,
            total_duration_seconds=row.total_duration or 0.0,
            total_file_size=row.total_size or 0,
        )


timelapse_crud = CRUDTimelapse(Timelapse)
