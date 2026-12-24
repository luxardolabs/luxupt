"""`capture_totals`, which the database keeps by trigger, always equals a count of `captures`."""

from datetime import UTC, date, datetime

from sqlalchemy import delete, event, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud import activity_crud, camera_crud, capture_crud
from app.db.database import engine
from app.models import Activity, Camera, Capture, CaptureTotal
from app.models.enum_model import ActivityType, CaptureStatus

DAYS = (date(2026, 3, 1), date(2026, 3, 2))


def _capture(
    n: int, day: date, camera: str = "cam-a", *, ok: bool = True, interval: int = 60
) -> Capture:
    at = datetime(day.year, day.month, day.day, 12, 0, n, tzinfo=UTC)
    return Capture(
        camera_id=camera,
        camera_safe_name=f"{camera}-name",
        timestamp=int(at.timestamp()),
        capture_datetime=at,
        capture_date=day,
        interval=interval,
        status=CaptureStatus.SUCCESS if ok else CaptureStatus.FAILED,
        file_size=100 + n if ok else None,
    )


async def _seed(db: AsyncSession) -> None:
    db.add_all(
        [_capture(n, DAYS[0]) for n in range(3)]
        + [_capture(n, DAYS[1], ok=n % 2 == 0) for n in range(4)]
        + [_capture(n, DAYS[1], "cam-b", interval=15) for n in range(2)]
    )
    await db.flush()


async def _agree(db: AsyncSession) -> int:
    """Compare every total with a fresh count of the table. Returns how many captures there are."""
    key = (
        "camera_id",
        "camera_safe_name",
        "capture_date",
        "interval",
        "status",
    )
    counted = await db.execute(
        select(
            *(getattr(Capture, k) for k in key),
            func.count(),
            func.coalesce(func.sum(Capture.file_size), 0),
            func.sum(Capture.timestamp),
        ).group_by(*(getattr(Capture, k) for k in key))
    )
    kept = await db.execute(
        select(
            *(getattr(CaptureTotal, k) for k in key),
            CaptureTotal.captures,
            CaptureTotal.file_size,
            CaptureTotal.timestamp_sum,
        )
    )
    expected = {tuple(row) for row in counted}
    assert {tuple(row) for row in kept} == expected
    return sum(row[5] for row in expected)


async def test_totals_follow_inserts_updates_and_deletes(db: AsyncSession) -> None:
    await _seed(db)
    assert await _agree(db) == 9

    await db.execute(
        update(Capture)
        .where(Capture.camera_id == "cam-b")
        .values(camera_safe_name="renamed", file_size=7)
    )
    assert await _agree(db) == 9

    await db.execute(delete(Capture).where(Capture.capture_date == DAYS[0]))
    assert await _agree(db) == 6
    # A day with nothing left is gone from the filter lists.
    assert await capture_crud.get_available_dates(db) == [DAYS[1]]

    await db.execute(delete(Capture))
    assert await _agree(db) == 0


async def test_totals_follow_a_rollback(db: AsyncSession) -> None:
    await _seed(db)
    async with db.begin_nested() as savepoint:
        await db.execute(delete(Capture))
        await savepoint.rollback()
    assert await _agree(db) == 9


async def test_the_counts_pages_show(db: AsyncSession) -> None:
    await _seed(db)

    stats = await capture_crud.get_stats(db)
    assert (stats.total_captures, stats.successful_captures) == (9, 7)
    assert (stats.failed_captures, stats.unique_cameras, stats.unique_dates) == (
        2,
        2,
        2,
    )
    assert stats.total_file_size == 303 + 202 + 201
    assert stats.oldest_capture == datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)
    assert stats.newest_capture == datetime(2026, 3, 2, 12, 0, 3, tzinfo=UTC)

    assert await capture_crud.count_by_filters(db) == 9
    assert (
        await capture_crud.count_by_filters(
            db, camera="cam-a", capture_date=DAYS[1], interval=60, status="success"
        )
        == 2
    )
    assert await capture_crud.count_by_filters(db, camera="nobody") == 0
    assert await capture_crud.get_available_cameras(db) == ["cam-a", "cam-b"]
    assert await capture_crud.get_available_intervals(db, camera="cam-b") == [15]
    latest = await capture_crud.get_latest_per_camera(db)
    assert {c: row.capture_datetime.second for c, row in latest.items()} == {
        "cam-a": 2,
        "cam-b": 1,
    }
    preview = await capture_crud.get_deletion_preview(db, before=DAYS[1])
    assert [(row["date"], row["count"]) for row in preview] == [(DAYS[0], 3)]


async def test_an_empty_database_counts_nothing(db: AsyncSession) -> None:
    stats = await capture_crud.get_stats(db)
    assert (stats.total_captures, stats.total_file_size) == (0, 0)
    assert stats.oldest_capture is None
    assert await capture_crud.get_latest_per_camera(db) == {}


async def test_no_page_count_reads_the_whole_captures_table(db: AsyncSession) -> None:
    """Ask SQLite how it runs each statement: none may scan `captures`, by table or by index."""
    await _seed(db)
    camera = Camera(camera_id="cam-a", name="A", safe_name="cam-a-name")
    db.add(camera)
    await db.flush()
    seen: list[tuple[str, object]] = []

    def record(_c: object, _cur: object, sql: str, args: object, *_: object) -> None:
        if sql.lstrip().upper().startswith("SELECT"):
            seen.append((sql, args))

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        await capture_crud.get_stats(db)
        await capture_crud.count_by_filters(db, status="success")
        await capture_crud.get_available_dates(db)
        await capture_crud.get_available_cameras(db)
        await capture_crud.get_available_intervals(db)
        await capture_crud.get_latest_per_camera(db)
        await capture_crud.get_deletion_preview(db)
        await camera_crud.get_camera_stats_bulk(db, [camera])
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)

    conn = await db.connection()
    scans = []
    for sql, args in seen:
        plan = await conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}", args)
        ends = "LIMIT" in sql and "ORDER BY captures.timestamp" in sql
        scans += [
            (sql, row.detail)
            for row in plan
            if row.detail.startswith("SCAN captures") and not ends
        ]
    assert len(seen) >= 10
    assert scans == []


async def test_the_activity_summary_counts_each_type(db: AsyncSession) -> None:
    now = datetime.now(UTC)
    kinds = [ActivityType.ERROR] * 2 + [
        ActivityType.CAPTURE_FAILED,
        ActivityType.SERVICE_STARTED,
    ]
    db.add_all(Activity(timestamp=now, activity_type=k, message="m") for k in kinds)
    await db.flush()

    summary = await activity_crud.get_summary(db, hours=1)

    assert (summary.total_events, summary.error_count) == (4, 2)
    assert (summary.capture_failed_count, summary.cameras_online) == (1, 0)
