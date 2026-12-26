"""Activity service for activity logging and retrieval."""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.crud import activity_crud
from app.schemas.activity_schema import ActivityRead, ActivitySummary


class ActivityCoreService:
    """Service for activity log operations."""

    def __init__(self, db: AsyncSession):
        """Initialize with database session."""
        self.db = db

    async def get_recent(
        self,
        *,
        limit: int = config.DEFAULT_PAGE_SIZE,
        skip: int = 0,
        activity_types: list[str] | None = None,
        camera_id: str | None = None,
        since: datetime | None = None,
    ) -> list[ActivityRead]:
        """Get recent activities filtered by any of activity_types (paginated)."""
        rows = await activity_crud.get_recent(
            self.db,
            limit=limit,
            skip=skip,
            activity_types=activity_types,
            camera_id=camera_id,
            since=since,
        )
        return [ActivityRead.model_validate(row) for row in rows]

    async def count(
        self,
        *,
        activity_types: list[str] | None = None,
        camera_id: str | None = None,
        since: datetime | None = None,
    ) -> int:
        """Total activities matching the filters (for pagination)."""
        return await activity_crud.count_by_filters(
            self.db,
            activity_types=activity_types,
            camera_id=camera_id,
            since=since,
        )

    async def get_summary(self, *, hours: int = 24) -> ActivitySummary:
        """Get activity summary for the specified time period."""
        return await activity_crud.get_summary(self.db, hours=hours)


async def get_activity_service(db: AsyncSession) -> ActivityCoreService:
    """Factory function to create ActivityCoreService instance."""
    return ActivityCoreService(db)
