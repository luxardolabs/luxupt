"""Dependencies of the JSON API: the caller's key, and the services its routes call."""

from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import Depends, Header, HTTPException, Request, Response, status
from fastapi.routing import APIRoute
from limits import parse

from app.core import config
from app.schemas.api_key_schema import ApiKeyRead
from app.services.core.api_key_core_service import ApiKeyCoreService
from app.services.core.clip_core_service import ClipCoreService
from app.web.deps import DbSession
from app.web.rate_limit import limiter

API_RATE = f"{config.API_KEY_RATE_LIMIT} per minute"


def _key_required() -> HTTPException:
    """The one answer to a missing, wrong or revoked key."""
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="A valid API key is required",
        headers={"WWW-Authenticate": "Bearer"},
    )


class KeyFirstRoute(APIRoute):
    """A route that refuses a request with no key before it reads the body."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """FastAPI parses a body before any dependency runs, so this check comes before both."""
        handle = super().get_route_handler()

        async def key_first(request: Request) -> Response:
            if not request.headers.get("Authorization"):
                raise _key_required()
            return await handle(request)

        return key_first


@limiter.limit(API_RATE)
async def require_api_key(
    request: Request,
    db: DbSession,
    authorization: Annotated[str | None, Header()] = None,
) -> ApiKeyRead:
    """The live key in `Authorization: Bearer <key>`, or a 401.

    The limit is on this check, not on the routes: it counts refused keys too, so they cannot be
    guessed freely (FLEET-RATE-LIMIT-STANDARD section 3). A valid key has the same limit of its own,
    so its holder gains nothing by changing address.
    """
    scheme, _, token = (authorization or "").partition(" ")
    key = (
        await ApiKeyCoreService(db).verify(token.strip())
        if scheme.lower() == "bearer"
        else None
    )
    if key is None:
        raise _key_required()
    if not limiter.limiter.hit(parse(API_RATE), "api_key", str(key.id)):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests with this key",
            headers={"Retry-After": "60"},
        )
    return key


async def get_clip_service(db: DbSession) -> ClipCoreService:
    """Get clip service instance."""
    return ClipCoreService(db)


ApiKeyDep = Annotated[ApiKeyRead, Depends(require_api_key)]
ClipServiceDep = Annotated[ClipCoreService, Depends(get_clip_service)]
