"""CRUD operations for Capture model."""

from datetime import date, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from sqlalchemy import Integer, and_, case, delete, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from app.core import config
from app.crud.base_crud import CRUDBase
from app.db.dml import execute_rowcount
from app.db.types import UtcDateTime
from app.models.capture_model import Capture
from app.models.capture_total_model import CaptureTotal
from app.models.enum_model import CaptureMethod, CaptureStatus
from app.schemas.capture_schema import CaptureCreate, CaptureStats


class CaptureUpdate(BaseModel):
    """Placeholder for capture updates (rarely needed)."""


class CRUDCapture(CRUDBase[Capture, CaptureCreate, CaptureUpdate]):
    """CRUD operations for Capture model."""

    async def get_by_filters(
        self,
        db: AsyncSession,
        *,
        camera: str | None = None,
        capture_date: date | None = None,
        interval: int | None = None,
        status: str | None = None,
        skip: int = 0,
        limit: int = config.DEFAULT_PAGE_SIZE,
    ) -> list[Capture]:
        """Get captures with optional filters."""
        query = select(Capture)

        if camera:
            query = query.where(Capture.camera_id == camera)
        if capture_date:
            query = query.where(Capture.capture_date == capture_date)
        if interval:
            query = query.where(Capture.interval == interval)
        if status:
            query = query.where(Capture.status == status)

        query = query.order_by(Capture.timestamp.desc()).offset(skip).limit(limit)
        result = await db.execute(query)
        return list(result.scalars().all())

    async def count_by_filters(
        self,
        db: AsyncSession,
        *,
        camera: str | None = None,
        capture_date: date | None = None,
        interval: int | None = None,
        status: str | None = None,
    ) -> int:
        """Count captures matching filters, from the totals."""
        query = select(func.sum(CaptureTotal.captures))

        if camera:
            query = query.where(CaptureTotal.camera_id == camera)
        if capture_date:
            query = query.where(CaptureTotal.capture_date == capture_date)
        if interval:
            query = query.where(CaptureTotal.interval == interval)
        if status:
            query = query.where(CaptureTotal.status == status)

        result = await db.execute(query)
        return result.scalar() or 0

    async def get_latest_by_camera(
        self,
        db: AsyncSession,
        camera_id: str,
    ) -> Capture | None:
        """Get the latest successful capture for a camera."""
        result = await db.execute(
            select(Capture)
            .where(Capture.camera_id == camera_id, Capture.status == "success")
            .order_by(Capture.timestamp.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_latest_per_camera(self, db: AsyncSession) -> dict[str, Capture]:
        """Get the latest successful capture for each camera in a single query.

        The totals name the cameras, and one index seek per camera finds its latest capture.
        Returns dict keyed by camera_id (UUID).
        """
        cameras = (
            select(CaptureTotal.camera_id)
            .where(CaptureTotal.status == CaptureStatus.SUCCESS)
            .distinct()
            .subquery()
        )
        latest = aliased(Capture)
        latest_id = (
            select(latest.id)
            .where(
                latest.camera_id == cameras.c.camera_id,
                latest.status == CaptureStatus.SUCCESS,
            )
            .order_by(latest.timestamp.desc())
            .limit(1)
            .correlate(cameras)
            .scalar_subquery()
        )
        query = select(Capture).where(
            Capture.id.in_(select(latest_id).select_from(cameras))
        )

        result = await db.execute(query)
        captures = result.scalars().all()

        return {c.camera_id: c for c in captures}

    async def get_available_dates(
        self,
        db: AsyncSession,
        *,
        camera: str | None = None,
    ) -> list[date]:
        """Get list of dates with captures."""
        query = select(CaptureTotal.capture_date).distinct()

        if camera:
            query = query.where(CaptureTotal.camera_id == camera)

        query = query.order_by(CaptureTotal.capture_date.desc())
        result = await db.execute(query)
        return [row[0] for row in result.fetchall()]

    async def delete_fetched_frame(
        self,
        db: AsyncSession,
        *,
        camera_safe_name: str,
        interval: int,
        timestamp: int,
        failed_only: bool,
    ) -> None:
        """Delete what an earlier recordings fetch stored for a frame; its file stays."""
        query = delete(Capture).where(
            Capture.camera_safe_name == camera_safe_name,
            Capture.timestamp == timestamp,
            Capture.interval == interval,
            Capture.capture_method == CaptureMethod.PROTECT_HISTORICAL,
        )
        if failed_only:
            query = query.where(Capture.status == CaptureStatus.FAILED)
        await db.execute(query)

    async def get_captured_on(
        self, db: AsyncSession, day: date
    ) -> list[tuple[str, str, int]]:
        """The (camera_id, camera_safe_name, interval) sets a day has images for."""
        # unbounded-reads: one row per camera and interval of one day (added 2026-12-24)
        result = await db.execute(
            select(
                CaptureTotal.camera_id,
                CaptureTotal.camera_safe_name,
                CaptureTotal.interval,
            )
            .where(
                CaptureTotal.capture_date == day,
                CaptureTotal.status == CaptureStatus.SUCCESS,
                CaptureTotal.captures > 0,
            )
            .order_by(CaptureTotal.camera_safe_name, CaptureTotal.interval)
        )
        return [(row.camera_id, row.camera_safe_name, row.interval) for row in result]

    async def get_image_days(
        self, db: AsyncSession, *, camera_safe_name: str | None
    ) -> list[date]:
        """The days a camera (None: any) has images of, newest first, from the totals."""
        query = (
            select(CaptureTotal.capture_date)
            .distinct()
            .where(*_has_images(camera_safe_name))
            .order_by(CaptureTotal.capture_date.desc())
        )
        return list((await db.execute(query)).scalars())

    async def get_image_intervals(
        self,
        db: AsyncSession,
        *,
        camera_safe_name: str | None,
        start_date: date | None,
        end_date: date | None,
    ) -> list[int]:
        """The intervals a camera (None: any) has images at in a range of days, both included."""
        query = (
            select(CaptureTotal.interval)
            .distinct()
            .where(*_has_images(camera_safe_name, start_date, end_date))
            .order_by(CaptureTotal.interval)
        )
        return list((await db.execute(query)).scalars())

    async def count_images(
        self,
        db: AsyncSession,
        *,
        camera_safe_name: str,
        start_date: date,
        end_date: date,
        interval: int,
    ) -> int:
        """How many images a camera has for a range of days, both included, from the totals."""
        result = await db.execute(
            select(func.sum(CaptureTotal.captures)).where(
                *_has_images(camera_safe_name, start_date, end_date),
                CaptureTotal.interval == interval,
            )
        )
        return result.scalar() or 0

    async def get_available_cameras(self, db: AsyncSession) -> list[str]:
        """Get list of camera_ids with captures."""
        # DISTINCT camera_id is one row per camera (8 on the larger site).
        query = (
            select(CaptureTotal.camera_id).distinct().order_by(CaptureTotal.camera_id)
        )
        # unbounded-reads: grows with the cameras, never with the captures (added 2026-10-30)
        result = await db.execute(query)
        return [row[0] for row in result.fetchall()]

    async def get_available_intervals(
        self,
        db: AsyncSession,
        *,
        camera: str | None = None,
        capture_date: date | None = None,
    ) -> list[int]:
        """Get list of intervals used."""
        query = select(CaptureTotal.interval).distinct()

        if camera:
            query = query.where(CaptureTotal.camera_id == camera)
        if capture_date:
            query = query.where(CaptureTotal.capture_date == capture_date)

        query = query.order_by(CaptureTotal.interval)
        result = await db.execute(query)
        return [row[0] for row in result.fetchall()]

    async def get_stats(self, db: AsyncSession) -> CaptureStats:
        """Get overall capture statistics, from the totals."""
        row = (
            await db.execute(
                select(
                    func.sum(CaptureTotal.captures).label("total"),
                    func.sum(
                        case(
                            (
                                CaptureTotal.status == CaptureStatus.SUCCESS,
                                CaptureTotal.captures,
                            ),
                            else_=0,
                        )
                    ).label("successful"),
                    func.count(func.distinct(CaptureTotal.camera_id)).label(
                        "unique_cameras"
                    ),
                    func.count(func.distinct(CaptureTotal.capture_date)).label(
                        "unique_dates"
                    ),
                    func.sum(CaptureTotal.file_size).label("total_size"),
                )
            )
        ).one()
        # Each end of the timestamp index
        oldest, newest = [
            (
                await db.execute(
                    select(Capture.capture_datetime).order_by(order).limit(1)
                )
            ).scalar_one_or_none()
            for order in (Capture.timestamp.asc(), Capture.timestamp.desc())
        ]

        total = row.total or 0
        successful = row.successful or 0

        return CaptureStats(
            total_captures=total,
            successful_captures=successful,
            failed_captures=total - successful,
            unique_cameras=row.unique_cameras or 0,
            unique_dates=row.unique_dates or 0,
            total_file_size=row.total_size or 0,
            oldest_capture=oldest,
            newest_capture=newest,
        )

    async def get_recent_failures(
        self,
        db: AsyncSession,
        *,
        limit: int = config.RECENT_ITEMS_LIMIT,
    ) -> list[Capture]:
        """Get recent failed captures with error messages."""
        result = await db.execute(
            select(Capture)
            .where(Capture.status == "failed")
            .order_by(Capture.timestamp.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def get_by_camera_and_timestamp(
        self,
        db: AsyncSession,
        camera_id: str,
        timestamp: int,
        interval: int | None = None,
        *,
        status: str = "success",
    ) -> Capture | None:
        """Get a specific capture by camera and timestamp (and optionally interval).

        Args:
            status: Filter by status (default "success" to exclude failed captures)
        """
        query = select(Capture).where(
            Capture.camera_id == camera_id,
            Capture.timestamp == timestamp,
            Capture.status == status,
        )
        if interval:
            query = query.where(Capture.interval == interval)
        else:
            # If no interval specified, get the first one (sorted by interval)
            query = query.order_by(Capture.interval).limit(1)

        result = await db.execute(query)
        return result.scalar_one_or_none()

    async def get_adjacent_image(
        self,
        db: AsyncSession,
        *,
        camera_id: str,
        timestamp: int,
        current_id: int,
        direction: str,
        filter_camera: str | None = None,
        capture_date: date | None = None,
        interval: int | None = None,
    ) -> Capture | None:
        """Get the previous or next image respecting filters.

        Args:
            current_id: ID of current image (for ordering when timestamps match)
            direction: "prev" for earlier timestamp, "next" for later timestamp
            filter_camera: If set, only navigate within this camera's images
            capture_date: If set, only navigate within this date
            interval: If set, only navigate within this interval
        """
        query = select(Capture).where(Capture.status == "success")

        # Apply filters - if filter_camera is set, use it; otherwise navigate across all
        if filter_camera:
            query = query.where(Capture.camera_id == filter_camera)
        if capture_date:
            query = query.where(Capture.capture_date == capture_date)
        if interval:
            query = query.where(Capture.interval == interval)

        # Navigate by timestamp + id to handle multiple cameras at same timestamp
        # Order: timestamp DESC, id DESC (newest first, matching dashboard display)
        if direction == "prev":
            # Previous = older OR same timestamp with lower id
            query = query.where(
                or_(
                    Capture.timestamp < timestamp,
                    and_(Capture.timestamp == timestamp, Capture.id < current_id),
                )
            )
            query = query.order_by(Capture.timestamp.desc(), Capture.id.desc())
        else:  # next
            # Next = newer OR same timestamp with higher id
            query = query.where(
                or_(
                    Capture.timestamp > timestamp,
                    and_(Capture.timestamp == timestamp, Capture.id > current_id),
                )
            )
            query = query.order_by(Capture.timestamp.asc(), Capture.id.asc())

        query = query.limit(1)
        result = await db.execute(query)
        return result.scalar_one_or_none()

    async def get_time_series_stats(
        self,
        db: AsyncSession,
        *,
        camera: str | None = None,
        interval: int | None = None,
        since_timestamp: int | None = None,
        until_timestamp: int | None = None,
        bucket_seconds: int = 3600,
    ) -> list[dict[str, Any]]:
        """Get time series data for capture duration and file size, bucketed by time.

        Returns list of dicts with timestamp, avg_duration_ms, avg_file_size, count,
        and camera_breakdown (dict of camera -> {duration, size, count}).
        """
        filters = [Capture.status == "success"]
        if camera:
            filters.append(Capture.camera_id == camera)
        if interval:
            filters.append(Capture.interval == interval)
        if since_timestamp:
            filters.append(Capture.timestamp >= since_timestamp)
        if until_timestamp:
            filters.append(Capture.timestamp <= until_timestamp)

        # Group by time bucket and camera for breakdown
        bucket_expr = (Capture.timestamp / bucket_seconds).cast(
            Integer
        ) * bucket_seconds

        query = (
            select(
                bucket_expr.label("bucket"),
                Capture.camera_id,
                func.avg(Capture.capture_duration_ms).label("avg_duration"),
                func.avg(Capture.file_size).label("avg_size"),
                func.count(Capture.id).label("count"),
            )
            .where(*filters)
            .group_by(bucket_expr, Capture.camera_id)
            .order_by(bucket_expr.asc())
        )

        result = await db.execute(query)
        rows = result.all()

        # Aggregate by bucket with camera breakdown
        buckets: dict[int, dict[str, Any]] = {}
        for row in rows:
            bucket_ts = int(row.bucket) * 1000  # Convert to JS milliseconds
            if bucket_ts not in buckets:
                buckets[bucket_ts] = {
                    "timestamp": bucket_ts,
                    "total_duration": 0,
                    "total_size": 0,
                    "total_count": 0,
                    "cameras": {},
                }

            bucket = buckets[bucket_ts]
            row_count: int = row[
                4
            ]  # Access count by index since 'count' conflicts with tuple.count
            bucket["total_duration"] += (row.avg_duration or 0) * row_count
            bucket["total_size"] += (row.avg_size or 0) * row_count
            bucket["total_count"] += row_count
            bucket["cameras"][row.camera_id] = {
                "duration_ms": round(row.avg_duration or 0, 1),
                "file_size": round((row.avg_size or 0) / 1024, 1),  # KB
                "count": row_count,
            }

        # Calculate weighted averages
        result_list = []
        for bucket in buckets.values():
            if bucket["total_count"] > 0:
                bucket["avg_duration_ms"] = round(
                    bucket["total_duration"] / bucket["total_count"], 1
                )
                bucket["avg_file_size"] = round(
                    bucket["total_size"] / bucket["total_count"] / 1024, 1
                )  # KB
            else:
                bucket["avg_duration_ms"] = 0
                bucket["avg_file_size"] = 0
            del bucket["total_duration"]
            del bucket["total_size"]
            result_list.append(bucket)

        return sorted(result_list, key=lambda x: x["timestamp"])

    async def get_avg_stats(
        self,
        db: AsyncSession,
        *,
        camera: str | None = None,
        interval: int | None = None,
        since_timestamp: int | None = None,
        until_timestamp: int | None = None,
    ) -> dict[str, Any]:
        """Get average duration and file size for captures."""
        query = select(
            func.avg(Capture.capture_duration_ms).label("avg_duration"),
            func.avg(Capture.file_size).label("avg_size"),
        ).where(Capture.status == "success")

        if camera:
            query = query.where(Capture.camera_id == camera)
        if interval:
            query = query.where(Capture.interval == interval)
        if since_timestamp:
            query = query.where(Capture.timestamp >= since_timestamp)
        if until_timestamp:
            query = query.where(Capture.timestamp <= until_timestamp)

        result = await db.execute(query)
        row = result.one()

        return {
            "avg_duration_ms": row.avg_duration or 0,
            "avg_file_size": row.avg_size or 0,
        }

    async def get_camera_breakdown(
        self,
        db: AsyncSession,
        *,
        interval: int | None = None,
        since_timestamp: int | None = None,
        until_timestamp: int | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Get capture count breakdown by camera.

        Returns list of dicts with camera (safe_name for display), camera_id, count.
        """
        # Build filters first
        filters = [Capture.status == "success"]
        if interval:
            filters.append(Capture.interval == interval)
        if since_timestamp:
            filters.append(Capture.timestamp >= since_timestamp)
        if until_timestamp:
            filters.append(Capture.timestamp <= until_timestamp)

        query = (
            select(
                Capture.camera_id,
                Capture.camera_safe_name,
                func.count(Capture.id).label("count"),
            )
            .where(*filters)
            .group_by(Capture.camera_id, Capture.camera_safe_name)
            .order_by(func.count(Capture.id).desc())
            .limit(limit)
        )

        result = await db.execute(query)
        rows = result.all()

        return [
            {
                "camera": row.camera_safe_name,
                "camera_id": row.camera_id,
                "count": row.count,
            }
            for row in rows
        ]

    async def get_success_failure_stats(
        self,
        db: AsyncSession,
        *,
        camera: str | None = None,
        interval: int | None = None,
        since_timestamp: int | None = None,
        until_timestamp: int | None = None,
    ) -> dict[str, Any]:
        """Get success/failure counts and percentages for captures."""
        filters = []
        if camera:
            filters.append(Capture.camera_id == camera)
        if interval:
            filters.append(Capture.interval == interval)
        if since_timestamp:
            filters.append(Capture.timestamp >= since_timestamp)
        if until_timestamp:
            filters.append(Capture.timestamp <= until_timestamp)

        # Get total count
        total_query = select(func.count(Capture.id))
        if filters:
            total_query = total_query.where(*filters)
        total_result = await db.execute(total_query)
        total = total_result.scalar() or 0

        # Get success count
        success_query = select(func.count(Capture.id)).where(
            Capture.status == "success"
        )
        if filters:
            success_query = success_query.where(*filters)
        success_result = await db.execute(success_query)
        success = success_result.scalar() or 0

        failed = total - success
        success_pct = round((success / total * 100), 1) if total > 0 else 0
        failed_pct = round((failed / total * 100), 1) if total > 0 else 0

        return {
            "total": total,
            "success": success,
            "failed": failed,
            "success_pct": success_pct,
            "failed_pct": failed_pct,
        }

    async def get_success_failure_timeseries(
        self,
        db: AsyncSession,
        *,
        camera: str | None = None,
        interval: int | None = None,
        since_timestamp: int | None = None,
        until_timestamp: int | None = None,
        bucket_seconds: int = 3600,  # 1 hour buckets by default
    ) -> list[dict[str, Any]]:
        """Get success/failure counts over time in buckets.

        Returns list of dicts with timestamp, success_count, failure_count.
        """
        filters = []
        if camera:
            filters.append(Capture.camera_id == camera)
        if interval:
            filters.append(Capture.interval == interval)
        if since_timestamp:
            filters.append(Capture.timestamp >= since_timestamp)
        if until_timestamp:
            filters.append(Capture.timestamp <= until_timestamp)

        # Group by time bucket using integer division
        bucket_expr = (Capture.timestamp / bucket_seconds).cast(
            Integer
        ) * bucket_seconds

        query = (
            select(
                bucket_expr.label("bucket"),
                func.sum(case((Capture.status == "success", 1), else_=0)).label(
                    "success"
                ),
                func.sum(case((Capture.status != "success", 1), else_=0)).label(
                    "failed"
                ),
            )
            .group_by(bucket_expr)
            .order_by(bucket_expr.asc())
        )

        if filters:
            query = query.where(*filters)

        result = await db.execute(query)
        rows = result.all()

        return [
            {
                "timestamp": int(row.bucket) * 1000,  # Convert to JS milliseconds
                "success": row.success or 0,
                "failed": row.failed or 0,
            }
            for row in rows
        ]

    async def get_deletion_preview(
        self,
        db: AsyncSession,
        *,
        camera: str | None = None,
        capture_date: date | None = None,
        interval: int | None = None,
        before: date | None = None,
    ) -> list[dict[str, Any]]:
        """Get summary of captures that would be deleted, grouped by camera/date/interval.

        Args:
            camera: camera_id (UUID) to filter by.
            before: only days earlier than this one.

        Returns list of dicts with camera (safe_name for paths), camera_id, date, interval, count, total_size.
        """
        query = select(
            CaptureTotal.camera_id,
            CaptureTotal.camera_safe_name,
            CaptureTotal.capture_date,
            CaptureTotal.interval,
            func.sum(CaptureTotal.captures).label("count"),
            func.sum(CaptureTotal.file_size).label("total_size"),
            func.sum(CaptureTotal.timestamp_sum).label("timestamp_sum"),
        )

        if camera:
            query = query.where(CaptureTotal.camera_id == camera)
        if capture_date:
            query = query.where(CaptureTotal.capture_date == capture_date)
        if interval:
            query = query.where(CaptureTotal.interval == interval)

        if before:
            query = query.where(CaptureTotal.capture_date < before)

        query = query.group_by(
            CaptureTotal.camera_id,
            CaptureTotal.camera_safe_name,
            CaptureTotal.capture_date,
            CaptureTotal.interval,
        ).order_by(
            CaptureTotal.capture_date.desc(),
            CaptureTotal.camera_safe_name,
            CaptureTotal.interval,
        )

        result = await db.execute(query)
        rows = result.all()

        return [
            {
                "camera": row.camera_safe_name,  # safe_name for file paths
                "camera_id": row.camera_id,
                "date": row.capture_date,
                "interval": row.interval,
                "count": row.count,
                "total_size": row.total_size,
                "timestamp_sum": row.timestamp_sum,
            }
            for row in rows
        ]

    async def get_file_paths_by_filters(
        self,
        db: AsyncSession,
        *,
        camera: str | None = None,
        capture_date: date | None = None,
        interval: int | None = None,
    ) -> list[dict[str, Any]]:
        """Get file paths and cleanup metadata for captures matching filters.

        Args:
            camera: camera_id (UUID) to filter by.

        Returns minimal dicts with: camera (safe_name), date, interval, timestamp, file_path.
        """
        query = select(
            Capture.camera_safe_name,
            Capture.capture_date,
            Capture.interval,
            Capture.timestamp,
            Capture.file_path,
        )

        if camera:
            query = query.where(Capture.camera_id == camera)
        if capture_date:
            query = query.where(Capture.capture_date == capture_date)
        if interval:
            query = query.where(Capture.interval == interval)

        # unbounded-reads: the files of the captures being deleted: all of them are read before the rows
        # are deleted, in the same transaction. 43 MB per 100,000 captures, measured (added 2026-12-26)
        result = await db.execute(query)
        return [
            {
                "camera": row.camera_safe_name,
                "date": row.capture_date,
                "interval": row.interval,
                "timestamp": row.timestamp,
                "file_path": row.file_path,
            }
            for row in result.all()
        ]

    async def bulk_delete_by_filters(
        self,
        db: AsyncSession,
        *,
        camera: str | None = None,
        capture_date: date | None = None,
        interval: int | None = None,
    ) -> int:
        """Bulk delete captures matching filters in a single SQL DELETE.

        Args:
            camera: camera_id (UUID) to filter by.

        Returns count deleted.
        """
        query = delete(Capture)

        if camera:
            query = query.where(Capture.camera_id == camera)
        if capture_date:
            query = query.where(Capture.capture_date == capture_date)
        if interval:
            query = query.where(Capture.interval == interval)

        count = await execute_rowcount(db, query)
        await db.flush()
        return count

    async def get_frames(
        self,
        db: AsyncSession,
        *,
        camera_safe_name: str,
        interval: int,
        frames: list[tuple[int, str]],
    ) -> list[dict[str, Any]]:
        """Cleanup metadata for the captures of these (timestamp, file_path) frames.

        Returns minimal dicts with: camera (safe_name), date, interval, timestamp, file_name,
        file_path.
        """
        rows: list[dict[str, Any]] = []
        for chunk in _frame_chunks(frames):
            result = await db.execute(
                select(
                    Capture.camera_safe_name,
                    Capture.capture_date,
                    Capture.interval,
                    Capture.timestamp,
                    Capture.file_name,
                    Capture.file_path,
                ).where(*_frames_match(camera_safe_name, interval, chunk))
            )
            rows.extend(
                {
                    "camera": row.camera_safe_name,
                    "date": row.capture_date,
                    "interval": row.interval,
                    "timestamp": row.timestamp,
                    "file_name": row.file_name,
                    "file_path": row.file_path,
                }
                for row in result.all()
            )
        return rows

    async def get_image_timestamps(
        self,
        db: AsyncSession,
        *,
        camera_safe_name: str,
        interval: int,
        first_timestamp: int,
        last_timestamp: int,
    ) -> set[int]:
        """The timestamps a camera and interval has images recorded for, both ends included."""
        result = await db.execute(
            select(Capture.timestamp).where(
                Capture.camera_safe_name == camera_safe_name,
                Capture.interval == interval,
                Capture.timestamp.between(first_timestamp, last_timestamp),
                Capture.file_path.is_not(None),
            )
        )
        return set(result.scalars())

    async def bulk_delete_frames(
        self,
        db: AsyncSession,
        *,
        camera_safe_name: str,
        interval: int,
        frames: list[tuple[int, str]],
    ) -> int:
        """Delete the captures of these (timestamp, file_path) frames.

        Returns count deleted.
        """
        count = 0
        for chunk in _frame_chunks(frames):
            count += await execute_rowcount(
                db,
                delete(Capture).where(
                    *_frames_match(camera_safe_name, interval, chunk)
                ),
            )
        await db.flush()
        return count

    async def bulk_delete_fileless(
        self,
        db: AsyncSession,
        *,
        camera_safe_name: str,
        interval: int,
        capture_date: date,
        first_timestamp: int,
        last_timestamp: int,
    ) -> int:
        """Delete one camera, interval and day's captures with no file, between two timestamps.

        Returns count deleted.
        """
        count = await execute_rowcount(
            db,
            delete(Capture).where(
                Capture.camera_safe_name == camera_safe_name,
                Capture.interval == interval,
                Capture.capture_date == capture_date,
                Capture.timestamp.between(first_timestamp, last_timestamp),
                Capture.file_path.is_(None),
            ),
        )
        await db.flush()
        return count

    async def get_oldest_before(
        self, db: AsyncSession, *, before: date, limit: int
    ) -> list[dict[str, Any]]:
        """Up to `limit` captures of the days earlier than `before`, oldest day first.

        Returns each one's id with its cleanup metadata, as get_file_paths_by_filters does.
        """
        result = await db.execute(
            select(
                Capture.id,
                Capture.camera_safe_name,
                Capture.capture_date,
                Capture.interval,
                Capture.timestamp,
                Capture.file_path,
                Capture.created_at,
            )
            .where(Capture.capture_date < before)
            .order_by(Capture.capture_date)
            .limit(limit)
        )
        return [
            {
                "id": row.id,
                "camera": row.camera_safe_name,
                "date": row.capture_date,
                "interval": row.interval,
                "timestamp": row.timestamp,
                "file_path": row.file_path,
                "created_at": row.created_at,
            }
            for row in result
        ]

    async def delete_by_ids_before(
        self,
        db: AsyncSession,
        ids: list[int],
        *,
        before: date,
        created_until: datetime,
    ) -> int:
        """Delete these captures of days earlier than `before`. Returns count deleted.

        The day is asked again, and that the row was there by `created_until`, because SQLite may
        give a deleted row's id to a new capture, one fetched again for the same old day included.
        """
        return await execute_rowcount(
            db,
            delete(Capture).where(
                Capture.id.in_(ids),
                Capture.capture_date < before,
                # Both through datetime(): stored as text, one stamped "…T…" sorts after every other
                func.datetime(Capture.created_at)
                <= func.datetime(literal(created_until, UtcDateTime())),
            ),
        )


def _has_images(
    camera_safe_name: str | None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> list[ColumnElement[bool]]:
    """Match the totals of images, narrowed to what is given.

    By the camera's name, as the image folders and the jobs are: two cameras of one name share both.
    """
    matches: list[ColumnElement[bool]] = [
        CaptureTotal.status == CaptureStatus.SUCCESS,
        CaptureTotal.captures > 0,
    ]
    if camera_safe_name:
        matches.append(CaptureTotal.camera_safe_name == camera_safe_name)
    if start_date:
        matches.append(CaptureTotal.capture_date >= start_date)
    if end_date:
        matches.append(CaptureTotal.capture_date <= end_date)
    return matches


# Frames per statement: three bound values each stays far below SQLite's variable limit.
FRAME_CHUNK = 500


def _frame_chunks(frames: list[tuple[int, str]]) -> list[list[tuple[int, str]]]:
    """Frames sorted by timestamp, split so each chunk spans one narrow timestamp range."""
    ordered = sorted(frames)
    return [
        ordered[start : start + FRAME_CHUNK]
        for start in range(0, len(ordered), FRAME_CHUNK)
    ]


def _frames_match(
    camera_safe_name: str, interval: int, chunk: list[tuple[int, str]]
) -> tuple[ColumnElement[bool], ...]:
    """Match one sorted chunk of frames, all from one folder, to their captures.

    The camera and timestamp range use the index. A capture matches by its stored file
    name, which holds the timestamp and the format, inside a stored path that ends in the
    frames' camera/interval/year/month/day folder; or by its full path when it stored no
    name. Both still match after the image root is spelled differently.
    """
    folder = "/" + "/".join(Path(chunk[0][1]).parent.parts[-5:]) + "/"
    return (
        Capture.camera_safe_name == camera_safe_name,
        Capture.interval == interval,
        Capture.timestamp.between(chunk[0][0], chunk[-1][0]),
        or_(
            and_(
                Capture.file_name.in_([Path(file_path).name for _, file_path in chunk]),
                Capture.file_path.contains(folder, autoescape=True),
            ),
            and_(
                Capture.file_name.is_(None),
                Capture.file_path.in_([file_path for _, file_path in chunk]),
            ),
        ),
    )


capture_crud = CRUDCapture(Capture)
