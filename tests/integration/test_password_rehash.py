"""A stored hash made at an older cost is replaced by one at today's cost when its owner signs in.

The same password keeps working, and nothing else about the account moves: a sign-in is not a
password set, so the sessions already open stay open.
"""

import pytest
from argon2 import PasswordHasher
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user_model import User
from app.utils.password_hash import hash_password, needs_rehash, verify_password
from app.web.main import app

PASSWORD = "a-long-enough-password"
OLDER = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1)


async def _add_user(
    db: AsyncSession, password_hash: str, *, must_change_password: bool = False
) -> User:
    user = User(
        username="olduser",
        password_hash=password_hash,
        is_admin=True,
        must_change_password=must_change_password,
    )
    db.add(user)
    await db.flush()
    return user


async def _sign_in(client: AsyncClient, password: str) -> int:
    response = await client.post(
        "/login", data={"username": "olduser", "password": password}
    )
    return response.status_code


async def test_a_sign_in_replaces_a_hash_made_at_an_older_cost(
    client: AsyncClient, db: AsyncSession
) -> None:
    older = OLDER.hash(PASSWORD)
    user = await _add_user(db, older)
    assert needs_rehash(older)

    assert await _sign_in(client, PASSWORD) == 302

    await db.refresh(user)
    assert user.password_hash != older
    assert not needs_rehash(user.password_hash)
    assert verify_password(PASSWORD, user.password_hash)
    assert await _sign_in(client, PASSWORD) == 302


async def test_the_sessions_already_open_stay_open(
    client: AsyncClient, db: AsyncSession
) -> None:
    user = await _add_user(db, hash_password(PASSWORD))
    assert await _sign_in(client, PASSWORD) == 302
    user.password_hash = OLDER.hash(PASSWORD)
    await db.flush()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=str(client.base_url)
    ) as other:
        assert await _sign_in(other, PASSWORD) == 302
        assert (await other.get("/cameras")).status_code == 200
    await db.refresh(user)
    assert not needs_rehash(user.password_hash)
    assert (await client.get("/cameras")).status_code == 200


@pytest.mark.parametrize("must_change_password", [True, False])
async def test_a_password_that_must_be_changed_still_must(
    client: AsyncClient, db: AsyncSession, must_change_password: bool
) -> None:
    user = await _add_user(
        db, OLDER.hash(PASSWORD), must_change_password=must_change_password
    )

    assert await _sign_in(client, PASSWORD) == 302

    await db.refresh(user)
    assert not needs_rehash(user.password_hash)
    assert user.must_change_password is must_change_password


async def test_a_wrong_password_replaces_nothing(
    client: AsyncClient, db: AsyncSession
) -> None:
    older = OLDER.hash(PASSWORD)
    user = await _add_user(db, older)

    assert await _sign_in(client, "not-the-password") == 400

    await db.refresh(user)
    assert user.password_hash == older


async def test_a_hash_at_todays_cost_is_left_as_it_is(
    client: AsyncClient, db: AsyncSession
) -> None:
    current = hash_password(PASSWORD)
    user = await _add_user(db, current)

    assert await _sign_in(client, PASSWORD) == 302

    await db.refresh(user)
    assert user.password_hash == current
