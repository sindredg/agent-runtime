"""`database_now` reads the database's clock, on the stack's Postgres.

A check compares Gitea's clock with it (ADR 0054). The time it gives lies
between two readings of the database's own `clock_timestamp()`, taken just
before and just after it, and carries its time zone.
"""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.store.clock import database_now

from .conftest import database_now as read_directly
from .conftest import with_engine


def test_database_now_is_the_database_s_clock_with_its_zone(app_database_url: str) -> None:
    async def read(engine: AsyncEngine) -> tuple[datetime, datetime, datetime]:
        async with engine.connect() as conn:
            before = await read_directly(conn)
        found = await database_now(engine)
        async with engine.connect() as conn:
            after = await read_directly(conn)
        return before, found, after

    before, found, after = with_engine(app_database_url, read)
    assert found.tzinfo is not None
    assert before <= found <= after
