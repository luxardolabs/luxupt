"""API keys: the credential a machine caller (Home Assistant, a script) presents."""

from datetime import datetime

from sqlalchemy import Boolean, Integer, String, false
from sqlalchemy.dialects.sqlite import JSON
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin
from app.db.types import UtcDateTime


class ApiKey(Base, TimestampMixin):
    """One caller's key. The secret is shown once and only its hash is stored."""

    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    # The public half: finds the row, and names the key on the page and in the log.
    key_prefix: Mapped[str] = mapped_column(
        String(16), unique=True, nullable=False, index=True
    )
    # SHA-256 of a 256-bit random secret: nothing guessable to slow down with a password hash.
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # Every camera, or only the ones listed.
    all_cameras: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    camera_ids: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)

    def __repr__(self) -> str:
        return f"<ApiKey(id={self.id}, name={self.name}, prefix={self.key_prefix})>"
