"""Durably persist fetch settings in an OWNED transaction (db-mutations §5e).

The FetchService worker reloads settings from its OWN session, so a settings change must be
COMMITTED before ``sync_cameras()`` reads it — a flush on the request session is invisible to
another connection. This helper mints its own session and commits, so the calling service
stays transaction-agnostic (fw.no_redundant_commit). Private to this package; callers reach it
through ``SettingsCoreService.save_fetch_settings_durable``. Declared in
``[allowlist].non_request_files`` as a transaction owner.
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.camera_crud import camera_crud
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.db.database import get_db_context
from app.models.fetch_settings_model import FetchSettings
from app.services.core._protect_calls_durable import protect_credentials


async def save_fetch_settings_durable(
    settings: dict[str, Any],
    check: Callable[[FetchSettings, dict[str, Any], list[str]], None],
    *,
    reactivate_cameras: Sequence[str] = (),
    authorize: Callable[[AsyncSession], Awaitable[object]] | None = None,
) -> FetchSettings:
    """Save fetch settings and commit in an owned transaction, so a separate reader
    (the FetchService worker) sees the new values. Returns the saved row.

    `check(current, settings, solar_cameras)` runs on the stored row, and the names of the cameras
    captured from sunrise to sunset, in the same transaction, before the write, and raises to refuse
    the save: the stored values it judges are the ones the write replaces.

    `authorize(db)` runs first, in the same transaction, and raises when the caller may no longer
    save. `reactivate_cameras` are turned on with the save, so nothing is left to write after it.
    """
    async with get_db_context() as db:
        if authorize is not None:
            await authorize(db)
        check(
            await fetch_settings_crud.get_settings(db),
            settings,
            await camera_crud.list_solar_names(db),
        )
        saved = await fetch_settings_crud.update_settings(db, obj_in=settings)
        base_url, username, password, _ = protect_credentials(saved)
        if not (base_url and username and password):
            # Read with the login, and nothing would keep them right without it
            await camera_crud.clear_details(db)
        for camera_id in reactivate_cameras:
            camera = await camera_crud.get_by_camera_id(db, camera_id)
            if camera is not None:
                await camera_crud.update(db, db_obj=camera, obj_in={"is_active": True})
        await db.commit()
    return saved
