"""Dependencies of the JSON API: the caller's key, and the services its routes call."""

from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request, status

from app.core import config
from app.schemas.api_key_schema import ApiKeyRead
from app.services.core.api_key_core_service import ApiKeyCoreService
from app.services.core.clip_core_service import ClipCoreService
from app.web.deps import DbSession
from app.web.rate_limit import limiter


@limiter.limit(f"{config.API_KEY_RATE_LIMIT} per minute")
async def require_api_key(
    request: Request,
    db: DbSession,
    authorization: Annotated[str | None, Header()] = None,
) -> ApiKeyRead:
    """The live key in `Authorization: Bearer <key>`, or a 401.

    The limit is on this check, not on the routes: it counts refused keys too, so they cannot be
    guessed freely (FLEET-RATE-LIMIT-STANDARD section 3).
    """
    scheme, _, token = (authorization or "").partition(" ")
    key = (
        await ApiKeyCoreService(db).verify(token.strip())
        if scheme.lower() == "bearer"
        else None
    )
    if key is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A valid API key is required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return key


async def get_clip_service(db: DbSession) -> ClipCoreService:
    """Get clip service instance."""
    return ClipCoreService(db)


ApiKeyDep = Annotated[ApiKeyRead, Depends(require_api_key)]
ClipServiceDep = Annotated[ClipCoreService, Depends(get_clip_service)]
