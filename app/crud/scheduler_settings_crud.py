"""CRUD operations for SchedulerSettings model."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import with_column_defaults
from app.models.scheduler_settings_model import SchedulerSettings
from app.schemas.scheduler_settings_schema import SchedulerSettingsUpdate


class CRUDSchedulerSettings:
    """CRUD operations for SchedulerSettings model (singleton pattern)."""

    async def get_settings(self, db: AsyncSession) -> SchedulerSettings:
        """Get scheduler settings, creating default row if it doesn't exist."""
        result = await db.execute(
            select(SchedulerSettings).where(SchedulerSettings.id == 1)
        )
        settings: SchedulerSettings | None = result.scalar_one_or_none()

        if settings is None:
            # NOT persisted here. A GET page render reaches this read, and a GET that writes is
            # CSRF-reachable under SameSite=Lax (fw.state_changing_get). The real row is seeded
            # once at startup by init_db(); this returns transient defaults so a read before
            # seeding still renders. Persisting is the writer's job, never the reader's.
            settings = with_column_defaults(SchedulerSettings(id=1))

        return settings

    async def seed_default(self, db: AsyncSession) -> None:
        """Insert the singleton scheduler settings row (id=1) if it is absent; never overwrite."""
        if await db.get(SchedulerSettings, 1) is None:
            db.add(SchedulerSettings(id=1))
            await db.flush()

    async def update_settings(
        self,
        db: AsyncSession,
        *,
        obj_in: SchedulerSettingsUpdate | dict[str, Any],
    ) -> SchedulerSettings:
        """Update scheduler settings."""
        settings = await self.get_settings(db)

        if isinstance(obj_in, dict):
            update_data = obj_in
        else:
            update_data = obj_in.model_dump(exclude_unset=True)

        for field, value in update_data.items():
            if hasattr(settings, field):
                setattr(settings, field, value)

        db.add(settings)
        await db.flush()
        await db.refresh(settings)
        return settings

    async def settle(self, db: AsyncSession, until: datetime, *, ran: bool) -> None:
        """Record that every nightly run due up to `until` is dealt with, `ran` when one just ran.

        It only moves forward, except back from a time that has not come yet, which a clock that
        was ahead left behind.
        """
        now = datetime.now(UTC)
        settings = await self.get_settings(db)
        current = settings.settled_until
        if current is None or current < until or current > now:
            settings.settled_until = until
        if ran:
            settings.last_run_at = now
        db.add(settings)
        await db.flush()

    async def set_reported(self, db: AsyncSession, until: datetime) -> None:
        """Record that missed runs up to `until` are in the activity log."""
        settings = await self.get_settings(db)
        settings.reported_until = until
        db.add(settings)
        await db.flush()

    async def get_enabled_cameras(self, db: AsyncSession) -> list[str] | None:
        """Get list of enabled cameras, or None for all."""
        settings = await self.get_settings(db)
        return settings.enabled_cameras

    async def get_enabled_intervals(self, db: AsyncSession) -> list[int] | None:
        """Get list of enabled intervals, or None for all."""
        settings = await self.get_settings(db)
        return settings.enabled_intervals

    async def is_enabled(self, db: AsyncSession) -> bool:
        """Check if scheduler is enabled."""
        settings = await self.get_settings(db)
        return settings.enabled


scheduler_settings_crud = CRUDSchedulerSettings()
