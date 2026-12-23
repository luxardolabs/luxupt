"""CRUD operations for API keys."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.base_crud import CRUDBase
from app.models.api_key_model import ApiKey
from app.schemas.api_key_schema import ApiKeyCreate


class CRUDApiKey(CRUDBase[ApiKey, ApiKeyCreate, ApiKeyCreate]):
    """CRUD operations for API keys."""

    async def get_live_by_prefix(
        self, db: AsyncSession, key_prefix: str
    ) -> ApiKey | None:
        """The key with this public prefix, unless it was revoked."""
        result = await db.execute(
            select(ApiKey).where(
                ApiKey.key_prefix == key_prefix, ApiKey.revoked_at.is_(None)
            )
        )
        return result.scalar_one_or_none()

    async def get_all(self, db: AsyncSession) -> list[ApiKey]:
        """Every key, the live ones first."""
        # unbounded-reads: the machine callers of one install, created by its admin: a handful (added 2026-12-23)
        result = await db.execute(
            select(ApiKey).order_by(ApiKey.revoked_at.is_not(None), ApiKey.name)
        )
        return list(result.scalars().all())

    async def mark_used(self, db: AsyncSession, api_key: ApiKey) -> None:
        """Record when the key was last used."""
        api_key.last_used_at = datetime.now(UTC)
        await db.flush()

    async def revoke(self, db: AsyncSession, api_key_id: int) -> ApiKey | None:
        """Stop a key working. The row stays, so its events keep their caller."""
        api_key = await self.get(db, api_key_id)
        if api_key is None:
            return None
        if api_key.revoked_at is None:
            api_key.revoked_at = datetime.now(UTC)
            await db.flush()
        return api_key


api_key_crud = CRUDApiKey(ApiKey)
