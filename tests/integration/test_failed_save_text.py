"""A save the database refuses says so on the page, and never shows the SQL or its values."""

from collections.abc import Callable
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import IntegrityError, OperationalError

from app.crud.fetch_settings_crud import fetch_settings_crud
from app.utils.error_text import shown_error
from app.web.main import app

SECRET = "protect-password-in-the-statement"
FORM = {
    "default_capture_method": "auto",
    "default_rtsp_quality": "high",
    "rtsp_output_format": "png",
    "username": "someone",
    "password": SECRET,
}


def _database_error(kind: type[Exception], text: str) -> Exception:
    build: Callable[..., Exception] = kind
    return build("UPDATE fetch_settings SET password=?", (SECRET,), Exception(text))


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (_database_error(OperationalError, "database is locked"), "database is busy"),
        (_database_error(IntegrityError, "NOT NULL failed"), "database refused it"),
    ],
)
async def test_a_refused_settings_save_is_shown_without_its_statement(
    auth_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    shown: str,
) -> None:
    async def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(fetch_settings_crud, "update_settings", refuse)

    page = await auth_client.post(
        app.url_path_for("cameras.save_fetch_settings"),
        data=FORM,
    )

    assert "Settings not saved" in page.text
    assert shown in page.text
    assert SECRET not in page.text
    assert "UPDATE" not in page.text


def test_other_errors_keep_their_own_words() -> None:
    assert shown_error(ValueError("camera is offline")) == "camera is offline"
    assert shown_error(TimeoutError()) == "TimeoutError"
