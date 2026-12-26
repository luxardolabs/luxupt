"""Pydantic schemas for Job operations."""

from datetime import date, datetime, time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models.enum_model import COMBINED_JOB_TYPES, JobStatus, JobType
from app.utils.timezones import business_day


class JobBase(BaseModel):
    """Base schema for Job data."""

    title: str = Field(..., max_length=255)
    camera_safe_name: str = Field(..., max_length=255)
    target_date: date
    interval: int
    keep_images: bool = True


class JobCreate(JobBase):
    """Schema for creating a new Job."""

    camera_id: str | None = Field(default=None, max_length=64)


class JobUpdate(BaseModel):
    """Schema for updating a Job."""

    status: JobStatus | None = None
    progress: float | None = None
    message: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = None
    output_file: str | None = Field(default=None, max_length=512)
    result_details: dict[str, Any] | None = None


class JobRead(JobBase):
    """Schema for reading Job data."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    job_id: str = Field(..., max_length=36)
    camera_id: str | None = Field(default=None, max_length=64)
    job_type: JobType
    start_at: datetime | None = None
    end_at: datetime | None = None
    daily_window_start: time | None = None
    daily_window_end: time | None = None
    status: JobStatus
    progress: float
    message: str | None = None
    current_frame: int = 0
    total_frames: int = 0
    current_image: str | None = Field(default=None, max_length=512)
    pid: int | None = None
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = None
    output_file: str | None = Field(default=None, max_length=512)
    result_details: dict[str, Any] | None = None

    @property
    def days(self) -> str:
        """The day the video is of, or its first and last day."""
        if self.job_type in COMBINED_JOB_TYPES and self.end_at:
            return f"{self.target_date} to {business_day(self.end_at)}"
        return str(self.target_date)
