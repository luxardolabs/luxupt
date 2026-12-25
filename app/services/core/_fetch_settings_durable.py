"""Durably persist fetch settings in an OWNED transaction (db-mutations §5e).

The FetchService worker reloads settings from its OWN session, so a settings change must be
COMMITTED before ``sync_cameras()`` reads it — a flush on the request session is invisible to
another connection. This helper mints its own session and commits, so the calling service
stays transaction-agnostic (fw.no_redundant_commit). Private to this package; callers reach it
through ``SettingsCoreService.save_fetch_settings_durable``. Declared in
``[allowlist].non_request_files`` as a transaction owner.
"""

from collections.abc import Callable
from typing import Any

from app.crud.camera_crud import camera_crud
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.db.database import get_db_context
from app.models.fetch_settings_model import FetchSettings
from app.services.core._protect_calls_durable import protect_credentials


async def save_fetch_settings_durable(
    settings: dict[str, Any],
    check: Callable[[FetchSettings, dict[str, Any], list[str]], None],
) -> FetchSettings:
    """Save fetch settings and commit in an owned transaction, so a separate reader
    (the FetchService worker) sees the new values. Returns the saved row.

    `check(current, settings, solar_cameras)` runs on the stored row, and the names of the cameras
    captured from sunrise to sunset, in the same transaction, before the write, and raises to refuse
    the save: the stored values it judges are the ones the write replaces.
    """
    async with get_db_context() as db:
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
        await db.commit()
    return saved
