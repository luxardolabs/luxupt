"""Schemas for removing old history."""

from datetime import date

from pydantic import BaseModel


class PruneCounts(BaseModel):
    """What is older than a day, or what a removal of it removed."""

    before: date
    captures: int = 0
    captures_size: int = 0
    images: int = 0
    activities: int = 0
