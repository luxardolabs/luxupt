"""What the backup service is doing, or how its latest backup ended."""

from pydantic import BaseModel

from app.models.enum_model import JobStatus


class BackupRunRead(BaseModel):
    """One database backup, as the backup panel shows it."""

    # RUNNING, COMPLETED or FAILED.
    status: JobStatus
    # The file inside the output folder, once it is complete.
    file: str = ""
    size: int = 0
    # Why it failed, in words that are safe to show.
    problem: str = ""
