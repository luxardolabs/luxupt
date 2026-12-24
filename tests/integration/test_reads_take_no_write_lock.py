"""A page that only reads neither waits for a writer nor makes one wait.

Every writing transaction begins IMMEDIATE and holds the database's one write lock. A read-only
session begins DEFERRED, so in WAL mode it reads beside the writer however long it takes.
"""

import asyncio
import os
import sqlite3
from collections.abc import Awaitable, Callable, Iterator
from contextlib import closing

import pytest
from httpx import AsyncClient
from sqlalchemy import Delete, Insert, delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.crud.user_crud import user_crud
from app.db.database import (
    READ_ONLY,
    ReadOnlySessionError,
    async_session,
    get_db_context,
)
from app.models import Activity, Camera
from app.models.enum_model import ActivityType
from app.web.main import app

LockProbe = Callable[[], Awaitable[bool]]
Maker = async_sessionmaker[AsyncSession]


@pytest.fixture
def writer_holds_the_lock(durable_db: Maker) -> Iterator[Callable[[], None]]:
    """Take the write lock on another connection, and keep it until the test ends."""
    path = os.environ["TEST_DATABASE_URL"].split("///", 1)[1]
    with closing(
        sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    ) as conn:
        yield lambda: conn.execute("BEGIN IMMEDIATE") and None
        if conn.in_transaction:
            conn.execute("ROLLBACK")


async def test_a_read_only_session_leaves_the_write_lock_free(
    write_lock_free: LockProbe,
) -> None:
    async with get_db_context(read_only=True) as db:
        await db.execute(select(Camera))
        assert await write_lock_free()
    # The control: the same read in a session that may write holds it.
    async with get_db_context() as db:
        await db.execute(select(Camera))
        assert not await write_lock_free()


@pytest.mark.parametrize(
    "route",
    [
        "cameras.cameras_page",
        "cameras.fetch_settings_panel",
        "images.images_page",
        "system.system_page",
        "system.about_page",
        "system.activity_log_page",
        "timelapses.timelapses_page",
    ],
)
async def test_a_page_opens_while_a_writer_holds_the_lock(
    client: AsyncClient,
    durable_db: Maker,
    writer_holds_the_lock: Callable[[], None],
    route: str,
) -> None:
    async with durable_db() as db:
        await user_crud.create_user(db, username="reader", password="reader-pass-123")
        await db.commit()
    signed_in = await client.post(
        "/login", data={"username": "reader", "password": "reader-pass-123"}
    )
    assert signed_in.status_code == 302
    await asyncio.to_thread(writer_holds_the_lock)

    # Far under the 30 seconds a transaction that wanted the lock would wait.
    async with asyncio.timeout(10):
        page = await client.get(app.url_path_for(route))

    assert page.status_code == 200


async def test_a_read_only_session_refuses_a_flush() -> None:
    async with async_session(info={READ_ONLY: True}) as db:
        db.add(
            Activity(activity_type=ActivityType.SERVICE_STARTED, message="never stored")
        )
        with pytest.raises(ReadOnlySessionError):
            await db.flush()


@pytest.mark.parametrize(
    "statement",
    [
        delete(Activity),
        insert(Activity).values(
            activity_type=ActivityType.SERVICE_STARTED, message="x"
        ),
    ],
    ids=["delete", "insert"],
)
async def test_a_read_only_session_refuses_a_statement_that_writes(
    statement: Delete | Insert,
) -> None:
    async with async_session(info={READ_ONLY: True}) as db:
        with pytest.raises(ReadOnlySessionError):
            await db.execute(statement)
