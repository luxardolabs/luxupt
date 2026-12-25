"""Removal of old history: captures with their images, and activity log entries.

Timelapses, clips and jobs are never touched.
"""

from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.crud import (
    activity_crud,
    capture_crud,
    job_crud,
    scheduler_settings_crud,
)
from app.db import maintenance as db_maintenance
from app.schemas.retention_schema import PruneCounts
from app.utils.nightly_schedule import due_runs
from app.utils.timezones import business_day, start_of_business_day

# Free pages handed back per batch (4 KiB each), about what one batch of captures frees.
VACUUM_PAGES = 250

# A database this large with no limit on its history is reported. Nothing is removed for it.
LARGE_DATABASE_BYTES = 1024**3


class RetentionCoreService:
    """One transaction's share of a removal: a batch, small enough that no writer waits long."""

    def __init__(self, db: AsyncSession):
        """Initialize with database session."""
        self.db = db

    async def size_warning(self) -> str:
        """What to tell the administrator about a large database, "" when there is nothing to say.

        Said only while captures or activity are kept for ever: with an age set for both, the size
        is what the administrator chose, and a warning could not be cleared.
        """
        ages = {
            "captures": config.CAPTURE_RETENTION_DAYS,
            "activity log entries": config.ACTIVITY_RETENTION_DAYS,
        }
        kept = [name for name, days in ages.items() if not days]
        if not kept:
            return ""
        used = await db_maintenance.used_bytes(self.db)
        if used <= LARGE_DATABASE_BYTES:
            return ""
        return (
            f"The database holds {used / 1024**3:.1f} GB, and its "
            f"{' and '.join(kept)} are never removed"
        )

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

    async def oldest_captures(self, before: date, limit: int) -> list[dict[str, Any]]:
        """Up to `limit` captures older than `before`: what `delete_capture_files` needs."""
        return await capture_crud.get_oldest_before(self.db, before=before, limit=limit)

    async def delete_captures(
        self, before: date, captures: list[dict[str, Any]]
    ) -> int:
        """Delete the rows of these captures of days before `before`, once their files are gone."""
        if not captures:
            return 0
        return await capture_crud.delete_by_ids_before(
            self.db,
            [c["id"] for c in captures],
            before=before,
            created_until=max(c["created_at"] for c in captures),
        )

    async def days_still_needed(self) -> int:
        """How many days back the nightly timelapse still needs images from; 0 when it is off."""
        settings = await scheduler_settings_crud.get_settings(self.db)
        if not settings.enabled:
            return 0
        now = datetime.now(UTC)
        waiting = due_runs(settings.run_time, settings.settled_until or now, now)
        nights = (business_day(now) - business_day(waiting[0])).days if waiting else 0
        return settings.days_ago + nights + 1

    async def delete_activities(self, before: date, limit: int) -> int:
        """Delete up to `limit` activity log entries older than `before`."""
        return await activity_crud.delete_oldest_before(
            self.db, before=start_of_business_day(before), limit=limit
        )

    async def reclaim_space(self) -> None:
        """Hand a batch's freed pages back to the disk."""
        await db_maintenance.incremental_vacuum(self.db, VACUUM_PAGES)
