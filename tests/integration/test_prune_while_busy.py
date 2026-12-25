"""A removal goes on when another writer holds the database longer than one wait for it."""

import asyncio
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.workers.retention_service as retention
from app.cli.commands import handle_cli_command
from app.core import config
from app.models import Activity, Capture
from app.models.enum_model import ActivityType, CaptureStatus
from app.utils.timezones import business_day, start_of_business_day

Maker = async_sessionmaker[AsyncSession]
CUT = date(2026, 3, 10)


pytestmark = pytest.mark.usefixtures("short_lock_waits")


async def _seed(maker: Maker, folder: Path) -> None:
    """Two captures with images and two activities, all older than the cut-off."""
    async with maker() as db:
        for n in (1, 2):
            at = start_of_business_day(CUT) - timedelta(hours=n)
            image = folder / f"{n}.jpg"
            await asyncio.to_thread(image.write_bytes, b"img")
            db.add(
                Capture(
                    camera_id="cam",
                    camera_safe_name="cam",
                    timestamp=int(at.timestamp()),
                    capture_datetime=at,
                    capture_date=at.date(),
                    interval=60,
                    status=CaptureStatus.SUCCESS,
                    file_path=str(image),
                    file_size=3,
                )
            )
            db.add(
                Activity(
                    timestamp=at,
                    activity_type=ActivityType.SERVICE_STARTED,
                    message="m",
                )
            )
        await db.commit()


async def _left(maker: Maker) -> tuple[int, int]:
    async with maker() as db:
        captures = await db.scalar(select(func.count()).select_from(Capture)) or 0
        activities = await db.scalar(select(func.count()).select_from(Activity)) or 0
    return captures, activities


@asynccontextmanager
async def _write_lock_held(maker: Maker) -> AsyncIterator[AsyncSession]:
    """Another writer holding the database."""
    async with maker() as holder:
        await holder.execute(text("SELECT 1"))
        try:
            yield holder
        finally:
            await holder.rollback()


async def _apply(monkeypatch: pytest.MonkeyPatch) -> object:
    """The exit code of the command that removes everything before the cut-off."""
    argv = ["app.main", "prune", "--before", str(CUT), "--apply", "yes"]
    monkeypatch.setattr(sys, "argv", argv)
    try:
        await handle_cli_command("prune")
    except SystemExit as e:
        return e.code
    return 0


async def test_the_command_goes_on_once_the_database_is_free(
    durable_db: Maker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await _seed(durable_db, tmp_path)
    waits: list[float] = []
    real_sleep = asyncio.sleep

    async with _write_lock_held(durable_db) as holder:

        async def wait(seconds: float) -> None:
            waits.append(seconds)
            if len(waits) == 3:
                await holder.rollback()
            await real_sleep(0)

        monkeypatch.setattr(retention.asyncio, "sleep", wait)
        code = await _apply(monkeypatch)
        monkeypatch.setattr(retention.asyncio, "sleep", real_sleep)

    assert code == 0
    assert waits[:3] == [1, 2, 5]
    assert await _left(durable_db) == (0, 0)
    out = capsys.readouterr().out
    assert "Removed 2 captures and 2 image files" in out
    assert "Removed 2 activity log entries" in out


@pytest.mark.parametrize("only", ["activities", "captures"])
async def test_a_database_that_is_never_free_stops_it_with_a_plain_reason(
    durable_db: Maker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    only: str,
) -> None:
    await _seed(durable_db, tmp_path)
    monkeypatch.setattr(retention, "GIVE_UP_SECONDS", 0)
    argv = ["app.main", "prune", "--before", str(CUT), "--only", only, "--apply", "yes"]
    monkeypatch.setattr(sys, "argv", argv)

    async with _write_lock_held(durable_db):
        with pytest.raises(SystemExit) as exited:
            await handle_cli_command("prune")

    out = capsys.readouterr()
    assert exited.value.code == 1
    assert "prune stopped: the database was in use" in out.err
    assert "run it again to finish" in out.err
    assert "Removed 0" in out.out
    assert "SELECT" not in out.err + out.out
    assert await _left(durable_db) == (2, 2)


async def test_another_database_error_is_not_tried_again(
    durable_db: Maker, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_args: object) -> int:
        raise OperationalError("DELETE", {}, Exception("disk I/O error"))

    monkeypatch.setattr(retention.RetentionCoreService, "delete_activities", broken)
    with pytest.raises(OperationalError, match="disk I/O error"):
        await retention.prune_activities(CUT)


async def test_a_waiting_writer_gets_its_turn_between_batches() -> None:
    """SQLite looks for the lock again every 100 ms at the most."""
    assert retention.PAUSE_SECONDS > 0.1


async def test_the_daily_removal_says_the_database_was_busy(
    durable_db: Maker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _seed(durable_db, tmp_path)
    monkeypatch.setattr(retention, "GIVE_UP_SECONDS", 0)
    age = (business_day(datetime.now(UTC)) - CUT).days
    monkeypatch.setattr(config, "ACTIVITY_RETENTION_DAYS", age)
    service = retention.RetentionService()

    async def stop(_seconds: float) -> None:
        service.running = False

    monkeypatch.setattr(retention.asyncio, "sleep", stop)
    async with _write_lock_held(durable_db):
        await service.start()

    messages = [r.getMessage() for r in caplog.records]
    assert any("database stayed busy" in m for m in messages), messages
    assert not any("timelapse" in m for m in messages), messages


async def test_a_date_to_come_is_refused_with_the_one_to_use(
    durable_db: Maker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    today = business_day()
    monkeypatch.setattr(
        sys, "argv", ["app.main", "prune", "--before", str(today + timedelta(days=1))]
    )
    with pytest.raises(SystemExit) as exited:
        await handle_cli_command("prune")
    assert exited.value.code == 2
    assert f"use {today}, today, or an earlier date" in capsys.readouterr().err


async def test_the_lock_is_free_while_it_waits(
    durable_db: Maker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    write_lock_free: Callable[[], Awaitable[bool]],
) -> None:
    await _seed(durable_db, tmp_path)
    free: list[bool] = []

    async with _write_lock_held(durable_db) as holder:

        async def wait(_seconds: float) -> None:
            await holder.rollback()
            free.append(await write_lock_free())

        monkeypatch.setattr(retention.asyncio, "sleep", wait)
        await retention.prune_activities(CUT)

    assert free
    assert all(free)
