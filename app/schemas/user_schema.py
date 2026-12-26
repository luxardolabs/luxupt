"""Pydantic schemas for User operations."""

import hashlib
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class UserCreate(BaseModel):
    """Schema for creating a new User."""

    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1)  # Plaintext password, will be hashed


class UserRead(BaseModel):
    """Schema for reading User data (excludes password)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str = Field(..., max_length=64)
    is_admin: bool
    must_change_password: bool
    last_login_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @property
    def user_fingerprint(self) -> str:
        """Which user a form was opened on: this account, with the name and role the form shows.

        The id alone does not say, because SQLite gives a deleted user's id to the next one. A
        sign-in or a new password leaves it as it was."""
        shown = f"{self.created_at.isoformat()} {self.is_admin} {self.username}"
        return hashlib.sha256(shown.encode()).hexdigest()
