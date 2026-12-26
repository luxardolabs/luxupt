"""Signing out ends every session the user has, on the server, and nobody else's."""

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.user_crud import user_crud
from app.web.auth import COOKIE_NAME
from app.web.main import app

PASSWORD = "a-long-enough-password"


def _browser(cookie: str = "") -> AsyncClient:
    browser = AsyncClient(transport=ASGITransport(app=app), base_url="https://test")
    if cookie:
        browser.cookies.set(COOKIE_NAME, cookie)
    return browser


async def _sign_in(username: str) -> str:
    async with _browser() as browser:
        answer = await browser.post(
            "/login", data={"username": username, "password": PASSWORD}
        )
        assert answer.status_code == 302
        return browser.cookies[COOKIE_NAME]


async def _signed_in(cookie: str) -> bool:
    async with _browser(cookie) as browser:
        answer = await browser.get("/account/password")
    return answer.status_code == 200


async def test_signing_out_ends_the_users_other_browsers_and_no_one_elses(
    db: AsyncSession,
) -> None:
    await user_crud.create_user(db, username="ann", password=PASSWORD)
    await user_crud.create_user(db, username="ben", password=PASSWORD)
    desk, phone, other = (
        await _sign_in("ann"),
        await _sign_in("ann"),
        await _sign_in("ben"),
    )

    async with _browser(desk) as browser:
        answer = await browser.post("/logout")
        assert f'{COOKIE_NAME}=""; expires=' in answer.headers["set-cookie"]

    assert (answer.status_code, answer.headers["location"]) == (303, "/login")
    assert [await _signed_in(c) for c in (desk, phone, other)] == [False, False, True]
    assert await _signed_in(await _sign_in("ann"))


async def test_a_user_who_must_change_their_password_can_sign_out(
    db: AsyncSession,
) -> None:
    await user_crud.create_user(
        db, username="new", password=PASSWORD, must_change_password=True
    )
    cookie = await _sign_in("new")

    async with _browser(cookie) as browser:
        held_on = await browser.get("/cameras", follow_redirects=True)
        answer = await browser.post("/logout")

    assert held_on.url.path == "/account/password"
    assert 'action="/logout"' in held_on.text
    assert answer.headers["location"] == "/login"
    assert not await _signed_in(cookie)


@pytest.mark.parametrize("cookie", ["", "not-a-token"])
async def test_signing_out_with_no_session_goes_to_the_login_page(
    db: AsyncSession, cookie: str
) -> None:
    await user_crud.create_user(db, username="ann", password=PASSWORD)

    async with _browser(cookie) as browser:
        answer = await browser.post("/logout")

    assert answer.headers["location"] == "/login"


async def test_a_link_cannot_sign_a_user_out(db: AsyncSession) -> None:
    await user_crud.create_user(db, username="ann", password=PASSWORD)
    cookie = await _sign_in("ann")

    async with _browser(cookie) as browser:
        answer = await browser.get("/logout")

    assert answer.status_code == 405
    assert await _signed_in(cookie)


async def test_every_page_signs_out_with_a_form(auth_client: AsyncClient) -> None:
    page = (await auth_client.get("/cameras")).text

    assert page.count('<form method="post" action="/logout"') == 2  # desktop, phone
    assert 'href="/logout"' not in page
