"""Connection-level database maintenance helpers.

Raw SQL lives here by design: these are infrastructure statements (connectivity
ping, SQLite page reclamation), not business queries — those belong in crud/.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def ping(db: AsyncSession) -> None:
    """Cheap connectivity check (SELECT 1). Raises on failure."""
    result = await db.execute(text("SELECT 1"))
    result.fetchone()


async def incremental_vacuum(db: AsyncSession, pages: int = 1000) -> None:
    """Reclaim up to `pages` freed SQLite pages (requires auto_vacuum=INCREMENTAL).

    SQLite frees one page each time the statement is stepped, and the statement has no columns, so
    SQLAlchemy takes it for one without rows and stops after the first step. The driver's own fetch
    steps it to the end.
    """
    connection = await (await db.connection()).get_raw_connection()
    driver = connection.driver_connection
    if driver is not None:
        await driver.execute_fetchall(f"PRAGMA incremental_vacuum({int(pages)})")
