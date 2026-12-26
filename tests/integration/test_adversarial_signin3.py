"""Round three: what is left to get wrong in the sign-in, sign-out and user form change."""

import re

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.user_crud import user_crud
from app.web.auth import COOKIE_NAME

PASSWORD = "a-long-enough-password"
OWN = {"Origin": "https://test", "Sec-Fetch-Site": "same-origin"}


async def _fingerprint(client: AsyncClient, user_id: int) -> str:
    page = await client.get(f"/system/partials/user-form?user_id={user_id}")
    found = re.search(r'name="user_fingerprint" value="([^"]+)"', page.text)
    assert found
    return found[1]


@pytest.mark.parametrize("origin", ["https://test", "null"])
async def test_this_sites_own_sign_in_works_whatever_the_referrer_policy(
    client: AsyncClient, db: AsyncSession, origin: str
) -> None:
    """A page under `Referrer-Policy: no-referrer` posts its own form with `Origin: null` and
    `Sec-Fetch-Site: same-origin` (Chromium, Firefox and WebKit)."""
    await user_crud.create_user(db, username="ann", password=PASSWORD)
    answer = await client.post(
        "/login",
        data={"username": "ann", "password": PASSWORD},
        headers={"Origin": origin, "Sec-Fetch-Site": "same-origin"},
    )
    assert answer.status_code == 302


async def test_a_saved_answer_replaces_only_its_own_panels_button(
    auth_client: AsyncClient, db: AsyncSession
) -> None:
    """A late answer is swapped into whatever panel is open: its button must be found by an id that
    only the panel it answers has."""
    anna = await user_crud.create_user(db, username="anna", password=PASSWORD)
    berta = await user_crud.create_user(db, username="berta", password=PASSWORD)
    anna_id, berta_id = anna.id, berta.id
    fingerprint = await _fingerprint(auth_client, anna_id)
    other = await auth_client.get(f"/system/partials/user-form?user_id={berta_id}")
    delete = await auth_client.get(f"/system/partials/user-delete-confirm/{berta_id}")
    saved = await auth_client.post(
        f"/system/users/{anna_id}",
        data={"username": "anna", "is_admin": "true", "user_fingerprint": fingerprint},
    )
    assert saved.status_code == 200
    swapped = re.findall(r'id="([^"]+)" hx-swap-oob="true"', saved.text)
    assert swapped
    assert [i for i in swapped if f'id="{i}"' in other.text + delete.text] == []


@pytest.mark.parametrize(
    "created",
    ["2024-01-02 03:04:05", "2024-01-02 03:04:05.000001", "2024-01-02T03:04:05"],
)
@pytest.mark.parametrize("name", ["o'neil \"<b>&amp;", "Zoë \u202e x"])
async def test_control_odd_rows_can_be_edited_and_deleted(
    auth_client: AsyncClient, db: AsyncSession, name: str, created: str
) -> None:
    user = await user_crud.create_user(
        db, username=name, password=PASSWORD, is_admin=False
    )
    user_id = user.id
    await db.execute(
        text("UPDATE users SET created_at = :c WHERE id = :i"),
        {"c": created, "i": user_id},
    )
    db.expire_all()
    saved = await auth_client.post(
        f"/system/users/{user_id}",
        data={
            "username": name,
            "user_fingerprint": await _fingerprint(auth_client, user_id),
        },
    )
    panel = await auth_client.get(f"/system/partials/user-delete-confirm/{user_id}")
    address = re.search(r'hx-delete="([^"]+)"', panel.text)
    assert address
    gone = await auth_client.delete(address[1].replace("&amp;", "&"))
    assert (saved.status_code, gone.status_code) == (200, 200)


@pytest.mark.parametrize("host", ["TEST", "test.", "test:443", "Test.:8443"])
async def test_control_host_spellings_sign_in(
    client: AsyncClient, db: AsyncSession, host: str
) -> None:
    await user_crud.create_user(db, username="ann", password=PASSWORD)
    answer = await client.post(
        "/login",
        data={"username": "ann", "password": PASSWORD},
        headers={"Host": host, **OWN},
    )
    assert answer.status_code == 302


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Referer": "https://test/login"}, 302),
        ({"Referer": "https://test:9443/x"}, 403),
        ({"Referer": "https://evil.example/x"}, 403),
        ({"Origin": "null"}, 403),
        ({"Origin": "http://test"}, 403),
        ({}, 302),
        ({"X-Forwarded-Host": "evil.example", "Origin": "https://evil.example"}, 403),
    ],
)
async def test_control_sources(
    client: AsyncClient, db: AsyncSession, headers: dict[str, str], status: int
) -> None:
    await user_crud.create_user(db, username="ann", password=PASSWORD)
    answer = await client.post(
        "/login", data={"username": "ann", "password": PASSWORD}, headers=headers
    )
    assert answer.status_code == status


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/../../logout",
        "/api/v1/%2e%2e/%2e%2e/logout",
        "/api/v1//logout",
        "//logout",
        "/logout/",
    ],
)
async def test_control_the_api_exemption_reaches_no_page(
    auth_client: AsyncClient, path: str
) -> None:
    await auth_client.post(
        path, headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}
    )
    assert (await auth_client.get("/account/password")).status_code == 200


async def test_control_a_cookie_opens_no_api_route_and_a_key_with_one_is_judged_alone(
    auth_client: AsyncClient,
) -> None:
    evil = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}
    for headers in (evil, {**evil, "Authorization": "Bearer nope"}):
        answer = await auth_client.post(
            "/api/v1/clip-events", json={}, headers=headers
        )
        assert answer.status_code == 401
    assert (await auth_client.get("/account/password")).status_code == 200


async def test_control_an_ended_session_signs_out_nobody(
    auth_client: AsyncClient, client: AsyncClient, db: AsyncSession
) -> None:
    old = client.cookies[COOKIE_NAME]
    await auth_client.post("/logout", headers=OWN)
    answer = await client.post(
        "/login", data={"username": "testadmin", "password": "test-password-123"}
    )
    assert answer.status_code == 302
    new = client.cookies[COOKIE_NAME]
    client.cookies.clear()
    client.cookies.set(COOKIE_NAME, old)
    await client.post("/logout", headers=OWN)
    client.cookies.clear()
    client.cookies.set(COOKIE_NAME, new)
    assert (await client.get("/account/password")).status_code == 200


async def test_control_a_viewer_can_use_none_of_the_user_routes(
    client: AsyncClient, db: AsyncSession
) -> None:
    viewer = await user_crud.create_user(
        db, username="vic", password=PASSWORD, is_admin=False
    )
    viewer_id = viewer.id
    await client.post("/login", data={"username": "vic", "password": PASSWORD})
    codes = [
        (await client.get(f"/system/partials/user-form?user_id={viewer_id}")).status_code,
        (
            await client.post(f"/system/users/{viewer_id}", data={"username": "vic"})
        ).status_code,
        (await client.delete(f"/system/users/{viewer_id}")).status_code,
    ]
    assert codes == [403, 403, 403]
