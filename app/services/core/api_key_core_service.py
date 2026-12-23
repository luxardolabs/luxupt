"""API keys: issue one, check one, revoke one."""

import hashlib
import hmac
import logging
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.api_key_crud import api_key_crud
from app.crud.clip_crud import clip_crud
from app.schemas.api_key_schema import ApiKeyCreate, ApiKeyRead

logger = logging.getLogger(__name__)

_SCHEME = "luxupt"
_PREFIX_BYTES = 6
_SECRET_BYTES = 32
_MAX_TOKEN_LENGTH = 128
# last_used_at is for a person reading the page: a write per request would buy nothing.
_USED_WRITE_INTERVAL = timedelta(minutes=1)


def _hash(secret: str) -> str:
    """The stored form of a secret."""
    return hashlib.sha256(secret.encode()).hexdigest()


class ApiKeyCoreService:
    """Issues, verifies and revokes API keys."""

    def __init__(self, db: AsyncSession):
        """Initialize with database session."""
        self.db = db

    async def issue(
        self, *, name: str, all_cameras: bool, camera_ids: list[str]
    ) -> tuple[ApiKeyRead, str]:
        """Create a key. The second value is the whole key, which nothing can show again."""
        key_prefix = secrets.token_hex(_PREFIX_BYTES)
        secret = secrets.token_urlsafe(_SECRET_BYTES)
        row = await api_key_crud.create(
            self.db,
            obj_in=ApiKeyCreate(
                name=name,
                key_prefix=key_prefix,
                key_hash=_hash(secret),
                all_cameras=all_cameras,
                camera_ids=[] if all_cameras else camera_ids,
            ),
        )
        logger.info("API key created", extra={"key_prefix": key_prefix})
        return ApiKeyRead.model_validate(row), f"{_SCHEME}_{key_prefix}_{secret}"

    async def verify(self, token: str) -> ApiKeyRead | None:
        """The live key this token is, or None."""
        parts = token.split("_", 2) if len(token) <= _MAX_TOKEN_LENGTH else []
        if len(parts) != 3 or parts[0] != _SCHEME:
            return None
        row = await api_key_crud.get_live_by_prefix(self.db, parts[1])
        if row is None or not hmac.compare_digest(row.key_hash, _hash(parts[2])):
            return None
        now = datetime.now(UTC)
        if row.last_used_at is None or now - row.last_used_at > _USED_WRITE_INTERVAL:
            await api_key_crud.mark_used(self.db, row)
        return ApiKeyRead.model_validate(row)

    async def get_all(self) -> list[ApiKeyRead]:
        """Every key, the live ones first."""
        return [
            ApiKeyRead.model_validate(k) for k in await api_key_crud.get_all(self.db)
        ]

    async def revoke(self, api_key_id: int) -> ApiKeyRead | None:
        """Stop a key working at once, and cancel what it still has recording."""
        row = await api_key_crud.revoke(self.db, api_key_id)
        if row is None:
            return None
        cancelled = await clip_crud.cancel_recording(
            self.db, api_key_id, datetime.now(UTC)
        )
        logger.info(
            "API key revoked",
            extra={"key_prefix": row.key_prefix, "events_cancelled": cancelled},
        )
        return ApiKeyRead.model_validate(row)
