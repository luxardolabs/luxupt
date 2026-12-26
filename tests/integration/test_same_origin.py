"""A request another site's page sends changes nothing, and this site's own forms still work.

The browser says where a request came from (`Sec-Fetch-Site`, `Origin`). The JSON API is called with
a key, never the session, so an automation's request, which names no origin, is let through.
"""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.user_crud import user_crud
from app.models.user_model import User
from app.utils.password_hash import verify_password

ADMIN_PASSWORD = "test-password-123"  # auth_client's
OLD_PASSWORD = "an-old-long-enough-password"
NEW_PASSWORD = "a-long-enough-new-password"
FOREIGN = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}
# Another port of this app's own host: the browser sends it this app's cookies.
SAME_HOST_OTHER_PORT = {"Origin": "https://test:11000", "Sec-Fetch-Site": "same-site"}
# Another port of the other name in ALLOWED_HOSTS.
OTHER_NAME_OTHER_PORT = {
    "Origin": "https://localhost:9443",
    "Sec-Fetch-Site": "same-site",
}
SIBLING = {"Origin": "https://other.test", "Sec-Fetch-Site": "same-site"}
# What the app sees through nginx: the name without its port, and the browser's own origin with it.
THROUGH_NGINX = {
    "Host": "test",
    "X-Forwarded-Host": "test",
    "X-Forwarded-Proto": "https",
}


@pytest.fixture
async def viewer(db: AsyncSession) -> User:
    return await user_crud.create_user(
        db, username="viewer", password=OLD_PASSWORD, is_admin=False
    )


async def _set_password(
    client: AsyncClient, db: AsyncSession, viewer: User, headers: dict[str, str]
) -> tuple[int, bool]:
    form = await client.get(f"/system/partials/user-form?user_id={viewer.id}")
    marker = 'name="user_fingerprint" value="'
    fingerprint = (
        form.text.split(marker, 1)[1].split('"', 1)[0] if marker in form.text else ""
    )
    response = await client.post(
        f"/system/users/{viewer.id}",
        data={
            "username": "viewer",
            "password": NEW_PASSWORD,
            "confirm_password": NEW_PASSWORD,
            "current_password": ADMIN_PASSWORD,
            "user_fingerprint": fingerprint,
        },
        headers=headers,
    )
    await db.refresh(viewer)
    return response.status_code, verify_password(NEW_PASSWORD, viewer.password_hash)


@pytest.mark.parametrize(
    "headers", [FOREIGN, SAME_HOST_OTHER_PORT, OTHER_NAME_OTHER_PORT, SIBLING]
)
async def test_a_post_from_another_site_changes_no_password(
    auth_client: AsyncClient, db: AsyncSession, viewer: User, headers: dict[str, str]
) -> None:
    status, changed = await _set_password(auth_client, db, viewer, headers)

    assert (status, changed) == (403, False)


@pytest.mark.parametrize("origin", ["https://test", "https://test:11001"])
async def test_this_sites_own_form_works_on_443_and_on_a_published_port(
    auth_client: AsyncClient, db: AsyncSession, viewer: User, origin: str
) -> None:
    own = {**THROUGH_NGINX, "Origin": origin, "Sec-Fetch-Site": "same-origin"}

    status, changed = await _set_password(auth_client, db, viewer, own)

    assert (status, changed) == (200, True)


@pytest.mark.parametrize(
    ("origin", "status"),
    [("https://test", 303), ("https://test:8080", 303), ("https://test:9443", 403)],
)
async def test_a_browser_that_says_only_its_origin_is_judged_by_the_sites_ports(
    auth_client: AsyncClient, origin: str, status: int
) -> None:
    answer = await auth_client.post("/logout", headers={"Origin": origin})

    assert answer.status_code == status


async def test_another_site_cannot_sign_a_visitor_in(
    client: AsyncClient, viewer: User
) -> None:
    form = {"username": "viewer", "password": OLD_PASSWORD}

    refused = await client.post("/login", data=form, headers=FOREIGN)
    allowed = await client.post("/login", data=form, headers={"Origin": "https://test"})

    assert (refused.status_code, refused.headers.get("set-cookie")) == (403, None)
    assert allowed.status_code == 302


async def test_another_site_cannot_sign_a_user_out(auth_client: AsyncClient) -> None:
    refused = await auth_client.post("/logout", headers=FOREIGN)

    assert refused.status_code == 403
    assert (await auth_client.get("/cameras")).status_code == 200


@pytest.mark.parametrize("headers", [{}, FOREIGN])
async def test_the_json_api_asks_for_its_key_wherever_the_request_comes_from(
    client: AsyncClient, headers: dict[str, str]
) -> None:
    response = await client.post("/api/v1/clip-events", json={}, headers=headers)

    assert response.status_code == 401


async def test_a_refusal_carries_the_security_headers_and_an_id(
    client: AsyncClient,
) -> None:
    refused = await client.post("/login", headers=FOREIGN)

    assert refused.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in refused.headers["Content-Security-Policy"]
    assert refused.headers["X-Request-ID"]
