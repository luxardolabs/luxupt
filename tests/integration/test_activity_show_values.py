"""An activity filter value outside ActivityType is no 500.

Enum columns refuse a string outside their enum (str_enum's validate_strings), and a comparison
against one raises the same way, so every `show` value the activity pages accept must reach the
query as a member or as no filter at all.
"""

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.user_crud import user_crud
from app.web.main import app

PASSWORD = "a-long-enough-password"


@pytest_asyncio.fixture
async def viewer(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    """A signed-in non-admin whose client receives the app's 500 instead of the re-raise."""
    await user_crud.create_user(
        db, username="activity-viewer", password=PASSWORD, is_admin=False
    )
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="https://test") as ac:
        resp = await ac.post(
            "/login", data={"username": "activity-viewer", "password": PASSWORD}
        )
        assert resp.status_code in (302, 303)
        yield ac


@pytest.mark.parametrize("show", ["problems", "all", "capture_failed"])
async def test_known_show_values_render(viewer: AsyncClient, show: str) -> None:
    for path in ("/activity", "/partials/activity"):
        resp = await viewer.get(f"{path}?show={show}")
        assert resp.status_code < 500, (path, show, resp.status_code)


@pytest.mark.parametrize("show", ["bogus", "warning", "CAPTURE_FAILED"])
async def test_unknown_show_value_is_no_500(viewer: AsyncClient, show: str) -> None:
    for path in ("/activity", "/partials/activity"):
        resp = await viewer.get(f"{path}?show={show}")
        assert resp.status_code < 500, (path, show, resp.status_code)
