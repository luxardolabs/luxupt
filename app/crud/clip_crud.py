"""CRUD operations for clip events and clips."""

from datetime import datetime, timedelta

from sqlalchemy import Select, and_, exists, func, insert, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.db.dml import execute_rowcount
from app.models.camera_model import Camera
from app.models.clip_model import Clip, ClipEvent
from app.models.enum_model import ClipEventStatus, ClipStatus


class CRUDClip:
    """CRUD operations for clip events and the clips exported from them."""

    async def get_recording_for_update(
        self, db: AsyncSession, *, api_key_id: int | None, identifier: str
    ) -> ClipEvent | None:
        """The caller's event still recording under this identifier, read fresh and locked, so
        two triggers (or a trigger and a cancel) cannot both change it from the same state."""
        await db.flush()
        result = await db.execute(
            select(ClipEvent)
            .where(
                ClipEvent.api_key_id.is_(None)
                if api_key_id is None
                else ClipEvent.api_key_id == api_key_id,
                ClipEvent.identifier == identifier,
                ClipEvent.status == ClipEventStatus.RECORDING,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def extend_event(
        self,
        db: AsyncSession,
        event_id: str,
        *,
        end_at: datetime,
        wanted_until: datetime,
        all_cameras: bool,
        camera_ids: list[str],
    ) -> ClipEvent | None:
        """Extend an event that is still recording, counting the trigger in the same statement."""
        result = await db.execute(
            update(ClipEvent)
            .where(
                ClipEvent.event_id == event_id,
                ClipEvent.status == ClipEventStatus.RECORDING,
            )
            .values(
                end_at=end_at,
                wanted_until=wanted_until,
                all_cameras=all_cameras,
                camera_ids=camera_ids,
                trigger_count=ClipEvent.trigger_count + 1,
            )
            .returning(ClipEvent)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def open_event(
        self,
        db: AsyncSession,
        *,
        api_key_id: int | None,
        identifier: str,
        start_at: datetime,
        end_at: datetime,
        wanted_until: datetime,
        all_cameras: bool,
        camera_ids: list[str],
        now: datetime,
    ) -> ClipEvent | None:
        """Open an event, unless the caller is at one of its limits (then None).

        The limits and the insert are one statement, so no two triggers both take the last place.
        They are: events recording now, minutes waiting to be saved, and minutes saved in a day.
        """
        mine = (
            ClipEvent.api_key_id.is_(None)
            if api_key_id is None
            else ClipEvent.api_key_id == api_key_id
        )
        day_ago = literal(now - timedelta(days=1), ClipEvent.start_at.type)
        ended = func.julianday(ClipEvent.end_at)
        started = func.julianday(ClipEvent.start_at)
        # Rounded: a sum of day fractions lands a hair off the limit it has reached.
        whole = func.round(func.coalesce(func.sum(ended - started), 0) * 24 * 60)
        # Only the part of each event that is inside the last day.
        in_day = func.round(
            func.coalesce(
                func.sum(ended - func.max(started, func.julianday(day_ago))), 0
            )
            * 24
            * 60
        )
        recording = (
            select(func.count(ClipEvent.id))
            .where(
                mine,
                ClipEvent.status == ClipEventStatus.RECORDING,
                ClipEvent.end_at > now,
            )
            .scalar_subquery()
        )
        waiting = (
            select(whole)
            .where(
                mine,
                or_(
                    ClipEvent.status == ClipEventStatus.RECORDING,
                    exists().where(
                        Clip.event_id == ClipEvent.event_id,
                        # Not one held back by a failure (it has an error): a camera offline all
                        # day, or a refused sign-in, would hold the caller at the limit.
                        or_(
                            Clip.status == ClipStatus.EXPORTING,
                            and_(
                                Clip.status == ClipStatus.PENDING, Clip.error.is_(None)
                            ),
                        ),
                    ),
                ),
            )
            .scalar_subquery()
        )
        daily = (
            select(in_day)
            .where(
                mine,
                ClipEvent.status != ClipEventStatus.CANCELLED,
                ClipEvent.end_at > day_ago,
            )
            .scalar_subquery()
        )
        values = {
            "api_key_id": api_key_id,
            "identifier": identifier,
            "status": ClipEventStatus.RECORDING,
            "start_at": start_at,
            "end_at": end_at,
            "wanted_until": wanted_until,
            "all_cameras": all_cameras,
            "camera_ids": camera_ids,
        }
        columns = ClipEvent.__table__.c
        row = select(
            *(literal(value, columns[name].type) for name, value in values.items())
        ).where(
            recording < config.CLIP_MAX_OPEN_EVENTS,
            waiting < config.CLIP_MAX_WAITING_MINUTES,
            # Not `<`: one name triggered without a break fills a day exactly.
            daily <= config.CLIP_MAX_DAILY_MINUTES,
        )
        result = await db.execute(
            insert(ClipEvent).from_select(list(values), row).returning(ClipEvent)
        )
        return result.scalar_one_or_none()

    async def save_event(self, db: AsyncSession, event: ClipEvent) -> ClipEvent:
        """Write an event's changed fields."""
        await db.flush()
        await db.refresh(event)
        return event

    async def cancel_recording(
        self, db: AsyncSession, api_key_id: int, now: datetime
    ) -> int:
        """Cancel every event a key still has recording. Returns how many.

        One whose window has passed is over: its footage is kept, but it does not continue."""
        mine = (
            ClipEvent.api_key_id == api_key_id,
            ClipEvent.status == ClipEventStatus.RECORDING,
        )
        await db.execute(
            update(ClipEvent)
            .where(*mine, ClipEvent.end_at <= now)
            .values(wanted_until=ClipEvent.end_at)
        )
        return await execute_rowcount(
            db,
            update(ClipEvent)
            .where(*mine, ClipEvent.end_at > now)
            .values(status=ClipEventStatus.CANCELLED),
        )

    async def list_events(
        self,
        db: AsyncSession,
        *,
        api_key_id: int,
        identifier: str | None = None,
        limit: int = config.RECENT_ITEMS_LIMIT,
    ) -> list[ClipEvent]:
        """A key's own events, newest first."""
        query = select(ClipEvent).where(ClipEvent.api_key_id == api_key_id)
        if identifier is not None:
            query = query.where(ClipEvent.identifier == identifier)
        result = await db.execute(query.order_by(ClipEvent.id.desc()).limit(limit))
        return list(result.scalars().all())

    async def list_recording(self, db: AsyncSession) -> list[ClipEvent]:
        """Every event still recording, soonest to end first."""
        result = await db.execute(
            select(ClipEvent)
            .where(ClipEvent.status == ClipEventStatus.RECORDING)
            .order_by(ClipEvent.end_at)
            .limit(config.DEFAULT_PAGE_SIZE)
        )
        return list(result.scalars().all())

    async def list_due_events(self, db: AsyncSession, now: datetime) -> list[ClipEvent]:
        """Events whose window has passed and that still wait to be closed."""
        result = await db.execute(
            select(ClipEvent)
            .where(
                ClipEvent.status == ClipEventStatus.RECORDING, ClipEvent.end_at <= now
            )
            .order_by(ClipEvent.end_at)
            .limit(config.DEFAULT_PAGE_SIZE)
        )
        return list(result.scalars().all())

    async def cameras_by_id(
        self,
        db: AsyncSession,
        camera_ids: list[str] | None,
        *,
        enabled_only: bool = False,
    ) -> list[Camera]:
        """The known cameras among these ids, or every one when None."""
        query = select(Camera).order_by(Camera.name)
        if camera_ids is not None:
            query = query.where(Camera.camera_id.in_(camera_ids))
        if enabled_only:
            query = query.where(Camera.is_active.is_(True))
        # unbounded-reads: the cameras of one Protect console (added 2026-12-23)
        result = await db.execute(query)
        return list(result.scalars().all())

    async def add_clips(self, db: AsyncSession, clips: list[Clip]) -> None:
        """Store an event's clips."""
        db.add_all(clips)
        await db.flush()

    async def clips_of(self, db: AsyncSession, event_ids: list[str]) -> list[Clip]:
        """The clips of these events."""
        result = await db.execute(
            select(Clip).where(Clip.event_id.in_(event_ids)).order_by(Clip.id)
        )
        return list(result.scalars().all())

    async def claim_next(self, db: AsyncSession, now: datetime) -> Clip | None:
        """Take the next clip due for export and count the attempt."""
        due = (
            select(Clip.id)
            .where(Clip.status == ClipStatus.PENDING, Clip.next_attempt_at <= now)
            .order_by(Clip.next_attempt_at)
            .limit(1)
            .scalar_subquery()
        )
        result = await db.execute(
            update(Clip)
            .where(Clip.id == due, Clip.status == ClipStatus.PENDING)
            .values(status=ClipStatus.EXPORTING, attempts=Clip.attempts + 1)
            .returning(Clip)
        )
        return result.scalar_one_or_none()

    async def finish(
        self,
        db: AsyncSession,
        clip_id: str,
        *,
        file_path: str,
        file_size: int,
        completed_at: datetime,
    ) -> int:
        """Mark an exported clip saved. Returns 0 when it was deleted meanwhile."""
        return await execute_rowcount(
            db,
            update(Clip)
            .where(Clip.clip_id == clip_id, Clip.status == ClipStatus.EXPORTING)
            .values(
                status=ClipStatus.COMPLETED,
                file_path=file_path,
                file_size=file_size,
                completed_at=completed_at,
                error=None,
            ),
        )

    async def set_back(
        self,
        db: AsyncSession,
        clip_id: str,
        *,
        status: ClipStatus,
        error: str,
        next_attempt_at: datetime,
    ) -> int:
        """Record a failed attempt: PENDING to try again, FAILED to stop."""
        return await execute_rowcount(
            db,
            update(Clip)
            .where(Clip.clip_id == clip_id, Clip.status == ClipStatus.EXPORTING)
            .values(status=status, error=error, next_attempt_at=next_attempt_at),
        )

    async def hold_waiting(self, db: AsyncSession, error: str) -> int:
        """Say why the clips not tried yet are held back. They stay due."""
        return await execute_rowcount(
            db,
            update(Clip)
            .where(Clip.status == ClipStatus.PENDING, Clip.error.is_(None))
            .values(error=error),
        )

    async def requeue_interrupted(self, db: AsyncSession) -> int:
        """Put back the clips a restart caught mid-export."""
        return await execute_rowcount(
            db,
            update(Clip)
            .where(Clip.status == ClipStatus.EXPORTING)
            .values(status=ClipStatus.PENDING),
        )

    async def get_clip(self, db: AsyncSession, clip_id: str) -> Clip | None:
        """A clip by its public id."""
        result = await db.execute(select(Clip).where(Clip.clip_id == clip_id))
        return result.scalar_one_or_none()

    async def delete_clip(self, db: AsyncSession, clip: Clip) -> None:
        """Delete a clip's row."""
        await db.delete(clip)
        await db.flush()

    async def list_expired(
        self, db: AsyncSession, before: datetime, limit: int = config.DEFAULT_PAGE_SIZE
    ) -> list[Clip]:
        """Finished clips older than the retention limit."""
        result = await db.execute(
            self._expired(select(Clip), before).order_by(Clip.id).limit(limit)
        )
        return list(result.scalars().all())

    async def count_expired(self, db: AsyncSession, before: datetime) -> int:
        """How many finished clips are older than the retention limit."""
        query = self._expired(select(Clip), before)
        result = await db.execute(select(func.count()).select_from(query.subquery()))
        return result.scalar() or 0

    def _expired(self, query: Select[Clip], before: datetime) -> Select[Clip]:
        """The finished clips that ended before a time."""
        return query.where(
            Clip.end_at < before,
            Clip.status.in_([ClipStatus.COMPLETED, ClipStatus.FAILED]),
        )

    def _filtered(
        self,
        query: Select[Clip],
        camera_id: str | None,
        status: ClipStatus | None,
    ) -> Select[Clip]:
        """Apply the clip page's filters."""
        if camera_id is not None:
            query = query.where(Clip.camera_id == camera_id)
        if status is not None:
            query = query.where(Clip.status == status)
        return query

    async def list_clips(
        self,
        db: AsyncSession,
        *,
        camera_id: str | None = None,
        status: ClipStatus | None = None,
        skip: int = 0,
        limit: int = config.DEFAULT_PAGE_SIZE,
    ) -> list[Clip]:
        """Clips matching the filters, newest first."""
        query = self._filtered(select(Clip), camera_id, status)
        result = await db.execute(
            query.order_by(Clip.start_at.desc(), Clip.id.desc())
            .offset(skip)
            .limit(limit)
        )
        return list(result.scalars().all())

    async def count_clips(
        self,
        db: AsyncSession,
        *,
        camera_id: str | None = None,
        status: ClipStatus | None = None,
    ) -> int:
        """How many clips match the filters."""
        query = self._filtered(select(Clip), camera_id, status)
        result = await db.execute(select(func.count()).select_from(query.subquery()))
        return result.scalar() or 0


clip_crud = CRUDClip()
