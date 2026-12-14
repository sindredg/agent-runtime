"""`database_now` asks the database for its clock and returns that answer.

The stack's Postgres is in `tests/integration/test_database_clock.py`. Here a
stand-in engine answers with a time no worker's clock shows, so a function
that read the worker's own clock would fail.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, cast

from runtime.store.clock import database_now

# Far from any worker's clock.
ANSWER = datetime(2001, 2, 3, 4, 5, 6, 789000, tzinfo=UTC)


class Engine:
    """Answers every statement with ANSWER, and records the statements."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[Engine]:
        yield self

    async def execute(self, statement: Any, *args: Any) -> Engine:
        self.statements.append(str(statement))
        return self

    def scalar_one(self) -> datetime:
        return ANSWER


def test_database_now_returns_the_database_s_answer_to_clock_timestamp() -> None:
    engine = Engine()
    assert asyncio.run(database_now(cast(Any, engine))) == ANSWER
    assert engine.statements == ["SELECT clock_timestamp()"]
