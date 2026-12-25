"""How long clips are kept: the saved setting, the server's value until then, and what it deletes."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.crud.user_crud import user_crud
from app.models.clip_model import Clip, ClipEvent
from app.models.enum_model import ClipEventStatus, ClipStatus
from app.models.fetch_settings_model import FetchSettings
from app.services.core.clip_core_service import ClipCoreService

URL = "/clips/settings"
PASSWORD = "a-long-enough-password"


async def _clip(
    db: AsyncSession,
    folder: Path,
    age_days: float,
    status: ClipStatus = ClipStatus.COMPLETED,
) -> Path:
    at = datetime.now(UTC) - timedelta(days=age_days)
    event = ClipEvent(
        identifier="door",
        start_at=at,
        end_at=at,
        wanted_until=at,
        status=ClipEventStatus.CLOSED,
    )
    db.add(event)
    await db.flush()
    video = folder / f"{age_days}-{status}.mp4"
    video.write_bytes(b"video")
    db.add(
        Clip(
            event_id=event.event_id,
            identifier="door",
            camera_id="cam",
            camera_name="cam",
            camera_safe_name="cam",
            start_at=at,
            end_at=at,
            next_attempt_at=at,
            status=status,
            file_path=str(video),
        )
    )
    await db.commit()
    return video


async def _stored(db: AsyncSession) -> int | None:
    result = await db.execute(select(FetchSettings.clip_retention_days))
    return result.scalar_one()


async def _count(db: AsyncSession) -> int:
    return (await db.execute(select(func.count()).select_from(Clip))).scalar_one()


@pytest.fixture(autouse=True)
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "CLIP_OUTPUT_PATH", tmp_path)
    return tmp_path


@pytest.mark.parametrize(
    ("server", "saved", "in_effect"),
    [(90, None, 90), (0, None, 0), (90, 30, 30), (90, 0, 0), (0, 7, 7)],
)
async def test_the_saved_setting_wins_and_the_servers_applies_until_then(
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    server: int,
    saved: int | None,
    in_effect: int,
) -> None:
    monkeypatch.setattr(config, "CLIP_RETENTION_DAYS", server)
    if saved is not None:
        await ClipCoreService(db).set_clip_retention_days(saved)

    assert await ClipCoreService(db).get_clip_retention_days() == in_effect


async def test_the_saved_setting_decides_what_is_deleted(
    db: AsyncSession, folder: Path
) -> None:
    old, new = await _clip(db, folder, 40), await _clip(db, folder, 20)
    service = ClipCoreService(db)

    assert await service.prune(datetime.now(UTC)) == 0
    await service.set_clip_retention_days(30)
    assert await service.prune(datetime.now(UTC)) == 1
    await db.commit()

    assert (old.exists(), new.exists()) == (False, True)


async def test_zero_keeps_every_clip(db: AsyncSession, folder: Path) -> None:
    await _clip(db, folder, 4000)
    service = ClipCoreService(db)
    await service.set_clip_retention_days(0)

    assert await service.prune(datetime.now(UTC)) == 0


async def test_a_longer_time_saves_at_once_and_updates_both_pages(
    auth_client: AsyncClient, db: AsyncSession
) -> None:
    for page in ("/clips", "/system"):
        text = (await auth_client.get(page)).text
        assert '<span id="clip-retention">for 90 days</span>' in text
        assert URL in text
    panel = (await auth_client.get(URL)).text
    assert 'value="90"' in panel
    assert f'max="{config.MAX_CLIP_RETENTION_DAYS}"' in panel

    saved = await auth_client.post(URL, data={"clip_retention_days": "120"})

    assert saved.status_code == 200
    assert '<span id="clip-retention" hx-swap-oob="true">for 120 days' in saved.text
    assert await _stored(db) == 120
    for page in ("/clips", "/system"):
        assert "for 120 days" in (await auth_client.get(page)).text


async def test_a_shorter_time_deletes_nothing_until_that_very_number_is_agreed(
    auth_client: AsyncClient, db: AsyncSession, folder: Path
) -> None:
    for age in (10, 40, 50):
        await _clip(db, folder, age)
    # Already past the present limit: the new one is not what deletes it
    await _clip(db, folder, 100)
    # Being saved now, and past the new limit as soon as it is
    await _clip(db, folder, 60, ClipStatus.EXPORTING)

    asked = await auth_client.post(URL, data={"clip_retention_days": "30"})
    assert asked.status_code == 409
    assert "deletes 3 clips you have now" in re.sub(r"\s+", " ", asked.text)
    assert re.search(r'name="confirmed_days"\s+value="30"', asked.text)
    assert await _stored(db) is None

    # The agreement was for 30 days, and the number was changed after it
    changed = {"clip_retention_days": "5", "confirmed_days": "30"}
    assert (await auth_client.post(URL, data=changed)).status_code == 409
    assert await _stored(db) is None

    agreed = {"clip_retention_days": "30", "confirmed_days": "30"}
    assert (await auth_client.post(URL, data=agreed)).status_code == 200
    assert await _stored(db) == 30
    assert await _count(db) == 5


async def test_a_shorter_time_that_deletes_nothing_saves_at_once(
    auth_client: AsyncClient, db: AsyncSession, folder: Path
) -> None:
    await _clip(db, folder, 10)

    response = await auth_client.post(URL, data={"clip_retention_days": "30"})

    assert (response.status_code, await _stored(db)) == (200, 30)


async def test_from_keeping_everything_every_old_clip_is_counted(
    auth_client: AsyncClient, db: AsyncSession, folder: Path
) -> None:
    await fetch_settings_crud.update_settings(db, obj_in={"clip_retention_days": 0})
    await db.commit()
    await _clip(db, folder, 200)

    asked = await auth_client.post(URL, data={"clip_retention_days": "90"})

    assert asked.status_code == 409
    assert "deletes 1 clip you have now" in re.sub(r"\s+", " ", asked.text)


@pytest.mark.parametrize("days", ["-1", "36501", "", "abc", "1.5", "9" * 5000])
async def test_a_number_out_of_range_is_refused(
    auth_client: AsyncClient, db: AsyncSession, days: str
) -> None:
    refused = await auth_client.post(URL, data={"clip_retention_days": days})

    assert refused.status_code == 400
    assert "Not saved" in refused.text
    assert await _stored(db) is None


@pytest.mark.parametrize("days", ["0", "1", "36500"])
async def test_the_bounds_are_accepted(
    auth_client: AsyncClient, db: AsyncSession, days: str
) -> None:
    saved = await auth_client.post(URL, data={"clip_retention_days": days})

    assert (saved.status_code, await _stored(db)) == (200, int(days))
    assert (await auth_client.get("/clips")).status_code == 200


async def test_the_capture_settings_form_leaves_it_alone(
    auth_client: AsyncClient, db: AsyncSession
) -> None:
    await auth_client.post(URL, data={"clip_retention_days": "7"})

    saved = await auth_client.post("/cameras/fetch-settings", data={"enabled": "true"})

    assert saved.status_code == 200
    assert await _stored(db) == 7


async def test_only_an_administrator_changes_it(
    client: AsyncClient, db: AsyncSession
) -> None:
    await user_crud.create_user(
        db, username="looker", password=PASSWORD, is_admin=False
    )
    await db.commit()
    await client.post("/login", data={"username": "looker", "password": PASSWORD})

    for page in ("/clips", "/system"):
        text = (await client.get(page)).text
        assert "for 90 days" in text
        assert URL not in text
    assert (await client.get(URL)).status_code == 403
    refused = await client.post(URL, data={"clip_retention_days": "1"})
    assert refused.status_code == 403
    assert await _stored(db) is None
