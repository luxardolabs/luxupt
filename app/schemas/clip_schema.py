"""Schemas for clip events and clips, including the JSON API's request and answers."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
)

from app.core import config
from app.models.enum_model import ClipEventStatus, ClipStatus


def _printable(value: str) -> str:
    """Refuse control characters: the identifier is shown on pages and written to the log."""
    if not value.isprintable():
        raise ValueError("must be printable text")
    return value


def _blank_cameras_to_none(value: object) -> object:
    """A list with no names in it (`[]`, `[""]`) names no camera, as the event manager read it."""
    if isinstance(value, list) and all(
        isinstance(v, str) and not v.strip() for v in value
    ):
        return None
    return value


Identifier = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=64),
    AfterValidator(_printable),
]
CameraId = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)
]
Minutes = Annotated[int, Field(ge=0, le=config.CLIP_MAX_MINUTES)]


class ClipTrigger(BaseModel):
    """A trigger: open an event, or extend the one already recording under this identifier."""

    identifier: Identifier
    past_minutes: Minutes | None = None
    future_minutes: Minutes | None = None
    # Camera ids, or "all" for every camera the key allows. Left out: every camera the key allows
    # on a new event, and no change on one already recording.
    cameras: Annotated[
        Literal["all"] | Annotated[list[CameraId], Field(max_length=200)] | None,
        BeforeValidator(_blank_cameras_to_none),
    ] = None


class ClipCancel(BaseModel):
    """Which recording event to cancel."""

    identifier: Identifier


class ClipEventRead(BaseModel):
    """An event as the app sees it."""

    model_config = ConfigDict(from_attributes=True)

    event_id: str
    identifier: str
    status: ClipEventStatus
    start_at: datetime
    end_at: datetime
    wanted_until: datetime
    trigger_count: int
    all_cameras: bool
    camera_ids: list[str]


class ClipRead(BaseModel):
    """One camera's clip."""

    model_config = ConfigDict(from_attributes=True)

    clip_id: str
    event_id: str
    identifier: str
    camera_id: str
    camera_name: str
    start_at: datetime
    end_at: datetime
    status: ClipStatus
    attempts: int
    error: str | None
    file_size: int | None
    completed_at: datetime | None


class ClipExport(BaseModel):
    """What the worker needs to export one claimed clip."""

    model_config = ConfigDict(from_attributes=True)

    clip_id: str
    camera_id: str
    camera_safe_name: str
    start_at: datetime
    end_at: datetime
    attempts: int


class ClipOut(BaseModel):
    """One camera's clip in an API answer."""

    clip_id: str
    camera_id: str
    status: ClipStatus
    error: str | None


class ClipEventOut(BaseModel):
    """An event in an API answer."""

    event_id: str
    identifier: str
    status: ClipEventStatus
    start_at: datetime
    end_at: datetime
    remaining_seconds: int
    trigger_count: int
    cameras: Literal["all"] | list[str]
    clips: list[ClipOut]


class ClipEventList(BaseModel):
    """A caller's events, newest first."""

    events: list[ClipEventOut]
