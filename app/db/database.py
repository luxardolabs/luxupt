"""The engine, the two session owners (get_db / get_db_context) and schema bootstrap."""

import asyncio
import logging
import os
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from alembic.script import ScriptDirectory
from fastapi import Depends, Request
from sqlalchemy import Connection, Engine, event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import ORMExecuteState, Session, UOWTransaction
from sqlalchemy.pool import AsyncAdaptedQueuePool

from app.core import config
from app.crud.backup_settings_crud import backup_settings_crud
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.crud.scheduler_settings_crud import scheduler_settings_crud

logger = logging.getLogger(__name__)

# Database path - separate from output to allow local SSD for DB, NFS for images
OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", "output"))
DATABASE_DIR = Path(os.getenv("DATABASE_DIR", str(OUTPUT_DIR)))
DATABASE_PATH = DATABASE_DIR / "timelapse.db"
DATABASE_URL = f"sqlite+aiosqlite:///{DATABASE_PATH}"

# Create async engine with SQLite-specific settings
# QueuePool: keeps connections alive so SQLite page cache stays warm across requests.
# Combined with mmap, the entire DB lives in process memory — reads are memory reads, not syscalls.
# hide_parameters: a database error's message and traceback never carry the bound values, which
# include the Protect API key and password, so an error can be logged in full.
engine = create_async_engine(
    DATABASE_URL,
    echo=False,
    hide_parameters=True,
    poolclass=AsyncAdaptedQueuePool,
    pool_size=config.DATABASE_POOL_SIZE,
    max_overflow=config.DATABASE_POOL_MAX_OVERFLOW,
    connect_args={
        "check_same_thread": False,
        "timeout": config.DATABASE_TIMEOUT,
    },
)


@event.listens_for(engine.sync_engine, "connect")
def _set_sqlite_pragmas(dbapi_connection, connection_record):  # type: ignore[no-untyped-def]
    """Set SQLite PRAGMAs on every new connection.

    PRAGMAs like synchronous, busy_timeout, mmap_size, and cache_size are
    per-connection settings that reset to defaults on new connections. This
    listener ensures every pooled connection gets the right settings.
    """
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute(f"PRAGMA busy_timeout={config.DATABASE_BUSY_TIMEOUT}")
    cursor.execute(f"PRAGMA mmap_size={config.DATABASE_MMAP_SIZE}")
    cursor.execute(f"PRAGMA cache_size=-{config.DATABASE_CACHE_SIZE_KB}")
    cursor.close()
    # SQLAlchemy's pysqlite/aiosqlite transaction recipe, part 1: the driver stops managing
    # transactions itself. Left to it, the driver emits BEGIN only before the first INSERT/UPDATE/
    # DELETE, so a transaction's reads run outside it and a SAVEPOINT is not nested in anything.
    dbapi_connection.isolation_level = None


@event.listens_for(engine.sync_engine, "begin")
def _begin_transaction(conn: Connection) -> None:
    """Recipe part 2: SQLAlchemy's transaction begins the SQLite transaction, reads included.

    Each transaction is then one SQLite transaction from its first statement, and a nested
    `begin_nested()` is a real SAVEPOINT inside it (the test harness's per-test rollback relies on
    that). It begins IMMEDIATE, taking the write lock up front: a DEFERRED transaction that reads,
    then writes after another connection (the fetch worker) committed, fails at once with
    "database is locked", and busy_timeout cannot retry that. IMMEDIATE waits for the lock
    instead. An autocommit connection (init_db's VACUUM) gets no BEGIN at all.

    A session opened read-only never writes, so it begins DEFERRED: in WAL mode it reads its own
    snapshot beside the writer, and neither waits for the other however long the read takes.
    """
    options = conn.get_execution_options()
    if options.get("isolation_level") == "AUTOCOMMIT":
        return
    if options.get(READ_ONLY):
        conn.exec_driver_sql("BEGIN")
    else:
        conn.exec_driver_sql("BEGIN IMMEDIATE")


# The session.info key and the engine option that mark a session which only reads.
READ_ONLY = "sqlite_read_only"

# The same engine and pool; its transactions begin DEFERRED.
_reading_engine = engine.sync_engine.execution_options(**{READ_ONLY: True})


class ReadOnlySessionError(RuntimeError):
    """A session opened read-only was asked to write."""

    def __init__(self) -> None:
        super().__init__(
            "This session was opened read-only (a GET request, or get_db_context(read_only=True)) "
            "and cannot write: it does not hold the write lock."
        )


class RoutedSession(Session):
    """A session whose read-only transactions run on the engine that takes no write lock."""

    def get_bind(self, *args: Any, **kwargs: Any) -> Engine | Connection:
        """The session's own bind, or the reading engine when the session only reads."""
        bind = super().get_bind(*args, **kwargs)
        if bind is engine.sync_engine and self.info.get(READ_ONLY):
            return _reading_engine
        return bind


@event.listens_for(RoutedSession, "before_flush")
def _refuse_flush(session: Session, _flush: UOWTransaction, _instances: object) -> None:
    if session.info.get(READ_ONLY) and (
        session.new or session.deleted or any(map(session.is_modified, session.dirty))
    ):
        raise ReadOnlySessionError


@event.listens_for(RoutedSession, "do_orm_execute")
def _refuse_dml(state: ORMExecuteState) -> None:
    if state.session.info.get(READ_ONLY) and (
        state.is_insert or state.is_update or state.is_delete
    ):
        raise ReadOnlySessionError


# Session factory
async_session = async_sessionmaker(
    engine,
    class_=AsyncSession,
    sync_session_class=RoutedSession,
    expire_on_commit=False,
    autoflush=False,
)


async def request_only_reads(request: Request) -> bool:
    """Whether this request's session only reads: a page's GET does, so it takes no write lock.

    Every API request may write, whatever its method: checking a key records that it was used.
    """
    return request.method in {"GET", "HEAD"} and not request.url.path.startswith(
        "/api/"
    )


async def get_db(
    read_only: Annotated[bool, Depends(request_only_reads)] = False,
) -> AsyncGenerator[AsyncSession]:
    """Dependency that provides a database session with automatic commit/rollback."""
    async with async_session(info={READ_ONLY: read_only}) as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


@asynccontextmanager
async def get_db_context(*, read_only: bool = False) -> AsyncIterator[AsyncSession]:
    """The NON-request transaction owner: commits on clean exit, rolls back on exception.

    Pass `read_only=True` wherever the block only reads: it then takes no write lock, so it never
    waits for a writer and never makes one wait. A flush or an INSERT, UPDATE or DELETE in such a block raises.

    The twin of get_db for code that has no request to hang off -- background jobs, the
    scheduler, the CLI. These are the ONLY two session owners; everything else (crud,
    services, routers) is transaction-agnostic and is HANDED a session.

    Never open `async_session()` directly outside this module: a raw factory session in a
    background path never commits (the work silently rolls back at close) and takes a second
    pooled connection while the caller may already hold one -- a deadlock under load
    (fw.session_minted_in_owner).
    """
    async with async_session(info={READ_ONLY: read_only}) as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


MIGRATE_COMMAND = (
    "docker compose run --rm luxupt alembic -c app/alembic.ini upgrade head"
)


class DatabaseNotMigratedError(RuntimeError):
    """The database is behind this build. The deploy migrates it; the app never does."""

    def __init__(self, found: str | None) -> None:
        super().__init__(
            f"The database is {f'at revision {found}' if found else 'empty'}, and this version "
            f"needs a newer one. Run: {MIGRATE_COMMAND}, then start again. "
            "(luxupt is the service's name in the compose file: use yours if it differs.)"
        )


def is_a_known_revision(revision: str) -> bool:
    """Whether this build has the migration a database is at, and so can upgrade it."""
    script = ScriptDirectory(str(Path(__file__).parent / "migrations"))
    return revision in {r.revision for r in script.walk_revisions()}


def _check_revision(found: str | None) -> None:
    """Refuse a database this build's migrations have not reached.

    A revision this build does not know is a newer build's: a rollback, which starts.
    """
    migrations = Path(__file__).parent / "migrations"
    script = ScriptDirectory(str(migrations))
    if found == script.get_current_head():
        return
    if found is None or is_a_known_revision(found):
        raise DatabaseNotMigratedError(found)
    logger.warning(
        "The database was migrated by a newer version", extra={"revision": found}
    )


async def init_db() -> None:
    """Prepare the migrated database for this process: its file settings and the settings rows."""
    # Off the event loop: a blocking pathlib call in an async def stalls EVERY concurrent
    # request on this worker (ruff ASYNC240). asyncio.to_thread is the asyncio fix --
    # ruff's message suggests trio/anyio, which does not apply to this fleet.
    await asyncio.to_thread(DATABASE_DIR.mkdir, parents=True, exist_ok=True)

    # Autocommit: VACUUM cannot run inside a transaction (_begin_transaction emits none here).
    async with engine.connect() as raw:
        conn = await raw.execution_options(isolation_level="AUTOCOMMIT")
        # PRAGMAs (WAL, synchronous, busy_timeout, mmap, cache) are set automatically
        # by the _set_sqlite_pragmas event listener on every new connection.
        logger.info("SQLite WAL mode enabled for better concurrency")

        # Enable incremental auto-vacuum if not already set.
        # auto_vacuum mode can only change on an empty DB or via VACUUM after setting it.
        result = await conn.execute(text("PRAGMA auto_vacuum"))
        current = result.scalar()
        if current != 2:  # 2 = INCREMENTAL
            logger.info(
                "Enabling incremental auto-vacuum (requires VACUUM)",
                extra={"current_mode": current},
            )
            await conn.execute(text("PRAGMA auto_vacuum = INCREMENTAL"))
            await conn.execute(text("VACUUM"))
            logger.info("Incremental auto-vacuum enabled")

        tables = await conn.execute(
            text("SELECT 1 FROM sqlite_master WHERE name = 'alembic_version'")
        )
        found = None
        if tables.scalar():
            version = await conn.execute(
                text("SELECT version_num FROM alembic_version")
            )
            found = version.scalar()

    await asyncio.to_thread(_check_revision, found)
    await seed_singleton_settings()


async def seed_singleton_settings() -> None:
    """Create the singleton settings rows once, at startup, if they are absent.

    The settings tables each hold exactly one row (id=1). Creating it lazily on READ meant
    every page render reached a DB write, which under SameSite=Lax is CSRF-reachable
    (fw.state_changing_get): a link the victim clicks arrives with the session cookie
    attached. Seeding here keeps the read path genuinely read-only -- the writer owns the
    write. Idempotent: an existing row is left untouched.
    """
    async with get_db_context() as db:
        await fetch_settings_crud.seed_default(db)
        await scheduler_settings_crud.seed_default(db)
        await backup_settings_crud.seed_default(db)


async def close_db() -> None:
    """Close database connections."""
    await engine.dispose()
