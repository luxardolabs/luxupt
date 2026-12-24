"""Old captures and activity log entries are removed in small batches, files after rows."""

import asyncio
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.main as cli_main
import app.workers.retention_service as retention
from app.cli.commands import handle_cli_command
from app.core import config
from app.models import Activity, Capture, Job, Timelapse
from app.models.enum_model import (
    ActivityType,
    CaptureStatus,
    JobStatus,
    TimelapseStatus,
)
from app.utils.timezones import business_day, start_of_business_day

Maker = async_sessionmaker[AsyncSession]
CUT = date(2026, 3, 10)


async def _seed(maker: Maker, folder: Path) -> list[Path]:
    """Three captures a day around the cut-off, an activity a day, and a timelapse."""
    images = []
    async with maker() as db:
        for offset in (-2, -1, 0):
            day = CUT + timedelta(days=offset)
            start = start_of_business_day(day)
            db.add(
                Activity(
                    timestamp=start,
                    activity_type=ActivityType.SERVICE_STARTED,
                    message="m",
                )
            )
            for n in range(3):
                at = start + timedelta(minutes=n)
                image = folder / f"{day}_{n}.jpg"
                await asyncio.to_thread(image.write_bytes, b"img")
                images.append(image)
                db.add(
                    Capture(
                        camera_id="cam-a",
                        camera_safe_name="a",
                        timestamp=int(at.timestamp()),
                        capture_datetime=at,
                        capture_date=day,
                        interval=60,
                        status=CaptureStatus.SUCCESS,
                        file_path=str(image),
                        file_size=3,
                    )
                )
        db.add(
            Timelapse(
                camera_id="cam-a",
                camera_safe_name="a",
                timelapse_date=CUT - timedelta(days=2),
                interval=60,
                frame_count=3,
                frame_rate=30,
                duration_seconds=0.1,
                file_path="output/videos/a.mp4",
                file_name="a.mp4",
                status=TimelapseStatus.COMPLETED,
            )
        )
        await db.commit()
    return images


async def _left(maker: Maker) -> tuple[int, int, int]:
    async with maker() as db:
        counts = [
            await db.scalar(select(func.count()).select_from(model)) or 0
            for model in (Capture, Activity, Timelapse)
        ]
    return counts[0], counts[1], counts[2]


async def test_prune_removes_only_what_is_older(
    durable_db: Maker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    images = await _seed(durable_db, tmp_path)
    monkeypatch.setattr(retention, "BATCH_ROWS", 2)

    found = await retention.count_older(CUT)
    captures = await retention.prune_captures(CUT)
    activities = await retention.prune_activities(CUT)

    assert (found.captures, found.captures_size, found.activities) == (6, 18, 2)
    assert (captures.captures, activities.activities) == (6, 2)
    assert await _left(durable_db) == (3, 1, 1)
    assert [image.exists() for image in images] == [False] * 6 + [True] * 3


async def test_prune_waits_for_a_timelapse_of_those_days(
    durable_db: Maker, tmp_path: Path
) -> None:
    images = await _seed(durable_db, tmp_path)
    async with durable_db() as db:
        db.add(
            Job(
                job_id="j1",
                title="t",
                camera_safe_name="a",
                target_date=CUT - timedelta(days=1),
                interval=60,
                status=JobStatus.RUNNING,
                created_at=datetime.now(UTC),
            )
        )
        await db.commit()

    with pytest.raises(retention.PruneRefusedError):
        await retention.prune_captures(CUT)

    assert await _left(durable_db) == (9, 3, 1)
    assert all(image.exists() for image in images)


async def test_the_write_lock_is_free_between_batches(
    durable_db: Maker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    write_lock_free: Callable[[], Awaitable[bool]],
) -> None:
    await _seed(durable_db, tmp_path)
    monkeypatch.setattr(retention, "BATCH_ROWS", 2)
    free: list[bool] = []
    real_sleep = asyncio.sleep

    async def probe(_seconds: float) -> None:
        free.append(await write_lock_free())
        await real_sleep(0)

    monkeypatch.setattr(retention.asyncio, "sleep", probe)
    await retention.prune_captures(CUT)
    monkeypatch.undo()

    assert free == [True, True, True]


async def test_the_service_removes_nothing_unless_an_age_is_set(
    durable_db: Maker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(durable_db, tmp_path)
    assert (config.CAPTURE_RETENTION_DAYS, config.ACTIVITY_RETENTION_DAYS) == (0, 0)
    await retention.RetentionService().run_once()
    assert await _left(durable_db) == (9, 3, 1)

    age = (business_day(datetime.now(UTC)) - CUT).days
    monkeypatch.setattr(config, "CAPTURE_RETENTION_DAYS", age)
    monkeypatch.setattr(config, "ACTIVITY_RETENTION_DAYS", age)
    await retention.RetentionService().run_once()
    assert await _left(durable_db) == (3, 1, 1)


@pytest.mark.parametrize(
    ("value", "days"), [("0", 0), ("", 0), ("-5", 0), ("1", 7), ("90", 90)]
)
def test_a_retention_age_is_off_or_at_least_a_week(
    monkeypatch: pytest.MonkeyPatch, value: str, days: int
) -> None:
    monkeypatch.setenv("CAPTURE_RETENTION_DAYS", value)
    assert config.retention_days("CAPTURE_RETENTION_DAYS") == days


async def _run(monkeypatch: pytest.MonkeyPatch, *flags: str) -> None:
    monkeypatch.setattr(sys, "argv", ["app.main", "prune", *flags])
    assert await handle_cli_command("prune")


async def test_the_command_only_reports_until_told_to_apply(
    durable_db: Maker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(durable_db, tmp_path)

    await _run(monkeypatch, "--before", str(CUT))
    assert await _left(durable_db) == (9, 3, 1)

    await _run(
        monkeypatch, "--before", str(CUT), "--only", "activities", "--apply", "yes"
    )
    assert await _left(durable_db) == (9, 1, 1)

    await _run(monkeypatch, "--before", str(CUT), "--apply", "yes")
    assert await _left(durable_db) == (3, 1, 1)


@pytest.mark.parametrize(
    "flags",
    [
        [],
        ["--before", "last-week"],
        ["--before", "2999-01-01"],
        ["--before", str(CUT), "--apply"],
        ["--before", str(CUT), "--apply", "true"],
        ["--before", str(CUT), "--only", "images"],
        ["--before", str(CUT), "--aply", "yes"],
    ],
)
async def test_a_wrong_flag_removes_nothing_and_exits_2(
    durable_db: Maker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
) -> None:
    await _seed(durable_db, tmp_path)
    with pytest.raises(SystemExit) as exited:
        await _run(monkeypatch, *flags)
    assert exited.value.code == 2
    assert "Usage: prune --before" in capsys.readouterr().err
    assert await _left(durable_db) == (9, 3, 1)


def test_the_command_is_listed() -> None:
    assert "app.main prune" in (cli_main.__doc__ or "")
