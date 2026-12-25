"""CRUD operations for FetchSettings model."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.db.base import with_column_defaults
from app.models.fetch_settings_model import FetchSettings
from app.schemas.fetch_settings_schema import FetchSettingsUpdate


class CRUDFetchSettings:
    """CRUD operations for FetchSettings model (singleton pattern)."""

    async def get_settings(self, db: AsyncSession) -> FetchSettings:
        """Get fetch settings, creating default row if it doesn't exist."""
        result = await db.execute(select(FetchSettings).where(FetchSettings.id == 1))
        settings: FetchSettings | None = result.scalar_one_or_none()

        if settings is None:
            # NOT persisted here. A GET page render reaches this read, and a GET that writes is
            # CSRF-reachable under SameSite=Lax (fw.state_changing_get). The real row is seeded
            # once at startup by init_db(); this returns transient defaults so a read before
            # seeding still renders. Persisting is the writer's job, never the reader's.
            settings = with_column_defaults(
                FetchSettings(id=1, intervals=[15, 30, 60, 120, 300])
            )

        return settings

    async def seed_default(self, db: AsyncSession) -> None:
        """Insert the singleton fetch settings row (id=1) if it is absent; never overwrite."""
        if await db.get(FetchSettings, 1) is None:
            db.add(FetchSettings(id=1, intervals=[15, 30, 60, 120, 300]))
            await db.flush()

    async def update_settings(
        self,
        db: AsyncSession,
        *,
        obj_in: FetchSettingsUpdate | dict[str, Any],
    ) -> FetchSettings:
        """Update fetch settings."""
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

    async def get_intervals(self, db: AsyncSession) -> list[int]:
        """Get configured intervals."""
        settings = await self.get_settings(db)
        return settings.get_intervals()

    async def get_clip_retention_days(self, db: AsyncSession) -> int:
        """Days a saved clip is kept: the saved setting, else CLIP_RETENTION_DAYS. 0 keeps every
        clip. Held to what a date can go back, and never below 0, which would delete new clips."""
        stored = (await self.get_settings(db)).clip_retention_days
        days = config.CLIP_RETENTION_DAYS if stored is None else stored
        return max(0, min(days, config.MAX_CLIP_RETENTION_DAYS))

    async def is_enabled(self, db: AsyncSession) -> bool:
        """Check if fetch is enabled."""
        settings = await self.get_settings(db)
        return settings.enabled


fetch_settings_crud = CRUDFetchSettings()
