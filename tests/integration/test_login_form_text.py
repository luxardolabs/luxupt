"""Text the database or the hasher cannot take is refused by every sign-in and user form.

A client picks the form's charset, so it can send text no browser does: a lone surrogate (which UTF-8
cannot hold), a control character, a file where a text field belongs.
"""

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.user_crud import user_crud
from app.models.user_model import User
from app.web.main import app
from tests.user_form import user_fingerprint

PASSWORD = "test-password-123"  # auth_client's
OTHER_PASSWORD = "a-long-enough-password"
SURROGATE = b"\\ud800-long-enough-text"


async def _multipart(
    client: AsyncClient,
    path: str,
    fields: dict[str, bytes],
    *,
    charset: str = "unicode_escape",
    file_field: str = "",
) -> Response:
    parts = [
        b'--b\r\nContent-Disposition: form-data; name="%s"%s\r\n\r\n%s\r\n'
        % (
            name.encode(),
            b'; filename="x.txt"' if name == file_field else b"",
            value,
        )
        for name, value in fields.items()
    ]
    return await client.post(
        path,
        content=b"".join(parts) + b"--b--\r\n",
        headers={"Content-Type": f"multipart/form-data; boundary=b; charset={charset}"},
    )


@pytest.fixture
async def member(db: AsyncSession) -> User:
    return await user_crud.create_user(
        db, username="member", password=OTHER_PASSWORD, is_admin=False
    )


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({"username": b"member", "password": b"wrong"}, 400),
        ({"username": SURROGATE, "password": b"wrong"}, 400),
        ({"username": b"member", "password": SURROGATE}, 400),
        ({"username": b"nobody", "password": SURROGATE}, 400),
        ({"username": b"mem\\x00ber", "password": b"wrong"}, 400),
        ({"username": b"member"}, 400),
        ({}, 400),
        ({"username": b"member", "password": OTHER_PASSWORD.encode()}, 302),
    ],
)
async def test_the_login_form_refuses_text_it_cannot_look_up(
    client: AsyncClient, member: User, fields: dict[str, bytes], status: int
) -> None:
    answer = await _multipart(client, "/login", fields)

    assert answer.status_code == status


@pytest.mark.parametrize("file_field", ["username", "password"])
async def test_the_login_form_refuses_a_file(
    client: AsyncClient, member: User, file_field: str
) -> None:
    answer = await _multipart(
        client,
        "/login",
        {"username": b"member", "password": OTHER_PASSWORD.encode()},
        file_field=file_field,
    )

    assert 400 <= answer.status_code < 500


@pytest.mark.parametrize("charset", ["no-such-charset", "ascii", "utf-16"])
async def test_the_login_form_refuses_a_charset_it_cannot_read(
    client: AsyncClient, member: User, charset: str
) -> None:
    answer = await _multipart(
        client, "/login", {"username": b"\xff", "password": b"\xff"}, charset=charset
    )

    assert 400 <= answer.status_code < 500


@pytest.mark.parametrize(
    "username",
    [SURROGATE, b"evil\\nadmin", b"evil\\x00", b"ops\\tteam", b"ad\\u200bmin"],
)
@pytest.mark.parametrize("edit", [False, True])
async def test_a_new_login_holds_no_character_that_cannot_be_seen_or_stored(
    auth_client: AsyncClient,
    db: AsyncSession,
    member: User,
    username: bytes,
    *,
    edit: bool,
) -> None:
    answer = await _multipart(
        auth_client,
        f"/system/users/{member.id}" if edit else "/system/users",
        {
            "username": username,
            "password": OTHER_PASSWORD.encode(),
            "confirm_password": OTHER_PASSWORD.encode(),
            "current_password": PASSWORD.encode(),
            "user_fingerprint": user_fingerprint(member).encode(),
        },
    )

    assert answer.status_code == 400
    assert "Username refused" in answer.text
    names = (await db.scalars(select(User.username).order_by(User.username))).all()
    assert names == ["member", "testadmin"]


async def test_a_stored_login_the_policy_refuses_stays_editable(
    auth_client: AsyncClient, db: AsyncSession
) -> None:
    legacy = await user_crud.create_user(
        db, username="ops\tteam", password=OTHER_PASSWORD, is_admin=False
    )

    answer = await auth_client.post(
        f"/system/users/{legacy.id}",
        data={
            "username": "ops\tteam",
            "is_admin": "true",
            "current_password": PASSWORD,
            "user_fingerprint": user_fingerprint(legacy),
        },
    )

    await db.refresh(legacy)
    assert answer.status_code == 200
    assert (legacy.username, legacy.is_admin) == ("ops\tteam", True)


@pytest.mark.parametrize("field", ["current_password", "new_password"])
async def test_the_password_change_refuses_text_it_cannot_hash(
    auth_client: AsyncClient, field: str
) -> None:
    fields = {
        "current_password": PASSWORD.encode(),
        "new_password": OTHER_PASSWORD.encode(),
        "confirm_password": OTHER_PASSWORD.encode(),
        field: SURROGATE,
    }
    if field == "new_password":
        fields["confirm_password"] = SURROGATE

    answer = await _multipart(
        auth_client, app.url_path_for("account.change_password_submit"), fields
    )

    assert 400 <= answer.status_code < 500
    assert (await auth_client.get("/account/password")).status_code == 200
