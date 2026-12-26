"""Giving someone access through the user form asks for the acting administrator's own password.

A stolen administrator session would otherwise make itself an account that outlives the session: a
new administrator, a password set on an existing one, or an existing user promoted.
"""

import asyncio

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.user_crud import user_crud
from app.db.database import get_db_context
from app.models.user_model import User
from app.utils.password_hash import verify_password
from app.web.rate_limit import limiter
from tests.user_form import user_fingerprint

PASSWORD = "a-long-enough-password"
NEW_PASSWORD = "another-long-password-2"
WRONG = "not-it-at-all-123"
VIEWER_PASSWORD = "the-viewers-own-password"
SET_PASSWORD = {"password": NEW_PASSWORD, "confirm_password": NEW_PASSWORD}


@pytest.fixture
async def admin(client: AsyncClient, db: AsyncSession) -> User:
    user = await user_crud.create_user(
        db, username="owner", password=PASSWORD, is_admin=True
    )
    signed_in = await client.post(
        "/login", data={"username": "owner", "password": PASSWORD}
    )
    assert signed_in.status_code == 302
    return user


@pytest.fixture
async def viewer(admin: User, db: AsyncSession) -> User:
    return await user_crud.create_user(
        db, username="viewer", password=VIEWER_PASSWORD, is_admin=False
    )


async def _guess_five_times(client: AsyncClient) -> None:
    for _ in range(5):
        wrong = await client.post(
            "/system/users",
            data={"username": "extra", **SET_PASSWORD, "current_password": WRONG},
        )
        assert wrong.status_code == 403


@pytest.mark.parametrize(
    ("current_password", "status", "says"),
    [
        ("", 400, "Enter your own password"),
        (WRONG, 403, "Your own password is not correct"),
        (PASSWORD, 200, "created successfully"),
    ],
)
@pytest.mark.parametrize("role", [{}, {"is_admin": "true"}])
async def test_adding_a_user_asks_for_your_own_password(
    client: AsyncClient,
    db: AsyncSession,
    admin: User,
    role: dict[str, str],
    current_password: str,
    status: int,
    says: str,
) -> None:
    resp = await client.post(
        "/system/users",
        data={
            "username": "extra",
            **SET_PASSWORD,
            **role,
            "current_password": current_password,
        },
    )

    assert resp.status_code == status
    assert says in resp.text
    added = await user_crud.get_by_username(db, "extra")
    assert (added is not None) is (status == 200)


@pytest.mark.parametrize("change", [SET_PASSWORD, {"is_admin": "true"}])
@pytest.mark.parametrize(
    ("current_password", "status"),
    [("", 400), (WRONG, 403), (VIEWER_PASSWORD, 403), (PASSWORD, 200)],
)
async def test_giving_a_user_access_asks_for_your_own_password(
    client: AsyncClient,
    db: AsyncSession,
    viewer: User,
    change: dict[str, str],
    current_password: str,
    status: int,
) -> None:
    resp = await client.post(
        f"/system/users/{viewer.id}",
        data={
            "username": "viewer",
            **change,
            "current_password": current_password,
            "user_fingerprint": user_fingerprint(viewer),
        },
    )

    assert resp.status_code == status
    await db.refresh(viewer)
    changed = viewer.is_admin or verify_password(NEW_PASSWORD, viewer.password_hash)
    assert changed is (status == 200)


async def test_an_edit_that_gives_no_access_asks_nothing(
    client: AsyncClient, db: AsyncSession, admin: User
) -> None:
    other = await user_crud.create_user(
        db, username="second", password=PASSWORD, is_admin=True
    )

    renamed = await client.post(
        f"/system/users/{other.id}",
        data={
            "username": "renamed",
            "is_admin": "true",
            "user_fingerprint": user_fingerprint(other),
        },
    )
    await db.refresh(other)
    demoted = await client.post(
        f"/system/users/{other.id}",
        data={"username": "renamed", "user_fingerprint": user_fingerprint(other)},
    )

    assert (renamed.status_code, demoted.status_code) == (200, 200)
    await db.refresh(other)
    assert (other.username, other.is_admin) == ("renamed", False)


async def test_five_wrong_tries_lock_the_user_form_and_the_password_page(
    client: AsyncClient, db: AsyncSession, admin: User
) -> None:
    await _guess_five_times(client)

    locked = await client.post(
        "/system/users",
        data={"username": "extra", **SET_PASSWORD, "current_password": PASSWORD},
    )
    limiter.reset()
    own_page = await client.post(
        "/account/password",
        data={
            "current_password": PASSWORD,
            "new_password": NEW_PASSWORD,
            "confirm_password": NEW_PASSWORD,
        },
    )

    assert locked.status_code == 429
    assert "Too many wrong current passwords" in locked.text
    assert await user_crud.get_by_username(db, "extra") is None
    assert own_page.status_code == 429


async def test_wrong_tries_on_the_password_page_lock_the_edit_form(
    client: AsyncClient, db: AsyncSession, viewer: User
) -> None:
    for _ in range(5):
        limiter.reset()
        await client.post(
            "/account/password",
            data={
                "current_password": WRONG,
                "new_password": NEW_PASSWORD,
                "confirm_password": NEW_PASSWORD,
            },
        )

    locked = await client.post(
        f"/system/users/{viewer.id}",
        data={
            "username": "viewer",
            "is_admin": "true",
            "current_password": PASSWORD,
            "user_fingerprint": user_fingerprint(viewer),
        },
    )

    assert locked.status_code == 429
    await db.refresh(viewer)
    assert not viewer.is_admin


async def test_guesses_sent_together_get_five_comparisons(
    client: AsyncClient, real_commits: None
) -> None:
    async with get_db_context() as db:
        await user_crud.create_user(
            db, username="owner", password=PASSWORD, is_admin=True
        )
    await client.post("/login", data={"username": "owner", "password": PASSWORD})

    answers = await asyncio.gather(
        *(
            client.post(
                "/system/users",
                data={
                    "username": f"extra{n}",
                    **SET_PASSWORD,
                    "current_password": f"{WRONG}{n}",
                },
            )
            for n in range(12)
        )
    )

    codes = [answer.status_code for answer in answers]
    assert (codes.count(403), codes.count(429)) == (5, 7)


SURROGATE = b"+2AA-aaaaaaaaaaaa"  # UTF-7 for a lone surrogate, then ASCII


@pytest.mark.parametrize(
    ("changed", "status", "says"),
    [
        ({"current_password": SURROGATE}, 403, "Your own password is not correct"),
        (
            {"password": SURROGATE, "confirm_password": SURROGATE},
            400,
            "cannot be stored",
        ),
    ],
)
@pytest.mark.parametrize("edit", [False, True])
async def test_text_utf8_cannot_hold_is_refused(
    client: AsyncClient,
    viewer: User,
    changed: dict[str, bytes],
    status: int,
    says: str,
    *,
    edit: bool,
) -> None:
    fields = {
        "username": b"viewer" if edit else b"extra",
        "user_fingerprint": user_fingerprint(viewer).encode(),
        "password": NEW_PASSWORD.encode(),
        "confirm_password": NEW_PASSWORD.encode(),
        "current_password": PASSWORD.encode(),
        **changed,
    }
    body = b"".join(
        b'--b\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n'
        % (name.encode(), value)
        for name, value in fields.items()
    )

    resp = await client.post(
        f"/system/users/{viewer.id}" if edit else "/system/users",
        content=body + b"--b--\r\n",
        headers={"Content-Type": "multipart/form-data; boundary=b; charset=utf-7"},
    )

    assert resp.status_code == status
    assert says in resp.text


async def test_the_right_password_clears_the_count(
    client: AsyncClient, admin: User
) -> None:
    for name in ("first", "second"):
        for _ in range(4):
            wrong = await client.post(
                "/system/users",
                data={"username": name, **SET_PASSWORD, "current_password": WRONG},
            )
            assert wrong.status_code == 403
        right = await client.post(
            "/system/users",
            data={"username": name, **SET_PASSWORD, "current_password": PASSWORD},
        )
        assert right.status_code == 200


async def test_a_mistake_elsewhere_in_the_form_uses_up_no_try(
    client: AsyncClient, admin: User
) -> None:
    for _ in range(6):
        refused = await client.post(
            "/system/users",
            data={
                "username": "extra",
                "password": NEW_PASSWORD,
                "confirm_password": "something-else-entirely",
                "current_password": WRONG,
            },
        )
        assert refused.status_code == 400
        assert "Passwords do not match" in refused.text

    added = await client.post(
        "/system/users",
        data={"username": "extra", **SET_PASSWORD, "current_password": PASSWORD},
    )

    assert added.status_code == 200


async def test_the_form_asks_only_where_it_can_give_access(
    client: AsyncClient, admin: User, viewer: User
) -> None:
    field = 'name="current_password"'

    add = await client.get("/system/partials/user-form")
    edit = await client.get(f"/system/partials/user-form?user_id={viewer.id}")
    own = await client.get(f"/system/partials/user-form?user_id={admin.id}")

    assert field in add.text
    assert field in edit.text
    assert field not in own.text
