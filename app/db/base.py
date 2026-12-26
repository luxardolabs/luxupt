"""SQLAlchemy base classes and mixins."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import MetaData, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.db.naming_convention import NAMING_CONVENTION
from app.db.types import UtcDateTime


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy models."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)

    if TYPE_CHECKING:
        # Every concrete model declares `id: Mapped[int]` (primary key). Declaring it here — under
        # TYPE_CHECKING only, so SQLAlchemy never maps it at runtime — lets generic `ModelType: Base`
        # code (e.g. CRUDBase.get) reference `model.id` with real types instead of a `cast` hack.
        id: Mapped[int]


class TimestampMixin:
    """Mixin that adds created_at and updated_at timestamp columns."""

    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime,
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime,
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


def with_column_defaults[ModelT: Base](obj: ModelT) -> ModelT:
    """Apply the model's column defaults to a TRANSIENT (never-inserted) instance.

    SQLAlchemy resolves ``default=`` at INSERT time, so an object built in memory has
    ``None`` in every defaulted column until it is flushed. A read path that must return
    settings WITHOUT writing (fw.state_changing_get -- a GET must not mutate) therefore has
    to fill them itself, or the caller gets None where it expects a real value. The timestamps
    are the database's own defaults, so they get the time now.
    """
    now = datetime.now(UTC)
    for column in obj.__table__.columns:
        if getattr(obj, column.name, None) is not None:
            continue
        if column.default is None:
            if column.server_default is not None and isinstance(
                column.type, UtcDateTime
            ):
                setattr(obj, column.name, now)
            continue
        arg = column.default.arg
        setattr(obj, column.name, arg(None) if callable(arg) else arg)
    return obj
