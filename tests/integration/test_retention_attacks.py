"""Removal of old history beside failing disks and live writers, and the summary's window."""

import asyncio
import logging
from contextlib import suppress
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.workers.retention_service as retention
from app.core import config
from app.crud import activity_crud
from app.db.database import get_db_context
from app.models import Capture, CaptureTotal
from app.models.enum_model import CaptureStatus
from app.services.core.capture_cleanup_core_service import (
    CaptureCleanupCoreService,
    CapturesChangedError,
)
from app.utils.timezones import start_of_business_day

Maker = async_sessionmaker[AsyncSession]
OLD = date(2026, 3, 1)
CUT = date(2026, 3, 10)


def _row(day: date, n: int, path: Path | None) -> Capture:
    at = start_of_business_day(day) + timedelta(hours=1, seconds=n)
    return Capture(
        camera_id="cam-a",
        camera_safe_name="a",
        timestamp=int(at.timestamp()),
        capture_datetime=at,
        capture_date=day,
        interval=60,
        status=CaptureStatus.SUCCESS if path else CaptureStatus.FAILED,
        file_path=str(path) if path else None,
        file_size=3 if path else None,
    )


async def _add(maker: Maker, *rows: Capture) -> None:
    async with maker() as db:
        db.add_all(rows)
        await db.commit()


async def _rows(maker: Maker) -> int:
    async with maker() as db:
        return await db.scalar(select(func.count()).select_from(Capture)) or 0


@pytest.mark.parametrize("reachable", [True, False])  # True is the control
async def test_an_image_in_a_folder_that_cannot_be_entered_keeps_its_row(
    durable_db: Maker, tmp_path: Path, reachable: bool
) -> None:
    """Another owner's folder, or a failing mount: unlink fails and `exists` says no."""
    folder, aside = tmp_path / "day", tmp_path / "aside"
    folder.mkdir()
    image = folder / "a.jpg"
    image.write_bytes(b"img")
    await _add(durable_db, _row(OLD, 0, image))
    if not reachable:
        folder.rename(aside)
        folder.symlink_to(folder)  # a loop: every path through it is an OSError

    with suppress(retention.PruneRefusedError):
        await retention.prune_captures(CUT)

    if not reachable:
        folder.unlink()
        aside.rename(folder)
    rows = await _rows(durable_db)
    assert image.exists() == (rows == 1), f"image={image.exists()}, rows={rows}"


async def test_retention_does_not_blame_a_timelapse_for_a_stuck_image(
    durable_db: Maker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    stuck = tmp_path / "stuck.jpg"
    stuck.mkdir()  # unlink refuses a folder, for root too
    await _add(durable_db, _row(OLD, 0, stuck))
    monkeypatch.setattr(config, "CAPTURE_RETENTION_DAYS", 7)
    service = retention.RetentionService()

    async def once(_seconds: float) -> None:
        service.running = False

    monkeypatch.setattr(retention.asyncio, "sleep", once)
    with caplog.at_level(logging.INFO, logger=retention.logger.name):
        await service.start()

    assert any("cannot delete" in r.getMessage() for r in caplog.records)
    said = [r.getMessage() for r in caplog.records if r.name == retention.logger.name]
    assert not any("waits for a timelapse" in m for m in said), said


async def test_the_activity_summary_reads_only_its_window(db: AsyncSession) -> None:
    ran: list[tuple[str, Any]] = []

    def watch(_c: object, _cur: object, sql: str, params: Any, *_a: object) -> None:
        if "FROM activities" in sql:
            ran.append((sql, params))

    event.listen(Engine, "before_cursor_execute", watch)
    try:
        await activity_crud.get_summary(db, hours=24)
    finally:
        event.remove(Engine, "before_cursor_execute", watch)

    conn = await db.connection()
    for sql, params in ran:
        plan = await conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}", params)
        steps = [row[3] for row in plan]
        assert not any(step.startswith("SCAN activities") for step in steps), steps


async def test_pruning_beside_live_captures_and_the_delete_panel(
    durable_db: Maker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(retention, "BATCH_ROWS", 7)
    images = [tmp_path / f"old{n}.jpg" for n in range(60)]
    for image in images:
        image.write_bytes(b"x")
    await _add(durable_db, *[_row(OLD, n, image) for n, image in enumerate(images)])

    async def live() -> None:
        for n in range(80):
            # Late frames of a day being removed, and today's.
            async with get_db_context() as db:
                db.add(_row(OLD if n % 4 == 0 else CUT, 100 + n, None))
            await asyncio.sleep(0.01)

    async def panel() -> set[str]:
        outcomes = set()
        for pause in (0, 0.03) * 10:
            async with get_db_context(read_only=True) as db:
                seen = await CaptureCleanupCoreService(db).get_deletion_preview(
                    capture_date=CUT
                )
            await asyncio.sleep(pause)
            try:
                async with get_db_context() as db:
                    gone = await CaptureCleanupCoreService(db).delete_by_filters(
                        capture_date=CUT,
                        expected_count=seen["total_count"],
                        expected_timestamp_sum=seen["timestamp_sum"],
                    )
            except CapturesChangedError:
                outcomes.add("refused")
            else:
                assert gone["db_records_deleted"] == seen["total_count"]
                outcomes.add("deleted")
        return outcomes

    _, outcomes, _ = await asyncio.gather(
        live(), panel(), retention.prune_captures(CUT)
    )
    await retention.prune_captures(CUT)

    assert outcomes == {"deleted", "refused"}
    assert not any(image.exists() for image in images)
    async with durable_db() as db:
        older = (
            select(func.count()).select_from(Capture).where(Capture.capture_date < CUT)
        )
        assert await db.scalar(older) == 0
        kept = await db.scalar(select(func.sum(CaptureTotal.captures))) or 0
    assert kept == await _rows(durable_db)
