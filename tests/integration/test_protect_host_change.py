"""A Protect settings save never sends a stored secret to a host it was not saved for.

The stored API key and password are never shown on the settings panel, and the camera sync after a
save sends the key to the saved host (the connection test sends the password). So a stolen admin
session must not be able to read them back by saving a host it controls: a new host is refused
unless each stored secret is retyped or removed in the same save, and refused outright while a
secret comes from the environment.
"""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

import app.services.views.cameras_view_service as cameras_view_module
from app.core import config
from app.models.fetch_settings_model import FetchSettings
from app.web.main import app

FORM = {
    "enabled": "true",
    "intervals": "60",
    "default_capture_method": "auto",
    "default_rtsp_quality": "high",
    "rtsp_output_format": "png",
}
OLD = "https://protect.example.test"
NEW = "https://attacker.example.test"


@pytest.fixture
def syncs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each camera sync the save starts, by the base URL saved at the time: none reach a network."""
    calls: list[str] = []

    class _FetchService:
        async def sync_cameras(self) -> int:
            calls.append("sync")
            return 0

        async def close(self) -> None:
            """Nothing was opened."""

    monkeypatch.setattr(cameras_view_module, "FetchService", _FetchService)
    for name in (
        "UNIFI_PROTECT_BASE_URL",
        "UNIFI_PROTECT_API_KEY",
        "UNIFI_PROTECT_PASSWORD",
    ):
        monkeypatch.setattr(config, name, "")
    return calls


async def _stored(db: AsyncSession) -> FetchSettings:
    settings = await db.get(FetchSettings, 1)
    assert settings is not None
    settings.base_url = OLD
    settings.api_key = "stored-key-1234"
    settings.password = "stored-password-1234"
    await db.flush()
    return settings


async def _save(client: AsyncClient, **fields: str) -> str:
    resp = await client.post(
        app.url_path_for("cameras.save_fetch_settings"), data={**FORM, **fields}
    )
    assert resp.status_code == (200 if "Settings saved" in resp.text else 400)
    return resp.text


async def _base_url(db: AsyncSession) -> str | None:
    settings = await db.get(FetchSettings, 1, populate_existing=True)
    assert settings is not None
    return settings.base_url


async def test_a_new_host_with_blank_secrets_is_refused_and_nothing_is_sent(
    auth_client: AsyncClient, db: AsyncSession, syncs: list[str]
) -> None:
    await _stored(db)

    page = await _save(auth_client, base_url=NEW)

    assert "needs the stored API key and password retyped or removed" in page
    assert await _base_url(db) == OLD
    assert syncs == []


async def test_a_new_host_with_only_the_key_retyped_is_still_refused_for_the_password(
    auth_client: AsyncClient, db: AsyncSession, syncs: list[str]
) -> None:
    await _stored(db)

    page = await _save(auth_client, base_url=NEW, api_key="typed-new-key-1234")

    assert "needs the stored password retyped or removed" in page
    assert await _base_url(db) == OLD
    assert syncs == []


async def test_a_new_host_with_each_secret_retyped_or_removed_is_saved(
    auth_client: AsyncClient, db: AsyncSession, syncs: list[str]
) -> None:
    await _stored(db)

    await _save(
        auth_client,
        base_url=NEW,
        api_key="typed-new-key-1234",
        remove_password="true",
    )

    assert await _base_url(db) == NEW
    assert syncs == ["sync"]


async def test_the_same_host_with_blank_secrets_is_saved(
    auth_client: AsyncClient, db: AsyncSession, syncs: list[str]
) -> None:
    await _stored(db)

    await _save(auth_client, base_url=f"{OLD}/proxy/protect/integration/v1")

    assert await _base_url(db) == f"{OLD}/proxy/protect/integration/v1"
    assert syncs == ["sync"]


async def test_clearing_then_setting_a_host_cannot_carry_a_stored_secret(
    auth_client: AsyncClient, db: AsyncSession, syncs: list[str]
) -> None:
    await _stored(db)

    await _save(auth_client, base_url="")
    assert await _base_url(db) is None
    page = await _save(auth_client, base_url=NEW)

    assert "retyped or removed" in page
    assert await _base_url(db) is None


async def test_an_environment_secret_refuses_a_host_change_outright(
    auth_client: AsyncClient,
    db: AsyncSession,
    syncs: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _stored(db)
    monkeypatch.setattr(config, "UNIFI_PROTECT_API_KEY", "env-key-1234")

    page = await _save(
        auth_client,
        base_url=NEW,
        api_key="typed-new-key-1234",
        remove_password="true",
    )

    assert "set by the environment" in page
    assert await _base_url(db) == OLD
    assert syncs == []
