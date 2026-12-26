"""A user form that says it failed has stored nothing, and says why in plain words.

The view service answers in place of the exception, so the request's transaction commits. Each test
runs it inside a transaction that really commits, as the request's does.
"""

from collections.abc import Callable
from typing import Any

import pytest
from fastapi import Request
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.crud.user_crud import user_crud
from app.db.database import get_db_context
from app.services.core.admin_bootstrap_core_service import (
    SIGN_IN_ACCOUNT_MAX_FAILURES,
    sign_in_count_failed,
    sign_in_count_reserve,
)
from app.services.core.user_core_service import UserCoreService
from app.services.views.users_view_service import UsersViewService
from app.utils.password_hash import verify_password
from app.web.main import app

PASSWORD = "a-long-enough-password"
NEW_PASSWORD = "another-long-password-2"
STATEMENT = "UPDATE users SET secret_column=?"
REFUSED = "The database refused it. The details are in the log."
Maker = async_sessionmaker[AsyncSession]


@pytest.fixture
async def target_id(durable_db: Maker) -> int:
    async with durable_db() as session:
        await user_crud.create_user(session, username="owner", password=PASSWORD)
        user = await user_crud.create_user(
            session, username="target", password=PASSWORD, is_admin=False
        )
        await session.commit()
        return user.id


def _view(db: AsyncSession) -> UsersViewService:
    return UsersViewService(UserCoreService(db), Request({"type": "http", "app": app}))


def _fail_after_the_write(monkeypatch: pytest.MonkeyPatch, method: str) -> None:
    """The write reaches the database, then something after it fails."""
    real: Callable[..., Any] = getattr(user_crud, method)

    async def write_then_fail(*args: Any, **kwargs: Any) -> None:
        await real(*args, **kwargs)
        raise OperationalError(STATEMENT, (NEW_PASSWORD,), Exception("disk I/O error"))

    monkeypatch.setattr(user_crud, method, write_then_fail)


async def _stored(durable_db: Maker) -> list[tuple[str, bool, int, bool]]:
    async with durable_db() as session:
        return [
            (
                u.username,
                u.is_admin,
                u.session_version,
                verify_password(PASSWORD, u.password_hash),
            )
            for u in await user_crud.get_all(session)
        ]


async def test_an_edit_that_fails_changes_nothing(
    durable_db: Maker, target_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await _stored(durable_db)
    lockout = f"account:{target_id}"
    for guess in range(SIGN_IN_ACCOUNT_MAX_FAILURES):
        await sign_in_count_failed(lockout, str(guess))
    _fail_after_the_write(monkeypatch, "update_user")

    async with get_db_context() as db:
        answer = await _view(db).update_user(target_id, "renamed", NEW_PASSWORD, True)

    assert await _stored(durable_db) == before
    assert answer == (500, f"User not saved. {REFUSED}")
    assert not await sign_in_count_reserve(lockout, "next"), "the lockout was cleared"


async def test_a_new_user_that_fails_is_not_stored(
    durable_db: Maker, target_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await _stored(durable_db)
    _fail_after_the_write(monkeypatch, "create_user")

    async with get_db_context() as db:
        answer = await _view(db).create_user("extra", NEW_PASSWORD, False)

    assert await _stored(durable_db) == before
    assert answer == (False, f"User not created. {REFUSED}", None)


async def test_a_delete_that_fails_keeps_the_user(
    durable_db: Maker, target_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await _stored(durable_db)
    _fail_after_the_write(monkeypatch, "delete")

    async with get_db_context() as db:
        answer = await _view(db).delete_user(target_id)

    assert await _stored(durable_db) == before
    assert answer == (500, f"User not deleted. {REFUSED}")


async def test_the_page_shows_a_failure_the_server_caused(db: AsyncSession) -> None:
    """The page swaps in a 5xx only when it carries this header."""
    view = _view(db)

    assert view.form_result_headers(500) == {"HX-Error-Swap": "true"}
    assert view.form_result_headers(400) is None
