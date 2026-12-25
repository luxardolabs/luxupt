"""Camera service for camera management business logic."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.crud import camera_crud
from app.models.camera_model import Camera
from app.schemas.camera_schema import CameraRead
from app.services.core._protect_calls_durable import (
    read_active_cameras,
    read_camera,
    read_camera_by_safe_name,
    write_capability_detection,
)


class CameraCoreService:
    """Service for camera management operations."""

    def __init__(self, db: AsyncSession):
        """Initialize with database session."""
        self.db = db

    async def get_by_safe_name(self, safe_name: str) -> CameraRead | None:
        """Get a camera by its safe name."""
        camera = await camera_crud.get_by_safe_name(self.db, safe_name)
        return CameraRead.model_validate(camera) if camera else None

    async def get_by_id(self, camera_id: str) -> CameraRead | None:
        """Get a camera by its UniFi camera ID."""
        camera = await camera_crud.get_by_camera_id(self.db, camera_id)
        return CameraRead.model_validate(camera) if camera else None

    async def get_active(self) -> list[CameraRead]:
        """Get all active cameras."""
        return [
            CameraRead.model_validate(c) for c in await camera_crud.get_active(self.db)
        ]

    async def get_inactive(self) -> list[CameraRead]:
        """Get all inactive (disabled) cameras."""
        rows = await camera_crud.get_inactive(self.db)
        return [CameraRead.model_validate(c) for c in rows]

    async def get_all(self, limit: int = config.MAX_PAGE_SIZE) -> list[CameraRead]:
        """Get all cameras."""
        rows = await camera_crud.get_multi(self.db, limit=limit)
        return [CameraRead.model_validate(c) for c in rows]

    async def get_connected(self) -> list[Camera]:
        """Get all connected cameras."""
        return await camera_crud.get_connected(self.db)

    async def get_stats(
        self,
        camera_id: str,
        *,
        global_intervals: list[int] | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
    ) -> dict[str, Any]:
        """Get statistics for a camera."""
        return await camera_crud.get_camera_stats(
            self.db,
            camera_id,
            global_intervals=global_intervals,
            latitude=latitude,
            longitude=longitude,
        )

    async def get_stats_bulk(
        self,
        camera_ids: list[str],
        *,
        global_intervals: list[int] | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Get statistics for many cameras at once, keyed by camera_id."""
        cameras = await camera_crud.get_by_camera_ids(self.db, camera_ids)
        return await camera_crud.get_camera_stats_bulk(
            self.db,
            cameras,
            global_intervals=global_intervals,
            latitude=latitude,
            longitude=longitude,
        )

    async def update_settings(
        self, camera_id: str, settings: dict[str, Any]
    ) -> CameraRead | None:
        """Update camera settings."""
        camera = await camera_crud.get_by_camera_id(self.db, camera_id)
        if not camera:
            return None
        updated = await camera_crud.update(self.db, db_obj=camera, obj_in=settings)
        return CameraRead.model_validate(updated)

    async def update_capability_detection(
        self,
        camera_id: str,
        *,
        api_max_resolution: str | None = None,
        rtsp_max_resolution: str | None = None,
        recommended_method: str | None = None,
    ) -> CameraRead | None:
        """Update capability detection results for a camera."""
        camera = await camera_crud.update_capability_detection(
            self.db,
            camera_id,
            api_max_resolution=api_max_resolution,
            rtsp_max_resolution=rtsp_max_resolution,
            recommended_method=recommended_method,
        )
        return CameraRead.model_validate(camera) if camera else None

    # Owned reads and writes for a request that calls a camera or Protect in between: each
    # commits before it returns, so the call runs with no transaction open. They do NOT use
    # this service's session.

    async def get_active_owned(self) -> list[CameraRead]:
        """get_active, read in its own committed transaction."""
        return await read_active_cameras()

    async def get_by_id_owned(self, camera_id: str) -> CameraRead | None:
        """get_by_id, read in its own committed transaction."""
        return await read_camera(camera_id)

    async def get_by_safe_name_owned(self, safe_name: str) -> CameraRead | None:
        """get_by_safe_name, read in its own committed transaction."""
        return await read_camera_by_safe_name(safe_name)

    async def update_capability_detection_owned(
        self,
        camera_id: str,
        *,
        api_max_resolution: str | None = None,
        rtsp_max_resolution: str | None = None,
        recommended_method: str | None = None,
    ) -> CameraRead | None:
        """update_capability_detection, in its own committed transaction."""
        return await write_capability_detection(
            camera_id,
            api_max_resolution=api_max_resolution,
            rtsp_max_resolution=rtsp_max_resolution,
            recommended_method=recommended_method,
        )

    async def get_cameras_for_interval(self, interval: int) -> list[Camera]:
        """Get cameras enabled for a specific interval."""
        return await camera_crud.get_cameras_for_interval(self.db, interval)

    async def update_status(
        self,
        camera_id: str,
        *,
        is_connected: bool | None = None,
        is_recording: bool | None = None,
        state: str | None = None,
    ) -> Camera | None:
        """Update camera status fields."""
        return await camera_crud.update_status(
            self.db,
            camera_id,
            is_connected=is_connected,
            is_recording=is_recording,
            state=state,
        )

    async def set_first_discovered(self, camera_id: str) -> Camera | None:
        """Set the first_discovered_at timestamp if not already set."""
        return await camera_crud.set_first_discovered(self.db, camera_id)

    async def count(self) -> int:
        """Count total cameras."""
        return await camera_crud.count(self.db)

    async def delete(self, camera_id: str) -> bool:
        """Delete a camera by its UniFi camera ID.

        Related captures and timelapses will have their camera_db_id set to NULL.
        Files on disk are NOT deleted.

        Returns True if camera was deleted, False if not found.
        """
        return await camera_crud.delete_by_camera_id(self.db, camera_id)


async def get_camera_service(db: AsyncSession) -> CameraCoreService:
    """Factory function to create CameraCoreService instance."""
    return CameraCoreService(db)
