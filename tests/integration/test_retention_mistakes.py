"""Attacks on the removal of old history: what an honest mistake or setting makes it remove."""

import asyncio
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.workers.retention_service as retention
from app.cli.commands import handle_cli_command
from app.core import config
from app.crud import scheduler_settings_crud
from app.models import Activity, Capture
from app.models.enum_model import ActivityType, CaptureStatus
from app.utils.timezones import business_day, start_of_business_day

Maker = async_sessionmaker[AsyncSession]


async def _seed(maker: Maker, folder: Path, day: date) -> Path:
    """One capture with an image, and one activity, on `day`."""
    at = start_of_business_day(day) + timedelta(hours=1)
    image = folder / f"{day}.jpg"
    await asyncio.to_thread(image.write_bytes, b"img")
    async with maker() as db:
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
            Activity(
                timestamp=at, activity_type=ActivityType.SERVICE_STARTED, message="m"
            )
        )
        await db.commit()
    return image


async def _left(maker: Maker) -> tuple[int, int]:
    async with maker() as db:
        captures = await db.scalar(select(func.count()).select_from(Capture)) or 0
        activities = await db.scalar(select(func.count()).select_from(Activity)) or 0
    return captures, activities


@pytest.mark.parametrize(
    "narrowing",
    [
        ["--only", "activities"],  # control: the documented spelling
        ["-only", "activities"],
        ["activities"],
        ["—only", "activities"],  # a dash pasted from a formatted document
    ],
)
async def test_a_mistyped_only_never_removes_images(
    durable_db: Maker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    narrowing: list[str],
) -> None:
    image = await _seed(durable_db, tmp_path, date(2026, 3, 1))
    argv = ["main", "prune", "--before", "2026-03-10", "--apply", "yes", *narrowing]
    monkeypatch.setattr(sys, "argv", argv)

    refused = False
    try:
        await handle_cli_command("prune")
    except SystemExit:
        refused = True

    left = await _left(durable_db)
    assert image.exists(), f"image removed; refused={refused}, left={left}"
    assert left[0] == 1


@pytest.mark.parametrize("days_ago", [1, 14])
async def test_retention_keeps_the_days_the_scheduler_has_not_made_yet(
    durable_db: Maker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    days_ago: int,
) -> None:
    """The scheduler makes the video of `days_ago` days back (1 to 30 on its panel)."""
    today = business_day(datetime.now(UTC))
    next_to_make = today - timedelta(days=days_ago - 1)
    image = await _seed(durable_db, tmp_path, next_to_make)
    async with durable_db() as db:
        await scheduler_settings_crud.update_settings(
            db, obj_in={"enabled": True, "days_ago": days_ago}
        )
        await db.commit()
    monkeypatch.setattr(config, "CAPTURE_RETENTION_DAYS", 7)

    await retention.RetentionService().run_once()

    assert image.exists(), f"the images of {next_to_make} went before its timelapse"


async def test_a_stopped_removal_is_finished_by_the_next_one(
    durable_db: Maker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopped after the files and before the rows, nothing is left that no row names."""
    image = await _seed(durable_db, tmp_path, date(2026, 3, 1))
    # The folder holds other images: it is mounted.
    await _seed(durable_db, tmp_path, date(2026, 3, 20))
    monkeypatch.setattr(config, "IMAGE_OUTPUT_PATH", tmp_path)

    async def stopped(*_args: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(retention.RetentionCoreService, "delete_captures", stopped)
        with pytest.raises(KeyboardInterrupt):
            await retention.prune_captures(date(2026, 3, 10))
    assert (image.exists(), (await _left(durable_db))[0]) == (False, 2)

    await retention.prune_captures(date(2026, 3, 10))
    assert (await _left(durable_db))[0] == 1


async def test_a_capture_whose_image_cannot_be_deleted_keeps_its_row(
    durable_db: Maker, tmp_path: Path
) -> None:
    image = await _seed(durable_db, tmp_path, date(2026, 3, 1))
    # A folder in the image's place: unlink refuses it for root too.
    await asyncio.to_thread(image.unlink)
    await asyncio.to_thread(image.mkdir)

    with pytest.raises(retention.PruneRefusedError, match="could not be deleted"):
        await retention.prune_captures(date(2026, 3, 10))

    assert (await _left(durable_db))[0] == 1


async def test_the_report_is_printed_whatever_the_log_level(
    durable_db: Maker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await _seed(durable_db, tmp_path, date(2026, 3, 1))
    monkeypatch.setattr(sys, "argv", ["main", "prune", "--before", "2026-03-10"])

    await handle_cli_command("prune")

    printed = capsys.readouterr().out
    assert "1 captures" in printed
    assert "Nothing was removed" in printed
