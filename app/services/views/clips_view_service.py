"""Clips view service: the clip browser and the form that saves one by hand."""

import logging
from pathlib import Path
from typing import Any

from fastapi import Request
from pydantic import ValidationError

from app.core import config
from app.models.enum_model import ClipStatus
from app.schemas.clip_schema import ClipTrigger
from app.schemas.pagination_schema import build_pagination
from app.schemas.settings_form_schema import ClipSettingsForm
from app.services.core.camera_core_service import CameraCoreService
from app.services.core.clip_core_service import ClipCoreService, ClipRefusedError
from app.services.views._settings_validation import validation_message
from app.utils.route_paths import route_paths

logger = logging.getLogger(__name__)

PER_PAGE = 25
_STATUS_COLORS = {
    ClipStatus.PENDING: "default",
    ClipStatus.EXPORTING: "info",
    ClipStatus.COMPLETED: "success",
    ClipStatus.FAILED: "danger",
}
_STATUS_LABELS = {
    ClipStatus.PENDING: "Waiting",
    ClipStatus.EXPORTING: "Saving",
    ClipStatus.COMPLETED: "Saved",
    ClipStatus.FAILED: "Failed",
}


class ClipsViewService:
    """Prepares the clip pages."""

    def __init__(
        self,
        clip_service: ClipCoreService,
        camera_service: CameraCoreService,
        request: Request,
    ):
        """Initialize with core services, and the request URLs are resolved through."""
        self.path = route_paths(request.app)
        self.clip_service = clip_service
        self.camera_service = camera_service

    async def get_clips_context(
        self, *, camera_id: str | None, status: ClipStatus | None, page: int
    ) -> dict[str, Any]:
        """The clip list, its filters and the events still recording."""
        total = await self.clip_service.count_clips(camera_id=camera_id, status=status)
        pagination = build_pagination(page=page, per_page=PER_PAGE, total=total)
        clips = await self.clip_service.list_clips(
            camera_id=camera_id,
            status=status,
            skip=(pagination.page - 1) * PER_PAGE,
            limit=PER_PAGE,
        )
        return {
            "clip_rows": [
                {
                    "clip": c,
                    "status_label": _STATUS_LABELS[c.status],
                    "status_color": _STATUS_COLORS[c.status],
                    "is_saved": c.status == ClipStatus.COMPLETED,
                    "can_delete": c.status != ClipStatus.EXPORTING,
                    "row_id": f"clip-{c.clip_id}",
                    "view_url": str(
                        self.path("clips.clip_lightbox", clip_id=c.clip_id)
                    ),
                    "video_url": str(self.path("clips.serve_clip", clip_id=c.clip_id)),
                    "delete_url": str(
                        self.path("clips.delete_clip", clip_id=c.clip_id)
                    ),
                }
                for c in clips
            ],
            "recording_events": await self.clip_service.list_recording(),
            "pagination": pagination,
            "query_params": {"camera_id": camera_id, "status": status},
            "filters": {"camera_id": camera_id, "status": status},
            "camera_options": await self._camera_options(),
            "status_options": [
                {"value": s.value, "label": label}
                for s, label in _STATUS_LABELS.items()
            ],
            "clip_retention_days": await self.clip_service.get_clip_retention_days(),
            "clip_settings_url": str(self.path("clips.clip_settings_panel")),
            "list_url": str(self.path("clips.clips_list_partial")),
            "create_url": str(self.path("clips.create_clip_panel")),
            "setup_url": f"{self.path('api_keys.keys_page')}#home-assistant",
        }

    async def _camera_options(self) -> list[dict[str, str]]:
        """The active cameras as select options."""
        return [
            {"value": c.camera_id, "label": c.name}
            for c in await self.camera_service.get_active()
        ]

    async def get_create_context(self) -> dict[str, Any]:
        """The form that saves a clip by hand."""
        return {
            "camera_options": await self._camera_options(),
            "past_minutes": min(
                config.CLIP_DEFAULT_PAST_MINUTES, config.CLIP_MAX_MINUTES
            ),
            "future_minutes": min(
                config.CLIP_DEFAULT_FUTURE_MINUTES, config.CLIP_MAX_MINUTES
            ),
            "clip_post_url": str(self.path("clips.create_clip")),
        }

    async def create_clip(
        self, *, identifier: str, camera_id: str, past_minutes: int, future_minutes: int
    ) -> tuple[dict[str, Any], int]:
        """Save a clip by hand. Returns (result context, status code)."""
        try:
            trigger = ClipTrigger(
                identifier=identifier,
                past_minutes=past_minutes,
                future_minutes=future_minutes,
                cameras=[camera_id] if camera_id else "all",
            )
            await self.clip_service.trigger(None, trigger)
        except ValidationError:
            return self._result(
                f"Give the clip a name, and minutes from 0 to {config.CLIP_MAX_MINUTES}"
            ), 400
        except ClipRefusedError as exc:
            return self._result(str(exc)), 400
        return self._result(None), 200

    def _result(self, error: str | None) -> dict[str, Any]:
        """What the form's result shows; a success reloads the list."""
        return {
            "error": error,
            "clips_list_url": str(self.path("clips.clips_list_partial")),
        }

    async def get_clip_settings_context(self) -> dict[str, Any]:
        """The clip settings panel."""
        return {
            "clip_retention_days": await self.clip_service.get_clip_retention_days(),
            "save_url": str(self.path("clips.save_clip_settings")),
        }

    async def save_clip_settings(
        self, *, clip_retention_days: str, confirmed_days: str, updated_by: str
    ) -> tuple[dict[str, Any], int]:
        """Save the clip settings: (result context, status code). A limit that deletes clips kept
        until now is saved only once the administrator has agreed to that very limit."""
        context: dict[str, Any] = {"error": None, "clips_deleted": 0}
        try:
            form = ClipSettingsForm.model_validate(
                {
                    "clip_retention_days": clip_retention_days,
                    "confirmed_days": confirmed_days,
                }
            )
        except ValidationError as exc:
            return {**context, "error": validation_message(exc)}, 400
        context["clip_retention_days"] = form.clip_retention_days
        if form.confirmed_days != form.clip_retention_days:
            clips_deleted = await self.clip_service.count_clips_deleted_by(
                form.clip_retention_days
            )
            if clips_deleted:
                return {**context, "clips_deleted": clips_deleted}, 409
        await self.clip_service.set_clip_retention_days(form.clip_retention_days)
        logger.info(
            "Clip settings updated",
            extra={
                "clip_retention_days": form.clip_retention_days,
                "updated_by": updated_by,
            },
        )
        return context, 200

    async def get_lightbox_context(self, clip_id: str) -> dict[str, Any] | None:
        """The player for one saved clip."""
        clip = await self.clip_service.get_clip(clip_id)
        if clip is None or clip.status != ClipStatus.COMPLETED:
            return None
        return {
            "clip": clip,
            "video_url": str(self.path("clips.serve_clip", clip_id=clip_id)),
        }

    async def get_clip_file(self, clip_id: str) -> tuple[str, str] | None:
        """(path, download name) of a saved clip whose file is there."""
        file_path = await self.clip_service.get_clip_path(clip_id)
        return (file_path, Path(file_path).name) if file_path else None

    async def delete_clip(self, clip_id: str, deleted_by: str) -> bool:
        """Delete a clip and log who did."""
        deleted = await self.clip_service.delete_clip(clip_id)
        if deleted:
            logger.info(
                "Clip deleted", extra={"clip_id": clip_id, "deleted_by": deleted_by}
            )
        return deleted
