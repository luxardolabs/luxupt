"""Removal with the image disk away or an image stuck, the activity summary, and /health under a lock."""

import asyncio
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.workers.retention_service as retention
from app.cli.commands import handle_cli_command
from app.core import config
from app.crud.activity_crud import activity_crud
from app.models import Activity, Capture
from app.models.enum_model import ActivityType, CaptureStatus

Maker = async_sessionmaker[AsyncSession]
CUT = date(2026, 3, 10)
PLAN = text(
    "EXPLAIN QUERY PLAN SELECT activity_type, count(*) FROM activities "
    "WHERE activity_type IN ('error', 'info') AND timestamp >= '2026-12-24' "
    "GROUP BY activity_type"
)


async def _add(maker: Maker, paths: list[str]) -> None:
    async with maker() as db:
        for n, path in enumerate(paths):
            at = datetime(2026, 3, 1, 12, n, tzinfo=UTC)
            db.add(
                Capture(
                    camera_id="cam-a",
                    camera_safe_name="a",
                    timestamp=int(at.timestamp()),
                    capture_datetime=at,
                    capture_date=date(2026, 3, 1),
                    interval=60,
                    status=CaptureStatus.SUCCESS,
                    file_path=path,
                    file_size=3,
                )
            )
        db.add(
            Activity(
                timestamp=datetime(2026, 3, 1, 12, tzinfo=UTC),
                activity_type=ActivityType.ERROR,
                message="m",
            )
        )
        await db.commit()


async def _left(maker: Maker) -> tuple[int, int]:
    async with maker() as db:
        return (
            await db.scalar(select(func.count()).select_from(Capture)) or 0,
            await db.scalar(select(func.count()).select_from(Activity)) or 0,
        )


def _images(root: Path) -> list[str]:
    root.mkdir()
    paths = [root / f"a_{n}.jpg" for n in range(3)]
    for path in paths:
        path.write_bytes(b"img")
    return [str(p) for p in paths]


@pytest.mark.parametrize("away", [False, True])
async def test_images_folder_away(
    durable_db: Maker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    away: bool,
) -> None:
    root = tmp_path / "images"
    paths = await asyncio.to_thread(_images, root)
    monkeypatch.setattr(config, "IMAGE_OUTPUT_PATH", root)
    await _add(durable_db, paths)
    if away:
        await asyncio.to_thread(root.rename, tmp_path / "offline")
        await asyncio.to_thread(root.mkdir)
    monkeypatch.setattr(
        sys, "argv", ["main", "prune", "--before", str(CUT), "--apply", "yes"]
    )
    refused = False
    try:
        await handle_cli_command("prune")
    except SystemExit:
        refused = True
    assert refused == away
    if away:
        await asyncio.to_thread(root.rmdir)
        await asyncio.to_thread((tmp_path / "offline").rename, root)
    rows = (await _left(durable_db))[0]
    files = len(await asyncio.to_thread(lambda: list(root.iterdir())))
    assert rows == files, (rows, files, capsys.readouterr().out)


@pytest.mark.parametrize("stuck", [False, True])
async def test_stuck_cli_report(
    durable_db: Maker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stuck: bool,
) -> None:
    paths = await asyncio.to_thread(_images, tmp_path / "images")
    if stuck:
        blocked = tmp_path / "blocked.jpg"
        await asyncio.to_thread(blocked.mkdir)
        paths.append(str(blocked))
    await _add(durable_db, paths)
    monkeypatch.setattr(
        sys, "argv", ["main", "prune", "--before", str(CUT), "--apply", "yes"]
    )
    code: object = 0
    try:
        await handle_cli_command("prune")
    except SystemExit as e:
        code = e.code
    out = capsys.readouterr()
    left = await _left(durable_db)
    assert code == (1 if stuck else 0)
    assert "Removed 3 captures and 3 image files" in out.out, (left, out.out, out.err)


async def test_images_moved_since_the_capture_are_found(
    durable_db: Maker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stored under the old mount, kept under today's IMAGE_OUTPUT_PATH."""
    place = Path("a/60s/2026/03/01/a_0.jpg")
    now = tmp_path / "now" / place
    await asyncio.to_thread(now.parent.mkdir, parents=True)
    await asyncio.to_thread(now.write_bytes, b"img")
    monkeypatch.setattr(config, "IMAGE_OUTPUT_PATH", tmp_path / "now")
    await _add(durable_db, [str(Path("output/images") / place)])

    removed = await retention.prune_captures(CUT)

    assert (removed.captures, removed.images) == (1, 1)
    assert not now.exists()


async def test_path_under_a_file(durable_db: Maker, tmp_path: Path) -> None:
    paths = await asyncio.to_thread(_images, tmp_path / "images")
    await _add(durable_db, [paths[0] + "/x.jpg", "", *paths])
    try:
        await retention.prune_captures(CUT)
    except retention.StuckImageError as e:
        pytest.fail(
            f"stuck on a path that cannot exist: {e}; {await _left(durable_db)}"
        )


async def test_summary_counts_and_plan(db: AsyncSession) -> None:
    now = datetime.now(UTC)
    for kind in ActivityType:
        db.add(Activity(timestamp=now, activity_type=kind, message="m"))
        db.add(
            Activity(
                timestamp=now - timedelta(days=2), activity_type=kind, message="old"
            )
        )
    await db.flush()
    assert (await activity_crud.get_summary(db)).total_events == len(ActivityType)
    detail = " ".join(row[3] for row in await db.execute(PLAN))
    assert "(activity_type=? AND timestamp>?)" in detail, detail


@pytest.mark.parametrize("locked", [False, True])
async def test_health_while_locked(
    durable_db: Maker, client: AsyncClient, locked: bool
) -> None:
    async with durable_db() as holder, durable_db() as other:
        # Shorten the wait on the connections the pool will hand out.
        for session in (holder, other):
            await session.execute(text("PRAGMA busy_timeout=300"))
            await session.commit()
        await other.close()
        if locked:
            await holder.execute(text("SELECT 1"))
        response = await client.get("/health")
        assert response.json()["checks"]["database"]["status"] == (
            "unhealthy" if locked else "healthy"
        ), response.text
        await holder.rollback()
