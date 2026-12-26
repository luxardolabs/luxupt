"""An environment value wins over a saved Protect setting, and the settings panel says so.

A field the environment sets takes no input, so nothing typed there can be saved and then ignored,
and saving the panel keeps the stored values the environment hides.
"""

import re

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

import app.services.views.cameras_view_service as cameras_view_module
from app.core import config
from app.models.fetch_settings_model import FetchSettings
from app.web.main import app

VARIABLES = {
    "base_url": "UNIFI_PROTECT_BASE_URL",
    "api_key": "UNIFI_PROTECT_API_KEY",
    "username": "UNIFI_PROTECT_USERNAME",
    "password": "UNIFI_PROTECT_PASSWORD",
}
ENVIRONMENT = {
    "base_url": "https://env-console.invalid/proxy/protect/integration/v1",
    "api_key": "env-key-1234",
    "username": "env-user",
    "password": "env-password-1234",
}
STORED = {
    "base_url": "https://stored-console.invalid/proxy/protect/integration/v1",
    "api_key": "stored-key-1234",
    "username": "stored-user",
    "password": "stored-password-1234",
}


@pytest.fixture(autouse=True)
def _nothing_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in VARIABLES.values():
        monkeypatch.setattr(config, variable, "")

    class _FetchService:
        async def sync_cameras(self) -> int:
            return 0

        async def close(self) -> None:
            """Nothing was opened."""

    monkeypatch.setattr(cameras_view_module, "FetchService", _FetchService)


async def _store(db: AsyncSession, **values: object) -> None:
    settings = await db.get(FetchSettings, 1)
    assert settings is not None
    for name, value in values.items():
        setattr(settings, name, value)
    await db.flush()


async def _panel(client: AsyncClient) -> str:
    response = await client.get(app.url_path_for("cameras.fetch_settings_panel"))
    assert response.status_code == 200
    return response.text


def _inputs(page: str, name: str) -> list[str]:
    return re.findall(rf'<input[^>]*\bname="{name}"[^>]*>', page)


def _editable(page: str, name: str) -> bool:
    return any('type="hidden"' not in field for field in _inputs(page, name))


@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("name", list(VARIABLES))
async def test_a_value_the_environment_sets_takes_no_input(
    auth_client: AsyncClient,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    stored: bool,
) -> None:
    if stored:
        await _store(db, **STORED)
    monkeypatch.setattr(config, VARIABLES[name], ENVIRONMENT[name])

    page = await _panel(auth_client)

    assert f"Set by {VARIABLES[name]} in the environment" in page
    assert not _editable(page, name)
    assert page.count("is used instead of one saved here") == 1
    for other in VARIABLES.keys() - {name}:
        assert _editable(page, other)
        assert f"Set by {VARIABLES[other]} " not in page
    for secret in ("api_key", "password"):
        assert ENVIRONMENT[secret] not in page
        assert STORED[secret] not in page


@pytest.mark.parametrize("verify", [False, True])
async def test_verify_ssl_follows_the_environment_with_the_base_url(
    auth_client: AsyncClient,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    verify: bool,
) -> None:
    await _store(db, verify_ssl=not verify)
    assert _editable(await _panel(auth_client), "verify_ssl")

    monkeypatch.setattr(config, "UNIFI_PROTECT_BASE_URL", ENVIRONMENT["base_url"])
    monkeypatch.setattr(config, "UNIFI_PROTECT_VERIFY_SSL", verify)
    page = await _panel(auth_client)

    assert not _editable(page, "verify_ssl")
    shown = page[: page.index("Set by UNIFI_PROTECT_VERIFY_SSL")]
    assert (
        shown.rstrip()
        .rsplit('<span class="truncate">', 1)[1]
        .startswith("On" if verify else "Off")
    )


async def test_saving_the_panel_keeps_the_stored_values_the_environment_hides(
    auth_client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _store(db, **STORED, verify_ssl=True)
    for name, variable in VARIABLES.items():
        monkeypatch.setattr(config, variable, ENVIRONMENT[name])
    page = await _panel(auth_client)
    form = {
        "enabled": "true",
        "intervals": "60",
        "default_capture_method": "auto",
        "default_rtsp_quality": "high",
        "rtsp_output_format": "png",
    }
    for name in (*VARIABLES, "verify_ssl"):
        for field in _inputs(page, name):
            value = re.search(r'value="([^"]*)"', field)
            assert value is not None
            form[name] = value[1]

    response = await auth_client.post(
        app.url_path_for("cameras.save_fetch_settings"), data=form
    )

    assert response.status_code == 200
    assert "Settings saved" in response.text
    settings = await db.get(FetchSettings, 1, populate_existing=True)
    assert settings is not None
    assert {name: getattr(settings, name) for name in STORED} == STORED
    assert settings.verify_ssl is True


async def test_a_saved_secret_the_environment_hides_can_still_be_removed(
    auth_client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _store(db, **STORED)
    assert "is used instead of one saved here" not in await _panel(auth_client)
    monkeypatch.setattr(config, "UNIFI_PROTECT_API_KEY", ENVIRONMENT["api_key"])

    page = await _panel(auth_client)

    assert _editable(page, "remove_api_key")
    assert page.count("Not in use while the environment sets one") == 1


async def test_the_login_is_said_to_be_needed_for_clips(
    auth_client: AsyncClient,
) -> None:
    assert "Clips and timelapses made from recordings need this" in await _panel(
        auth_client
    )


async def test_the_sign_in_page_carries_the_plain_http_notice_hidden(
    client: AsyncClient, db: AsyncSession, auth_client: AsyncClient
) -> None:
    client.cookies.clear()
    page = (await client.get("/login")).text

    notice = re.search(r'<div id="plain-http-notice"[^>]*>', page)
    assert notice is not None
    assert " hidden " in notice[0]
    assert "/static/js/plain-http-notice.js?v=" in page
    assert (await client.get("/static/js/plain-http-notice.js")).status_code == 200
