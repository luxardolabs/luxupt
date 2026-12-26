"""Settings service for unified settings management."""

from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, time, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.camera_manager import CameraManagerSettings
from app.core import config
from app.crud.backup_settings_crud import backup_settings_crud
from app.crud.camera_crud import camera_crud
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.crud.scheduler_settings_crud import scheduler_settings_crud
from app.models.fetch_settings_model import FetchSettings
from app.models.scheduler_settings_model import SchedulerSettings
from app.schemas.backup_settings_schema import BackupSettingsRead
from app.schemas.fetch_settings_schema import FetchSettingsRead
from app.schemas.scheduler_settings_schema import SchedulerSettingsRead
from app.services.core._fetch_settings_durable import (
    save_fetch_settings_durable as _save_fetch_settings_durable,
)
from app.services.core._protect_calls_durable import (
    camera_manager_settings,
    protect_credentials,
    read_camera_manager_settings,
    read_protect_credentials,
    read_scheduler_settings,
)
from app.utils.nightly_schedule import due_runs, run_on
from app.utils.timezones import business_day


class SettingsRefusedError(ValueError):
    """A save the stored settings do not allow. The message is safe to show."""


class ProtectHostChangeError(SettingsRefusedError):
    """A save would send a stored Protect secret to a host it was not saved for.

    The message is safe to show: it names the secret by kind, never by value.
    """


def _host(url: str | None) -> str:
    """The host (and port) a URL connects to, lower-cased; "" when there is none."""
    return urlsplit(url or "").netloc.lower()


def _refuse_stored_secrets_on_a_new_host(
    current: FetchSettings, settings: dict[str, Any]
) -> None:
    """Refuse a save that points the Protect connection at a new host while a stored secret would
    follow it there.

    The stored API key and password are never shown on the page, so a stolen admin session could
    otherwise read them back by saving a host it controls: the camera sync after the save sends
    the key, and the connection test sends the password. A new host is accepted only when each
    stored secret is retyped or removed in the same save. A secret set by the environment cannot
    be retyped here, so a host change is refused outright while one is; the environment's own
    base URL, when set, is the host in effect, and a stored one is then never used.
    """
    if "base_url" not in settings or config.UNIFI_PROTECT_BASE_URL:
        return
    new_host = _host(settings["base_url"])
    if not new_host or new_host == _host(current.base_url):
        return
    if config.UNIFI_PROTECT_API_KEY or config.UNIFI_PROTECT_PASSWORD:
        raise ProtectHostChangeError(
            "The Protect API key or password is set by the environment, so the connection "
            "cannot move to a new host here. Change the host in the environment instead."
        )
    kept = [
        name
        for name, field in (("API key", "api_key"), ("password", "password"))
        if getattr(current, field) and field not in settings
    ]
    if kept:
        raise ProtectHostChangeError(
            f"Moving the Protect connection to a new host needs the stored {' and '.join(kept)} "
            "retyped or removed in the same save: a stored secret is never sent to a host it "
            "was not saved for."
        )


def _refuse_crossed_offsets(current: FetchSettings, settings: dict[str, Any]) -> None:
    """Refuse a save that leaves the smallest offset above the largest.

    The cameras are spaced by the smallest, so the largest would not hold. An offset the form left
    empty keeps what is stored, and is compared too.
    """
    if not {"min_offset_seconds", "max_offset_seconds"} & settings.keys():
        return
    smallest = settings.get("min_offset_seconds", current.min_offset_seconds)
    largest = settings.get("max_offset_seconds", current.max_offset_seconds)
    if smallest > largest:
        raise SettingsRefusedError(
            f"Min Offset ({smallest} seconds) is larger than Max Offset ({largest} seconds). "
            "Raise Max Offset or lower Min Offset."
        )


def _refuse_an_unsafe_save(
    current: FetchSettings, settings: dict[str, Any], solar_cameras: list[str]
) -> None:
    """Refuse a save that would leak a stored secret, leave a camera without its sunrise, or cross
    the two offsets."""
    _refuse_stored_secrets_on_a_new_host(current, settings)
    _refuse_crossed_offsets(current, settings)
    if solar_cameras and settings.get("latitude", current.latitude) is None:
        raise SettingsRefusedError(
            f"The location is needed for the sunrise and sunset of {', '.join(solar_cameras)}. "
            "Choose other capture times there first."
        )


def _nights_after_a_change(
    stored: SchedulerSettings, changes: dict[str, Any]
) -> dict[str, datetime]:
    """What a change to the schedule means for the nights already due.

    Turned off for a night or longer, the nights up to turning it on are given up; off and on again
    between two runs changes nothing. A new run time never makes a night again, unless it is still
    to come today, and a night it makes due at once is not reported as missed.
    """
    now = datetime.now(UTC)
    enabled = changes.get("enabled", stored.enabled)
    if (
        enabled
        and not stored.enabled
        and (
            stored.turned_off_at is None
            or due_runs(stored.run_time, stored.turned_off_at, now)
        )
    ):
        return {"settled_until": now}
    moved = _nights_after_a_new_run_time(
        stored, changes.get("run_time", stored.run_time), now
    )
    return moved | ({"turned_off_at": now} if stored.enabled and not enabled else {})


def _nights_after_a_new_run_time(
    stored: SchedulerSettings, run_time: time, now: datetime
) -> dict[str, datetime]:
    """What a new run time means for the nights already due."""
    settled = stored.settled_until
    if run_time == stored.run_time or settled is None:
        return {}
    last_day = business_day(settled)
    if run_on(last_day, stored.run_time) > settled:
        last_day -= timedelta(days=1)
    if last_day == business_day(now):
        return {"settled_until": now}
    # The new time on the day of the last run dealt with is dealt with too
    kept = {"settled_until": max(settled, run_on(last_day, run_time))}
    if due_runs(stored.run_time, settled, now):
        return kept
    return kept | {"reported_until": now}


class SettingsCoreService:
    """Service for managing application settings."""

    def __init__(self, db: AsyncSession):
        """Initialize with database session."""
        self.db = db

    # Fetch settings methods

    async def get_fetch_settings(self) -> FetchSettingsRead:
        """Get fetch settings."""
        return FetchSettingsRead.model_validate(
            await fetch_settings_crud.get_settings(self.db)
        )

    async def get_effective_api_config(self) -> dict[str, Any]:
        """Get effective API config with env vars taking priority over database.

        Returns dict with:
            - base_url: effective base URL (env or db)
            - api_key: effective API key (env or db)
            - verify_ssl: effective SSL verification setting
            - from_env: True if the base URL, and with it verify_ssl, comes from the environment
            - has_api_key: True if API key is configured
            - has_base_url: True if base URL is configured
        """
        settings = await fetch_settings_crud.get_settings(self.db)
        return _effective_api_config(settings)

    async def get_available_schedule_sources(self) -> dict[str, bool]:
        """Which nightly-scheduler frame sources are usable, given current config.

        live       = live capture is actually ON (fetch enabled) + API key + base URL + an
                     active camera. If a user switches to Protect recordings they typically turn
                     capture off, and then live is (correctly) no longer offered as a source.
        historical = Protect username/password + base URL are set (recording-snapshot needs them).
        """
        cfg = await self.get_effective_api_config()
        fetch = await fetch_settings_crud.get_settings(self.db)
        active_cameras = await camera_crud.get_active(self.db)
        return {
            "live": bool(
                fetch.enabled
                and cfg["has_api_key"]
                and cfg["has_base_url"]
                and active_cameras
            ),
            "historical": bool(
                cfg["has_username"] and cfg["has_password"] and cfg["has_base_url"]
            ),
        }

    async def get_camera_manager_settings(self) -> CameraManagerSettings:
        """CameraManager settings with env-var precedence over the database."""
        return camera_manager_settings(await fetch_settings_crud.get_settings(self.db))

    async def get_protect_credentials(self) -> tuple[str, str, str, bool]:
        """(base_url, username, password, verify_ssl) with env-var precedence over the database."""
        return protect_credentials(await fetch_settings_crud.get_settings(self.db))

    # Owned reads for a request that then calls Protect or a camera: each commits before it
    # returns, so the call runs with no transaction open. They do NOT use this service's session.

    async def read_camera_manager_settings_owned(self) -> CameraManagerSettings:
        """get_camera_manager_settings, read in its own committed transaction."""
        return await read_camera_manager_settings()

    async def read_protect_credentials_owned(self) -> tuple[str, str, str, bool]:
        """get_protect_credentials, read in its own committed transaction."""
        return await read_protect_credentials()

    async def read_scheduler_settings_owned(self) -> SchedulerSettingsRead:
        """get_scheduler_settings, read in its own committed transaction."""
        return await read_scheduler_settings()

    async def update_fetch_settings(
        self, settings: dict[str, Any]
    ) -> FetchSettingsRead:
        """Update fetch settings."""
        return FetchSettingsRead.model_validate(
            await fetch_settings_crud.update_settings(self.db, obj_in=settings)
        )

    async def save_fetch_settings_durable(
        self,
        settings: dict[str, Any],
        *,
        reactivate_cameras: Sequence[str] = (),
        authorize: Callable[[AsyncSession], Awaitable[object]] | None = None,
    ) -> dict[str, Any]:
        """Save fetch settings in an OWNED, committed transaction so the FetchService worker
        (a separate session) reads them before sync_cameras() runs (§5e cross-process read).
        Delegates to the owned-session helper; does NOT use this service's handed session.
        Returns the API config in effect after the save (get_effective_api_config's shape)."""
        return _effective_api_config(
            await _save_fetch_settings_durable(
                settings,
                _refuse_an_unsafe_save,
                reactivate_cameras=reactivate_cameras,
                authorize=authorize,
            )
        )

    # Scheduler settings methods

    async def get_scheduler_settings(self) -> SchedulerSettingsRead:
        """Get scheduler settings."""
        return SchedulerSettingsRead.model_validate(
            await scheduler_settings_crud.get_settings(self.db)
        )

    async def update_scheduler_settings(
        self, settings: dict[str, Any]
    ) -> SchedulerSettingsRead:
        """Update scheduler settings, and with them which nights are still to be made."""
        stored = await scheduler_settings_crud.get_settings(self.db)
        return SchedulerSettingsRead.model_validate(
            await scheduler_settings_crud.update_settings(
                self.db,
                obj_in=settings | _nights_after_a_change(stored, settings),
            )
        )

    async def get_enabled_cameras(self) -> list[str] | None:
        """Get list of enabled cameras for scheduler, or None for all."""
        return await scheduler_settings_crud.get_enabled_cameras(self.db)

    async def get_enabled_intervals(self) -> list[int] | None:
        """Get list of enabled intervals for scheduler, or None for all."""
        return await scheduler_settings_crud.get_enabled_intervals(self.db)

    # Backup settings methods

    async def get_backup_settings(self) -> BackupSettingsRead:
        """Get backup settings."""
        return BackupSettingsRead.model_validate(
            await backup_settings_crud.get_settings(self.db)
        )

    async def update_backup_settings(
        self, settings: dict[str, Any]
    ) -> BackupSettingsRead:
        """Update backup settings."""
        return BackupSettingsRead.model_validate(
            await backup_settings_crud.update_settings(self.db, obj_in=settings)
        )


async def get_settings_service(db: AsyncSession) -> SettingsCoreService:
    """Factory function to create SettingsCoreService instance."""
    return SettingsCoreService(db)


def _effective_api_config(settings: FetchSettings) -> dict[str, Any]:
    """The Protect API config in effect: environment variables over the stored settings."""
    effective_base_url = config.UNIFI_PROTECT_BASE_URL or settings.base_url or ""
    effective_api_key = config.UNIFI_PROTECT_API_KEY or settings.api_key or ""
    effective_username = config.UNIFI_PROTECT_USERNAME or settings.username or ""
    effective_password = config.UNIFI_PROTECT_PASSWORD or settings.password or ""
    effective_verify_ssl = (
        config.UNIFI_PROTECT_VERIFY_SSL
        if config.UNIFI_PROTECT_BASE_URL
        else settings.verify_ssl
    )

    return {
        "base_url": effective_base_url,
        "api_key": effective_api_key,
        "username": effective_username,
        "password": effective_password,
        "verify_ssl": effective_verify_ssl,
        "from_env": bool(config.UNIFI_PROTECT_BASE_URL),
        "has_api_key": bool(effective_api_key),
        "has_base_url": bool(effective_base_url),
        "has_username": bool(effective_username),
        "has_password": bool(effective_password),
        "api_key_from_env": bool(config.UNIFI_PROTECT_API_KEY),
        "username_from_env": bool(config.UNIFI_PROTECT_USERNAME),
        "password_from_env": bool(config.UNIFI_PROTECT_PASSWORD),
    }
