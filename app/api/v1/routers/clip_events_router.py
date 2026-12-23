"""Clip events: save footage from around a trigger. Every route needs an API key."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status

from app.api.deps import ApiKeyDep, ClipServiceDep, KeyFirstRoute
from app.schemas.clip_schema import (
    ClipCancel,
    ClipEventList,
    ClipEventOut,
    ClipTrigger,
    Identifier,
)
from app.schemas.envelope_schema import DataResponse
from app.services.core.clip_core_service import (
    CameraNotAllowedError,
    ClipRefusedError,
    TooManyEventsError,
)

router = APIRouter(tags=["clip-events"], route_class=KeyFirstRoute)


@router.post(
    "", name="api.trigger_clip_event", response_model=DataResponse[ClipEventOut]
)
async def trigger_clip_event(
    key: ApiKeyDep, service: ClipServiceDep, trigger: ClipTrigger
) -> DataResponse[ClipEventOut]:
    """Open an event, or extend the one recording under the same identifier."""
    try:
        event = await service.trigger(key, trigger)
    except CameraNotAllowedError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except TooManyEventsError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except ClipRefusedError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return DataResponse(data=service.answer(event))


@router.post(
    "/cancel", name="api.cancel_clip_event", response_model=DataResponse[ClipEventOut]
)
async def cancel_clip_event(
    key: ApiKeyDep, service: ClipServiceDep, cancel: ClipCancel
) -> DataResponse[ClipEventOut]:
    """Cancel this key's recording event. Nothing is saved from it."""
    event = await service.cancel(key, cancel.identifier)
    if event is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No event is recording")
    return DataResponse(data=service.answer(event))


@router.get("", name="api.list_clip_events", response_model=DataResponse[ClipEventList])
async def list_clip_events(
    key: ApiKeyDep,
    service: ClipServiceDep,
    identifier: Annotated[Identifier | None, Query()] = None,
) -> DataResponse[ClipEventList]:
    """This key's own recent events, newest first, with how each clip went."""
    return DataResponse(
        data=ClipEventList(events=await service.answers(key, identifier))
    )
