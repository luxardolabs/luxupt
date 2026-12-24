"""CaptureTotal SQLAlchemy model."""

from datetime import date

from sqlalchemy import BigInteger, Date, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enum_model import CaptureStatus, str_enum


class CaptureTotal(Base):
    """How many captures one camera, day, interval and status has, and their size.

    The database keeps these rows itself: triggers on `captures` (created by the migration that
    creates this table) change them in the same transaction as every insert, update and delete, so
    they always equal a count of `captures`. Nothing in the app writes them. Pages read counts and
    filter lists here, because `captures` grows by thousands of rows a day and this table by a few.

    A migration that rebuilds `captures` (alembic batch mode) drops its triggers and must create
    them again.
    """

    __tablename__ = "capture_totals"

    camera_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    camera_safe_name: Mapped[str] = mapped_column(String(255), primary_key=True)
    capture_date: Mapped[date] = mapped_column(Date, primary_key=True)
    interval: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False
    )
    status: Mapped[CaptureStatus] = mapped_column(
        str_enum(CaptureStatus), primary_key=True
    )
    captures: Mapped[int] = mapped_column(Integer, nullable=False)
    file_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Tells two equally large sets of captures apart (the delete panel's check)
    timestamp_sum: Mapped[int] = mapped_column(BigInteger, nullable=False)

    def __repr__(self) -> str:
        return f"<CaptureTotal(camera={self.camera_safe_name}, date={self.capture_date}, captures={self.captures})>"
