"""Durability lock — SettingsCoreService.save_fetch_settings_durable (db-mutations §5e/§7).

The owned helper must COMMIT the settings so a separate reader (the FetchService worker, on
its own session) sees the new values. Bite: break the write (the crud update) and the change
is invisible cross-connection (the reader falls back to the old value).

Test-isolation (FLEET-VERIFICATION-STANDARD): the helper opens the app's real session owner,
``get_db_context``. ``durable_db`` is the app's own session maker in a ``real_commits`` test, so
the helper's session commits for real on the run's database and is exercised unpatched through
its public seam: nothing private is reached.
"""

from typing import Any

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.database import engine
from app.models.camera_model import Camera
from app.services.core.settings_core_service import SettingsCoreService

Maker = async_sessionmaker[AsyncSession]


async def test_settings_committed_for_a_separate_reader(durable_db: Maker) -> None:
    async with durable_db() as s:
        await SettingsCoreService(s).save_fetch_settings_durable({"max_retries": 7})

    # A separate connection sees the committed value (only committed rows cross connections).
    async with durable_db() as reader:
        settings = await SettingsCoreService(reader).get_fetch_settings()
        assert settings.max_retries == 7


async def test_cameras_turned_on_with_a_save_are_read_together(
    durable_db: Maker,
) -> None:
    names = ["cam-1", "cam-2", "cam-3"]
    async with durable_db() as s:
        for name in [*names, "left-off"]:
            s.add(Camera(camera_id=name, name=name, safe_name=name, is_active=False))
        await s.commit()
    lookups: list[str] = []

    def note(_c: Any, _u: Any, statement: str, *_rest: Any) -> None:
        if "FROM cameras" in statement and "cameras.camera_id IN" in statement:
            lookups.append("together")
        elif "FROM cameras" in statement and "cameras.camera_id = " in statement:
            lookups.append("one")

    event.listen(engine.sync_engine, "before_cursor_execute", note)
    try:
        async with durable_db() as s:
            await SettingsCoreService(s).save_fetch_settings_durable(
                {"max_retries": 7}, reactivate_cameras=[*names, "unknown"]
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", note)

    async with durable_db() as reader:
        rows = await reader.execute(select(Camera.camera_id, Camera.is_active))
        assert {row.camera_id: row.is_active for row in rows} == {
            "cam-1": True,
            "cam-2": True,
            "cam-3": True,
            "left-off": False,
        }
    assert lookups == ["together"]
