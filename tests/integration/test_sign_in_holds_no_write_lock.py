"""Nobody else's write waits while a sign-in's password is checked."""

from collections.abc import Callable

import pytest
from httpx import AsyncClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.crud.user_crud import user_crud
from app.db.database import engine
from app.services.core import admin_bootstrap_core_service as bootstrap

PASSWORD = "a-long-enough-password"


def _write_lock_free_now() -> bool:
    """`write_lock_free` for the worker thread the password is checked in."""
    probe = create_engine(
        engine.url.set(drivername="sqlite"), connect_args={"timeout": 0.3}
    )
    try:
        with probe.connect() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            conn.exec_driver_sql("COMMIT")
        return True
    except OperationalError:
        return False
    finally:
        probe.dispose()


@pytest.mark.parametrize(
    ("username", "password", "status"),
    [
        ("erin", PASSWORD, 302),
        ("erin", "the-wrong-password", 400),
        ("nobody", PASSWORD, 400),
    ],
)
async def test_a_sign_in_holds_no_write_lock_while_it_checks_the_password(
    client: AsyncClient,
    durable_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    username: str,
    password: str,
    status: int,
) -> None:
    async with durable_db() as session:
        await user_crud.create_user(session, username="erin", password=PASSWORD)
        assert not _write_lock_free_now()  # the control: the probe sees a held lock
        await session.commit()
    free: list[bool] = []
    real: Callable[[str, str], bool] = bootstrap.verify_password

    def probing(typed: str, stored: str) -> bool:
        free.append(_write_lock_free_now())
        return real(typed, stored)

    monkeypatch.setattr(bootstrap, "verify_password", probing)

    answer = await client.post(
        "/login", data={"username": username, "password": password}
    )

    assert answer.status_code == status
    assert free == [True]
