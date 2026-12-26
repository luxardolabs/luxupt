"""Pydantic schemas for BackupSettings operations."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class BackupSettingsRead(BaseModel):
    """Schema for reading BackupSettings."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    retention: int
    interval: int
    backup_dir: str
    # None for the defaults that stand in for a missing row
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @property
    def enabled(self) -> bool:
        """Backups are enabled when any are retained (retention > 0)."""
        return self.retention > 0
