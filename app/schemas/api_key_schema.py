"""Schemas for API keys. None of them carries the stored hash."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class ApiKeyCreate(BaseModel):
    """What the stored row of a new key holds."""

    name: str
    key_prefix: str
    key_hash: str
    all_cameras: bool
    camera_ids: list[str]


class ApiKeyRead(BaseModel):
    """A key as the app and its pages see it."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    key_prefix: str
    all_cameras: bool
    camera_ids: list[str]
    last_used_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime

    def allows(self, camera_id: str) -> bool:
        """Whether this key may save footage from a camera."""
        return self.all_cameras or camera_id in self.camera_ids
