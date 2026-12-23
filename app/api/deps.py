"""Dependencies of the JSON API: the caller's key, and the services its routes call."""

from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import Depends, Header, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from limits import parse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core import config
from app.db.database import get_db_context
from app.schemas.api_key_schema import ApiKeyRead
from app.services.core.api_key_core_service import ApiKeyCoreService
from app.services.core.clip_core_service import ClipCoreService
from app.web.deps import DbSession
from app.web.rate_limit import limiter

API_RATE = f"{config.API_KEY_RATE_LIMIT} per minute"


@limiter.limit(API_RATE)
async def refused_key(request: Request) -> HTTPException:
    """The one answer to a missing, wrong or revoked key, limited per address.

    Only refusals count against an address, so nobody without a key can use up the requests of a
    caller that has one (FLEET-RATE-LIMIT-STANDARD section 3).
    """
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="A valid API key is required",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _token(authorization: str | None) -> str | None:
    """The bearer token in an Authorization header, when it has one."""
    scheme, _, token = (authorization or "").partition(" ")
    return token.strip() or None if scheme.lower() == "bearer" else None


async def _checked_key(
    request: Request, db: AsyncSession, token: str | None
) -> ApiKeyRead:
    """The live key a token is, held to its own request limit."""
    key = await ApiKeyCoreService(db).verify(token) if token else None
    if key is None:
        raise await refused_key(request)
    if not limiter.limiter.hit(parse(API_RATE), "api_key", str(key.id)):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests with this key",
            headers={"Retry-After": "60"},
        )
    return key


async def require_api_key(
    request: Request,
    db: DbSession,
    authorization: Annotated[str | None, Header()] = None,
) -> ApiKeyRead:
    """The live key in `Authorization: Bearer <key>`: a parameter, so the published spec has it."""
    request.state.api_key_checked = True
    return await _checked_key(request, db, _token(authorization))


class KeyFirstRoute(APIRoute):
    """A route that answers for the key before the body.

    FastAPI parses a body before any dependency runs, so a request with no key would be read, and a
    broken body would be answered, before `require_api_key` saw it.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Refuse a missing key unread, and a wrong one whatever its body."""
        handle = super().get_route_handler()

        async def key_first(request: Request) -> Response:
            token = _token(request.headers.get("Authorization"))
            if token is None:
                raise await refused_key(request)
            try:
                return await handle(request)
            # Starlette's class: FastAPI raises that one, not its own, for an unreadable body.
            except RequestValidationError, StarletteHTTPException:
                if not getattr(request.state, "api_key_checked", False):
                    # The body could not be read as JSON, so no dependency ran and no session is
                    # open. The key is still checked and counted, before the body is answered for.
                    async with get_db_context() as db:
                        await _checked_key(request, db, token)
                raise

        return key_first


async def get_clip_service(db: DbSession) -> ClipCoreService:
    """Get clip service instance."""
    return ClipCoreService(db)


ApiKeyDep = Annotated[ApiKeyRead, Depends(require_api_key)]
ClipServiceDep = Annotated[ClipCoreService, Depends(get_clip_service)]
