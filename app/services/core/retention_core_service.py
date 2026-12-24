"""Removal of old history: captures with their images, and activity log entries.

Timelapses, clips and jobs are never touched.
"""

from datetime import date
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.crud import activity_crud, capture_crud, job_crud
from app.db import maintenance as db_maintenance
from app.schemas.retention_schema import PruneCounts
from app.utils.timezones import start_of_business_day

# Free pages handed back per batch (4 KiB each), about what one batch of captures frees.
VACUUM_PAGES = 250


class RetentionCoreService:
    """One transaction's share of a removal: a batch, small enough that no writer waits long."""

    def __init__(self, db: AsyncSession):
        """Initialize with database session."""
        self.db = db

    async def older_than(self, before: date) -> PruneCounts:
        """Count what is older than the start of `before`, a local calendar day."""
        days = await capture_crud.get_deletion_preview(self.db, before=before)
        return PruneCounts(
            before=before,
            # post-db-filter: each row is already a SQL SUM per camera and day (added 2026-12-24)
            captures=sum(day["count"] for day in days),
            # post-db-filter: as above, the per-day SQL sums added up (added 2026-12-24)
            captures_size=sum(day["total_size"] for day in days),
            activities=await activity_crud.count_before(
                self.db, before=start_of_business_day(before)
            ),
        )

    async def has_active_job(self, before: date) -> bool:
        """Whether a timelapse is waiting or being made from a day earlier than `before`."""
        return await job_crud.count_active_before(self.db, before=before) > 0

    async def delete_captures(self, before: date, limit: int) -> list[dict[str, Any]]:
        """Delete up to `limit` capture rows older than `before`.

        Returns what `delete_capture_files` needs. The caller removes those files once this
        transaction has committed, so a row never points at a file that is gone.
        """
        return await capture_crud.delete_oldest_before(
            self.db, before=before, limit=limit
        )

    async def delete_activities(self, before: date, limit: int) -> int:
        """Delete up to `limit` activity log entries older than `before`."""
        return await activity_crud.delete_oldest_before(
            self.db, before=start_of_business_day(before), limit=limit
        )

    async def reclaim_space(self) -> None:
        """Hand a batch's freed pages back to the disk."""
        await db_maintenance.incremental_vacuum(self.db, VACUUM_PAGES)
