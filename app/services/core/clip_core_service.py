"""Clips: open or extend a trigger's window, cancel it, close it, and read what was saved.

A trigger opens an event from `past_minutes` ago to `future_minutes` from now. Another trigger with
the same identifier, while the event is recording, moves its end to `future_minutes` after THAT
trigger. Protect records throughout: the app only decides which stretch to export once it is over,
so a restart in between loses nothing.
"""

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.crud.clip_crud import clip_crud
from app.db.post_commit import after_commit
from app.models.clip_model import Clip, ClipEvent
from app.models.enum_model import ClipEventStatus, ClipStatus
from app.schemas.api_key_schema import ApiKeyRead
from app.schemas.clip_schema import (
    ClipEventOut,
    ClipEventRead,
    ClipOut,
    ClipRead,
    ClipTrigger,
)
from app.services.core._path_security import is_safe_clip_path

logger = logging.getLogger(__name__)

# Protect needs about a minute before footage can be exported from its recordings.
RECORDING_LAG = timedelta(seconds=60)


class ClipRefusedError(Exception):
    """A trigger the rules refuse. Its text is for the caller."""


class CameraNotAllowedError(ClipRefusedError):
    """The key does not cover a camera the trigger names."""


class UnknownCameraError(ClipRefusedError):
    """The trigger names a camera this install does not have."""


class EmptyWindowError(ClipRefusedError):
    """The trigger asks for no footage at all."""


class TooManyEventsError(ClipRefusedError):
    """The caller already has as many events recording as it may."""


class ClipCoreService:
    """The rules of clip events, shared by the JSON API, the web pages and the worker."""

    def __init__(self, db: AsyncSession):
        """Initialize with database session."""
        self.db = db

    async def _resolve_cameras(
        self, key: ApiKeyRead | None, trigger: ClipTrigger
    ) -> tuple[bool, list[str]]:
        """(every camera, the camera ids) a trigger asks for, held to what the key allows."""
        if trigger.cameras is None or trigger.cameras == "all":
            if key is None or key.all_cameras:
                return True, []
            return False, list(key.camera_ids)
        wanted = list(dict.fromkeys(trigger.cameras))
        # The key first: a refused caller is not told which other cameras exist.
        if key is not None and not all(key.allows(c) for c in wanted):
            raise CameraNotAllowedError("This key does not allow one of those cameras")
        known = {c.camera_id for c in await clip_crud.cameras_by_id(self.db, wanted)}
        if len(known) != len(wanted):
            raise UnknownCameraError("One of those cameras does not exist")
        return False, wanted

    async def trigger(
        self, key: ApiKeyRead | None, trigger: ClipTrigger, now: datetime | None = None
    ) -> ClipEventRead:
        """Open an event, or extend the one recording under this identifier."""
        now = now or datetime.now(UTC)
        api_key_id = key.id if key else None
        past = trigger.past_minutes
        future = trigger.future_minutes
        past = config.CLIP_DEFAULT_PAST_MINUTES if past is None else past
        future = config.CLIP_DEFAULT_FUTURE_MINUTES if future is None else future
        if past == 0 and future == 0:
            raise EmptyWindowError("past_minutes and future_minutes are both 0")
        event = await clip_crud.get_recording_for_update(
            self.db, api_key_id=api_key_id, identifier=trigger.identifier
        )
        if event is not None and event.end_at <= now:
            # Its window passed before the worker closed it: this trigger is a new event.
            await self.close(event)
            event = None
        if event is not None:
            return await self._extend(
                event, key, trigger, now + timedelta(minutes=future)
            )

        all_cameras, camera_ids = await self._resolve_cameras(key, trigger)
        start_at = now - timedelta(minutes=past)
        event = await clip_crud.open_event(
            self.db,
            api_key_id=api_key_id,
            identifier=trigger.identifier,
            start_at=start_at,
            end_at=self._capped(start_at, now + timedelta(minutes=future)),
            all_cameras=all_cameras,
            camera_ids=camera_ids,
            max_open=config.CLIP_MAX_OPEN_EVENTS,
        )
        if event is None:
            raise TooManyEventsError("Too many events are recording already")
        logger.info("Clip event opened", extra={"event_id": event.event_id})
        return ClipEventRead.model_validate(event)

    async def _extend(
        self,
        event: ClipEvent,
        key: ApiKeyRead | None,
        trigger: ClipTrigger,
        end_at: datetime,
    ) -> ClipEventRead:
        """Move an event's end out, never in, and add any cameras the trigger names."""
        all_cameras, camera_ids = event.all_cameras, list(event.camera_ids)
        if trigger.cameras is not None:
            more_all, more_ids = await self._resolve_cameras(key, trigger)
            all_cameras = all_cameras or more_all
            camera_ids = (
                [] if all_cameras else list(dict.fromkeys([*camera_ids, *more_ids]))
            )
        extended = await clip_crud.extend_event(
            self.db,
            event.event_id,
            end_at=max(event.end_at, self._capped(event.start_at, end_at)),
            all_cameras=all_cameras,
            camera_ids=camera_ids,
        )
        if extended is None:
            raise ClipRefusedError("That event just ended. Trigger it again")
        logger.info(
            "Clip event extended",
            extra={
                "event_id": extended.event_id,
                "trigger_count": extended.trigger_count,
            },
        )
        return ClipEventRead.model_validate(extended)

    @staticmethod
    def _capped(start_at: datetime, end_at: datetime) -> datetime:
        """The end, held to the longest an event may be."""
        return min(end_at, start_at + timedelta(minutes=config.CLIP_MAX_MINUTES))

    async def cancel(
        self, key: ApiKeyRead | None, identifier: str
    ) -> ClipEventRead | None:
        """Cancel the caller's recording event; None when there is none."""
        event = await clip_crud.get_recording_for_update(
            self.db, api_key_id=key.id if key else None, identifier=identifier
        )
        if event is None:
            return None
        event.status = ClipEventStatus.CANCELLED
        event = await clip_crud.save_event(self.db, event)
        logger.info("Clip event cancelled", extra={"event_id": event.event_id})
        return ClipEventRead.model_validate(event)

    async def close(self, event: ClipEvent) -> int:
        """End an event's window and queue one clip per camera. Returns how many."""
        cameras = await clip_crud.cameras_by_id(
            self.db, None if event.all_cameras else event.camera_ids
        )
        clips = [
            Clip(
                event_id=event.event_id,
                identifier=event.identifier,
                camera_id=camera.camera_id,
                camera_name=camera.name,
                camera_safe_name=camera.safe_name,
                start_at=event.start_at,
                end_at=event.end_at,
                next_attempt_at=event.end_at + RECORDING_LAG,
            )
            for camera in cameras
        ]
        event.status = ClipEventStatus.CLOSED
        await clip_crud.add_clips(self.db, clips)
        logger.info(
            "Clip event closed",
            extra={"event_id": event.event_id, "clips": len(clips)},
        )
        return len(clips)

    async def close_due(self, now: datetime) -> int:
        """Close every event whose window has passed. Returns how many."""
        due = await clip_crud.list_due_events(self.db, now)
        for event in due:
            await self.close(event)
        return len(due)

    async def answers(
        self, key: ApiKeyRead, identifier: str | None = None
    ) -> list[ClipEventOut]:
        """A key's own recent events with their clips, as the API answers them."""
        events = await clip_crud.list_events(
            self.db, api_key_id=key.id, identifier=identifier
        )
        clips = await clip_crud.clips_of(self.db, [e.event_id for e in events])
        return [
            self.answer(
                ClipEventRead.model_validate(e),
                [ClipRead.model_validate(c) for c in clips if c.event_id == e.event_id],
            )
            for e in events
        ]

    @staticmethod
    def answer(
        event: ClipEventRead, clips: list[ClipRead] | None = None
    ) -> ClipEventOut:
        """One event as the API answers it."""
        remaining = (event.end_at - datetime.now(UTC)).total_seconds()
        recording = event.status == ClipEventStatus.RECORDING
        return ClipEventOut(
            event_id=event.event_id,
            identifier=event.identifier,
            status=event.status,
            start_at=event.start_at,
            end_at=event.end_at,
            remaining_seconds=max(0, int(remaining)) if recording else 0,
            trigger_count=event.trigger_count,
            cameras="all" if event.all_cameras else event.camera_ids,
            clips=[
                ClipOut(
                    clip_id=c.clip_id,
                    camera_id=c.camera_id,
                    status=c.status,
                    error=c.error,
                )
                for c in clips or []
            ],
        )

    async def list_recording(self) -> list[ClipEventRead]:
        """Every event still recording."""
        return [
            ClipEventRead.model_validate(e)
            for e in await clip_crud.list_recording(self.db)
        ]

    async def list_clips(
        self,
        *,
        camera_id: str | None = None,
        status: ClipStatus | None = None,
        skip: int = 0,
        limit: int = config.DEFAULT_PAGE_SIZE,
    ) -> list[ClipRead]:
        """Clips matching the filters, newest first."""
        rows = await clip_crud.list_clips(
            self.db, camera_id=camera_id, status=status, skip=skip, limit=limit
        )
        return [ClipRead.model_validate(r) for r in rows]

    async def count_clips(
        self, *, camera_id: str | None = None, status: ClipStatus | None = None
    ) -> int:
        """How many clips match the filters."""
        return await clip_crud.count_clips(self.db, camera_id=camera_id, status=status)

    async def get_clip(self, clip_id: str) -> ClipRead | None:
        """One clip."""
        clip = await clip_crud.get_clip(self.db, clip_id)
        return ClipRead.model_validate(clip) if clip else None

    async def delete_clip(self, clip_id: str) -> bool:
        """Delete a clip, then its file once the row's delete is committed."""
        clip = await clip_crud.get_clip(self.db, clip_id)
        if clip is None or clip.status == ClipStatus.EXPORTING:
            return False
        file_path = clip.file_path
        await clip_crud.delete_clip(self.db, clip)
        if file_path is not None and is_safe_clip_path(file_path):
            saved = Path(file_path)
            after_commit(self.db, lambda: saved.unlink(missing_ok=True))
        return True

    async def prune(self, now: datetime) -> int:
        """Delete finished clips past the retention limit. Returns how many."""
        if config.CLIP_RETENTION_DAYS == 0:
            return 0
        before = now - timedelta(days=config.CLIP_RETENTION_DAYS)
        expired = await clip_crud.list_expired(self.db, before)
        for clip in expired:
            await self.delete_clip(clip.clip_id)
        return len(expired)
