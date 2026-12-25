"""Attacks on the clip retention setting: what it deletes, who may change it, and what it says."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import config
from app.crud.clip_crud import clip_crud
from app.crud.user_crud import user_crud
from app.models.camera_model import Camera
from app.models.clip_model import Clip, ClipEvent
from app.models.enum_model import ClipEventStatus, ClipStatus
from app.models.fetch_settings_model import FetchSettings
from app.services.core.clip_core_service import ClipCoreService
from app.workers.clip_service import ClipService

URL = "/clips/settings"
PASSWORD = "a-long-enough-password"


@pytest.fixture(autouse=True)
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "CLIP_OUTPUT_PATH", tmp_path)
    return tmp_path


async def _clip(
    db: AsyncSession,
    folder: Path,
    age_days: float,
    status: ClipStatus = ClipStatus.COMPLETED,
    name: str = "a",
) -> Path:
    at = datetime.now(UTC) - timedelta(days=age_days)
    event = ClipEvent(
        identifier=name,
        start_at=at,
        end_at=at,
        wanted_until=at,
        status=ClipEventStatus.CLOSED,
    )
    db.add(event)
    await db.flush()
    video = folder / f"{name}-{age_days}-{status}.mp4"
    video.write_bytes(b"video")
    db.add(
        Clip(
            event_id=event.event_id,
            identifier=name,
            camera_id="cam",
            camera_name="cam",
            camera_safe_name="cam",
            start_at=at,
            end_at=at,
            next_attempt_at=at,
            status=status,
            file_path=video.name,
        )
    )
    await db.commit()
    return video


async def _stored(db: AsyncSession) -> int | None:
    return (
        await db.execute(select(FetchSettings.clip_retention_days))
    ).scalar_one_or_none()


async def _count(db: AsyncSession) -> int:
    return (await db.execute(select(func.count()).select_from(Clip))).scalar_one()


async def test_a_saved_clip_is_counted_and_asked_about(
    auth_client: AsyncClient, db: AsyncSession, folder: Path
) -> None:
    await _clip(db, folder, 2)
    asked = await auth_client.post(URL, data={"clip_retention_days": "1"})
    assert asked.status_code == 409
    assert await _stored(db) is None


async def test_a_clip_still_waiting_is_counted_too(
    auth_client: AsyncClient, db: AsyncSession, folder: Path
) -> None:
    """The app was down for two days: the event is closed at the start and its clip waits."""
    at = datetime.now(UTC) - timedelta(days=2)
    db.add(Camera(camera_id="cam", name="cam", safe_name="cam"))
    db.add(
        ClipEvent(
            identifier="door",
            start_at=at - timedelta(minutes=10),
            end_at=at,
            wanted_until=at,
            all_cameras=True,
            camera_ids=[],
            status=ClipEventStatus.RECORDING,
        )
    )
    await db.commit()
    now = datetime.now(UTC)
    assert await ClipCoreService(db).close_due(now) == 1
    await db.commit()
    assert "Waiting" in (await auth_client.get("/clips")).text

    asked = await auth_client.post(URL, data={"clip_retention_days": "1"})

    # What happens to it next: exported, then deleted by the next prune
    clip = await clip_crud.claim_next(db, now)
    assert clip is not None
    video = folder / "x.mp4"
    video.write_bytes(b"video")
    await clip_crud.finish(
        db, clip.clip_id, file_path="x.mp4", file_size=5, completed_at=now
    )
    await db.commit()
    pruned = await ClipCoreService(db).prune(datetime.now(UTC))
    await db.commit()
    assert (asked.status_code, pruned, video.exists()) == (409, 0, True)


@pytest.mark.parametrize("stored", [-1, -90])
async def test_a_negative_stored_limit_deletes_no_new_clip(
    db: AsyncSession, folder: Path, stored: int
) -> None:
    """Like CLIP_RETENTION_DAYS=-1, it keeps every clip."""
    video = await _clip(db, folder, 0.01)
    await db.execute(update(FetchSettings).values(clip_retention_days=stored))
    await db.commit()
    await ClipCoreService(db).prune(datetime.now(UTC))
    await db.commit()
    assert video.exists()


async def test_a_missing_settings_row(
    auth_client: AsyncClient, db: AsyncSession, folder: Path
) -> None:
    await db.execute(delete(FetchSettings))
    await db.commit()
    for page in ("/clips", URL, "/clips/partials/list"):
        assert (await auth_client.get(page)).status_code == 200, page
    saved = await auth_client.post(URL, data={"clip_retention_days": "45"})
    assert (saved.status_code, await _stored(db)) == (200, 45)


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer luxupt_x"}])
async def test_nobody_signed_out_reads_or_saves(
    client: AsyncClient, db: AsyncSession, headers: dict[str, str]
) -> None:
    got = await client.get(URL, headers=headers)
    posted = await client.post(URL, data={"clip_retention_days": "1"}, headers=headers)
    assert got.status_code in (302, 303, 307, 401, 403)
    assert posted.status_code in (302, 303, 307, 401, 403)
    assert await _stored(db) is None


@pytest.mark.parametrize("days", ["30.0", "030", " 30 ", "+30", "3_0"])
async def test_other_spellings_of_a_number_still_ask(
    auth_client: AsyncClient, db: AsyncSession, folder: Path, days: str
) -> None:
    await _clip(db, folder, 40)
    asked = await auth_client.post(URL, data={"clip_retention_days": days})
    assert asked.status_code in (400, 409)
    assert await _stored(db) is None


@pytest.mark.parametrize("confirmed", ["true", "on", "0", "-1", "<b>x</b>"])
async def test_a_forged_agreement_is_no_agreement(
    auth_client: AsyncClient, db: AsyncSession, folder: Path, confirmed: str
) -> None:
    await _clip(db, folder, 40)
    asked = await auth_client.post(
        URL, data={"clip_retention_days": "30", "confirmed_days": confirmed}
    )
    assert asked.status_code in (400, 409)
    assert "<b>x</b>" not in asked.text
    assert await _stored(db) is None


async def test_the_real_worker_and_real_sessions(
    durable_db: async_sessionmaker[AsyncSession],
    client: AsyncClient,
    folder: Path,
) -> None:
    """Real read-only GETs, a real save, and the worker's own sessions, over more than one batch."""
    many = config.DEFAULT_PAGE_SIZE + 5
    auth_client = client
    async with durable_db() as s:
        await user_crud.create_user(s, username="boss", password=PASSWORD)
        await s.commit()
    signed_in = {"username": "boss", "password": PASSWORD}
    assert (await client.post("/login", data=signed_in)).status_code < 400
    async with durable_db() as s:
        old = [await _clip(s, folder, 40, name=f"c{i}") for i in range(many)]
        new = await _clip(s, folder, 5)
    for page in ("/clips", "/system", URL):
        assert (await auth_client.get(page)).status_code == 200
    asked = await auth_client.post(URL, data={"clip_retention_days": "30"})
    assert f"deletes {many} clips" in re.sub(r"\s+", " ", asked.text)
    worker = ClipService()
    await worker.run_once()
    async with durable_db() as s:
        assert await _count(s) == many + 1
    agreed = {"clip_retention_days": "30", "confirmed_days": "30"}
    assert (await auth_client.post(URL, data=agreed)).status_code == 200
    worker = ClipService()
    for _ in range(4):
        await worker.run_once()
    async with durable_db() as s:
        assert await _count(s) == 1
    assert not any(v.exists() for v in old)
    assert new.exists()


async def test_undoing_an_agreed_limit_before_the_prune_keeps_the_clips(
    auth_client: AsyncClient, db: AsyncSession, folder: Path
) -> None:
    video = await _clip(db, folder, 40)
    agreed = {"clip_retention_days": "30", "confirmed_days": "30"}
    assert (await auth_client.post(URL, data=agreed)).status_code == 200
    back = await auth_client.post(URL, data={"clip_retention_days": "90"})
    assert back.status_code == 200
    assert await ClipCoreService(db).prune(datetime.now(UTC)) == 0
    again = await auth_client.post(URL, data={"clip_retention_days": "30"})
    assert again.status_code == 409
    assert video.exists()


async def test_the_settings_path_is_no_clip(auth_client: AsyncClient) -> None:
    assert (await auth_client.delete(URL)).status_code == 404
    assert (await auth_client.get("/clips/settings/video")).status_code == 404
