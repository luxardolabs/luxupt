"""A form or a delete panel acts only on the user it was opened on.

SQLite gives a deleted user's id to the next user, so the id in the address is not enough.
"""

import re

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.user_crud import user_crud
from app.models.user_model import User
from app.utils.password_hash import verify_password

ADMIN_PASSWORD = "test-password-123"  # auth_client's
CAROLS = "carols-long-enough-password"
DAVES = "daves-long-enough-password"
NEW_PASSWORD = "a-long-enough-new-password"
STALE = "changed or was removed after you opened this"


@pytest.fixture
async def carol(auth_client: AsyncClient, db: AsyncSession) -> User:
    return await user_crud.create_user(
        db, username="carol", password=CAROLS, is_admin=False
    )


async def _opened_form(client: AsyncClient, user_id: int) -> str:
    page = await client.get(f"/system/partials/user-form?user_id={user_id}")
    found = re.search(r'name="user_fingerprint" value="([^"]+)"', page.text)
    return found[1] if found else ""


async def _delete_address(client: AsyncClient, user_id: int) -> str:
    panel = await client.get(f"/system/partials/user-delete-confirm/{user_id}")
    found = re.search(r'hx-delete="([^"]+)"', panel.text)
    assert found
    return found[1]


async def _replace(db: AsyncSession, old: User, username: str) -> User:
    old_id = old.id
    await user_crud.delete(db, id=old_id)
    new = await user_crud.create_user(
        db, username=username, password=DAVES, is_admin=False
    )
    assert new.id == old_id, "SQLite gave out a new id: this test shows nothing"
    return new


async def test_a_form_opened_on_a_deleted_user_does_not_change_the_next_one(
    auth_client: AsyncClient, db: AsyncSession, carol: User
) -> None:
    fingerprint = await _opened_form(auth_client, carol.id)
    dave = await _replace(db, carol, "dave")

    saved = await auth_client.post(
        f"/system/users/{dave.id}",
        data={
            "username": "carol",
            "password": NEW_PASSWORD,
            "confirm_password": NEW_PASSWORD,
            "current_password": ADMIN_PASSWORD,
            "user_fingerprint": fingerprint,
        },
    )

    await db.refresh(dave)
    assert dave.username == "dave"
    assert verify_password(DAVES, dave.password_hash)
    assert saved.status_code == 409
    assert STALE in saved.text


async def test_a_form_does_not_undo_a_rename_made_after_it_was_opened(
    auth_client: AsyncClient, db: AsyncSession, carol: User
) -> None:
    fingerprint = await _opened_form(auth_client, carol.id)
    await user_crud.update_user(db, carol, username="caroline")
    version = carol.session_version

    saved = await auth_client.post(
        f"/system/users/{carol.id}",
        data={"username": "carol", "user_fingerprint": fingerprint},
    )

    await db.refresh(carol)
    assert (carol.username, carol.session_version) == ("caroline", version)
    assert saved.status_code == 409


@pytest.mark.parametrize("was_admin", [True, False])
async def test_a_form_does_not_undo_a_role_change_made_after_it_was_opened(
    auth_client: AsyncClient, db: AsyncSession, carol: User, *, was_admin: bool
) -> None:
    await user_crud.update_user(db, carol, is_admin=was_admin)
    form = {
        "username": "carol",
        "user_fingerprint": await _opened_form(auth_client, carol.id),
    }
    if was_admin:
        form |= {
            "is_admin": "true",
            "password": NEW_PASSWORD,
            "confirm_password": NEW_PASSWORD,
            "current_password": ADMIN_PASSWORD,
        }
    await user_crud.update_user(db, carol, is_admin=not was_admin)

    saved = await auth_client.post(f"/system/users/{carol.id}", data=form)

    await db.refresh(carol)
    assert carol.is_admin is not was_admin
    assert saved.status_code == 409


async def test_a_delete_panel_opened_on_a_deleted_user_keeps_the_next_one(
    auth_client: AsyncClient, db: AsyncSession, carol: User
) -> None:
    address = await _delete_address(auth_client, carol.id)
    await _replace(db, carol, "dave")

    deleted = await auth_client.delete(address.replace("&amp;", "&"))

    assert await user_crud.get_by_username(db, "dave") is not None
    assert deleted.status_code == 409
    assert STALE in deleted.text


async def test_a_request_that_names_no_user_is_refused(
    auth_client: AsyncClient, db: AsyncSession, carol: User
) -> None:
    saved = await auth_client.post(
        f"/system/users/{carol.id}", data={"username": "renamed"}
    )
    deleted = await auth_client.delete(f"/system/users/{carol.id}")

    assert (saved.status_code, deleted.status_code) == (409, 409)
    await db.refresh(carol)
    assert carol.username == "carol"


async def test_a_stale_form_uses_up_no_password_try(
    auth_client: AsyncClient, carol: User
) -> None:
    form = {
        "username": "carol",
        "password": NEW_PASSWORD,
        "confirm_password": NEW_PASSWORD,
    }
    for _ in range(6):
        stale = await auth_client.post(
            f"/system/users/{carol.id}",
            data={**form, "current_password": "wrong", "user_fingerprint": "old"},
        )
        assert stale.status_code == 409

    saved = await auth_client.post(
        f"/system/users/{carol.id}",
        data={
            **form,
            "current_password": ADMIN_PASSWORD,
            "user_fingerprint": await _opened_form(auth_client, carol.id),
        },
    )
    assert saved.status_code == 200


async def test_a_sign_in_after_the_form_was_opened_does_not_make_it_stale(
    auth_client: AsyncClient, db: AsyncSession, carol: User
) -> None:
    fingerprint = await _opened_form(auth_client, carol.id)
    await user_crud.update_last_login(db, carol.id)

    saved = await auth_client.post(
        f"/system/users/{carol.id}",
        data={"username": "carol", "user_fingerprint": fingerprint},
    )

    assert saved.status_code == 200


async def test_a_second_click_cannot_put_an_error_over_a_change_that_was_made(
    auth_client: AsyncClient, carol: User
) -> None:
    """The button is off while the request runs, and stays off, in its place, once it worked."""
    carol_id = carol.id
    form = await auth_client.get(f"/system/partials/user-form?user_id={carol_id}")
    panel = await auth_client.get(f"/system/partials/user-delete-confirm/{carol_id}")
    data = {"username": "caroline", "user_fingerprint": "old"}
    refused = await auth_client.post(f"/system/users/{carol_id}", data=data)
    data["user_fingerprint"] = await _opened_form(auth_client, carol_id)
    saved = await auth_client.post(f"/system/users/{carol_id}", data=data)

    assert 'hx-disabled-elt="#user-panel-action button"' in form.text
    assert 'hx-disabled-elt="this"' in panel.text
    for page in (form, panel):
        assert page.text.count('<span id="user-panel-action">') == 1
    done = saved.text.split('<span id="user-panel-action" hx-swap-oob="true">')[1]
    assert re.search(r"<button[^>]*\sdisabled\s[^>]*>.*?Save\s*</button>", done, re.S)
    assert "hx-swap-oob" not in refused.text


async def test_an_open_form_and_panel_act_on_their_user(
    auth_client: AsyncClient, db: AsyncSession, carol: User
) -> None:
    carol_id = carol.id
    saved = await auth_client.post(
        f"/system/users/{carol_id}",
        data={
            "username": "caroline",
            "user_fingerprint": await _opened_form(auth_client, carol_id),
        },
    )
    address = await _delete_address(auth_client, carol_id)
    deleted = await auth_client.delete(address.replace("&amp;", "&"))

    assert (saved.status_code, deleted.status_code) == (200, 200)
    assert await user_crud.get_by_username(db, "caroline") is None
