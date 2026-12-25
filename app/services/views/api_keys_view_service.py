"""API keys view service: the page that creates and revokes them."""

from typing import Any

from fastapi import Request

from app.services.core.api_key_core_service import ApiKeyCoreService
from app.services.core.camera_core_service import CameraCoreService
from app.services.views._system_tabs import system_tabs
from app.utils.route_paths import route_paths

MAX_NAME_LENGTH = 64


class ApiKeysViewService:
    """Prepares the API key pages."""

    def __init__(
        self,
        api_key_service: ApiKeyCoreService,
        camera_service: CameraCoreService,
        request: Request,
    ):
        """Initialize with core services, and the request URLs are resolved through."""
        self.path = route_paths(request.app)
        # The path only: the page adds the address the browser has open, since behind a proxy the
        # server may not know its own scheme or port.
        self.trigger_path = str(self.path("api.trigger_clip_event"))
        self.api_key_service = api_key_service
        self.camera_service = camera_service

    async def get_keys_context(self) -> dict[str, Any]:
        """Every key, with the cameras it covers by name."""
        cameras = await self.camera_service.get_active()
        names = {c.camera_id: c.name for c in cameras}
        return {
            "cameras": cameras,
            "trigger_path": self.trigger_path,
            "tabs": system_tabs(self.path, session_is_admin=True),
            "key_form_url": str(self.path("api_keys.key_form_panel")),
            "key_rows": [
                {
                    "key": k,
                    "cameras": "All cameras"
                    if k.all_cameras
                    else ", ".join(names.get(c, c) for c in k.camera_ids),
                    "revoke_url": None
                    if k.revoked_at
                    else str(self.path("api_keys.revoke_key", api_key_id=str(k.id))),
                }
                for k in await self.api_key_service.get_all()
            ],
        }

    async def get_form_context(self) -> dict[str, Any]:
        """The new key form."""
        return {
            "cameras": await self.camera_service.get_active(),
            "key_post_url": str(self.path("api_keys.create_key")),
        }

    async def create_key(
        self, *, name: str, all_cameras: bool, camera_ids: list[str]
    ) -> tuple[dict[str, Any], int]:
        """Create a key. The answer is the only place the whole key is ever shown."""
        name = name.strip()
        known = {c.camera_id for c in await self.camera_service.get_active()}
        error = None
        if not name or len(name) > MAX_NAME_LENGTH or not name.isprintable():
            error = f"Name the key, in up to {MAX_NAME_LENGTH} characters"
        elif not all_cameras and not camera_ids:
            error = "Choose at least one camera, or all of them"
        elif not all_cameras and not set(camera_ids) <= known:
            error = "One of those cameras does not exist"
        if error:
            return {
                "error": error,
                "token": None,
                "keys_list_url": None,
                "trigger_path": None,
            }, 400
        _, token = await self.api_key_service.issue(
            name=name, all_cameras=all_cameras, camera_ids=camera_ids
        )
        return {
            "error": None,
            "token": token,
            "keys_list_url": str(self.path("api_keys.keys_list_partial")),
            "trigger_path": self.trigger_path,
        }, 200

    async def revoke_key(self, api_key_id: int) -> dict[str, Any] | None:
        """Revoke a key and re-render the list; None when there is no such key."""
        if await self.api_key_service.revoke(api_key_id) is None:
            return None
        return await self.get_keys_context()
