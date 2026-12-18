"""The jobs a worker passes over: one array parameter, a cap, and a claim that walks past
them however long the walk takes (ADR 0055)."""

import asyncio
import contextlib
import logging
import re
from collections.abc import AsyncIterator, Collection
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from runtime.logs import JsonFormatter
from runtime.store import jobs as jobs_module
from runtime.store.jobs import (
    MAX_PASSED_OVER,
    OVERDUE_BATCH,
    PassedOver,
    claim_job,
    claim_statement,
    overdue_statement,
)
from runtime.store.status import JobStatus

LEASE = timedelta(seconds=30)
MARKER = "server-text-marker"
# asyncpg sends at most this many parameters with one statement.
ASYNCPG_ARGUMENTS = 32_767
PASSED_OVER = "job passed over: the database refused the step that ends it"
FULL = "job not passed over: the set of passed-over jobs is full"


def sql(statement: Any) -> str:
    compiled = statement.compile(
        dialect=postgresql.asyncpg.dialect(),  # type: ignore[no-untyped-call]
        compile_kwargs={"render_postcompile": True},
    )
    return " ".join(str(compiled).split())


def parameters(statement: Any) -> int:
    """The parameters the statement is sent with, as asyncpg numbers them."""
    return len(set(re.findall(r"\$\d+", sql(statement))))


# The statements


def test_the_claim_sends_any_number_of_passed_over_jobs_as_one_parameter() -> None:
    ids = [UUID(int=n) for n in range(1, 40_001)]

    plain = claim_statement("w1", LEASE)
    listed = claim_statement("w1", LEASE, passed_over=ids)

    assert parameters(listed) == parameters(plain) + 1 < ASYNCPG_ARGUMENTS
    assert re.search(r"jobs\.id != ALL \(\$\d+::UUID\[\]\)", sql(listed))
    assert listed.compile().params["passed_over"] == ids


def test_fail_overdue_sends_any_number_of_passed_over_jobs_as_one_parameter() -> None:
    ids = [UUID(int=n) for n in range(1, 40_001)]

    assert parameters(overdue_statement(ids)) == parameters(overdue_statement()) + 1


def test_an_empty_set_leaves_the_statements_as_they_were() -> None:
    assert sql(claim_statement("w1", LEASE, passed_over=())) == sql(claim_statement("w1", LEASE))
    assert "ALL (" not in sql(claim_statement("w1", LEASE))
    assert sql(overdue_statement(())) == sql(overdue_statement())
    assert "ALL (" not in sql(overdue_statement())


def test_one_fail_overdue_pass_takes_at_most_a_batch() -> None:
    compiled = overdue_statement().compile(
        dialect=postgresql.asyncpg.dialect(),  # type: ignore[no-untyped-call]
        compile_kwargs={"literal_binds": True},
    )

    assert OVERDUE_BATCH == 100
    assert " LIMIT 100 FOR UPDATE SKIP LOCKED" in " ".join(str(compiled).split())


# A claim that walks past refused jobs


class Refused(Exception):
    def __init__(self) -> None:
        super().__init__(MARKER)
        self.sqlstate = "23514"


class Walk:
    """A database of `refused` jobs, oldest first, each ended by the claim with a step the
    database refuses, and one newer job the claim hands out. Each statement takes a second."""

    def __init__(self, refused: int, clock: list[float]) -> None:
        self.refused = [UUID(int=n) for n in range(1, refused + 1)]
        self.newer = UUID(int=refused + 1)
        self.clock = clock
        self.statements = 0

    @contextlib.asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        yield

    async def execute(self, statement: Any) -> Any:
        self.statements += 1
        assert self.statements <= 1000, "the claim never reached the newer job"
        self.clock[0] += 1.0
        row = None
        for job_id in [*self.refused, self.newer]:
            if job_id not in statement.excluded:
                status = JobStatus.RUNNING if job_id == self.newer else JobStatus.FAILED
                row = SimpleNamespace(id=job_id, status=status, previous_status="running")
                break
        return SimpleNamespace(one_or_none=lambda: row)


def walked(
    monkeypatch: pytest.MonkeyPatch, walk: Walk, passed: PassedOver
) -> SimpleNamespace | None:
    def statement(
        worker_id: str, lease: timedelta, kinds: Any, passed_over: Collection[UUID]
    ) -> Any:
        return SimpleNamespace(excluded=set(passed_over))

    async def record_end(conn: Any, job: Any, previous: str) -> None:
        raise IntegrityError("INSERT INTO steps", None, Refused())

    monkeypatch.setattr(jobs_module, "claim_statement", statement)
    monkeypatch.setattr(jobs_module, "job_from_row", lambda row: row)
    monkeypatch.setattr(jobs_module, "_record_end", record_end)
    claimed: Any = asyncio.run(claim_job(walk, worker_id="w", passed_over=passed))  # type: ignore[arg-type]
    return claimed  # type: ignore[no-any-return]


def messages(caplog: pytest.LogCaptureFixture, text: str) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.getMessage() == text]


def test_a_walk_longer_than_the_backoff_still_reaches_the_newer_job(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """40 refused jobs at a second each outlast a 30 s backoff: the first ones are not
    picked again within the same claim."""
    clock = [0.0]
    walk = Walk(40, clock)
    passed = PassedOver(timedelta(seconds=30), clock=lambda: clock[0])
    caplog.set_level(logging.WARNING, logger="runtime.store")

    claimed = walked(monkeypatch, walk, passed)

    assert claimed is not None
    assert claimed.id == walk.newer
    assert walk.statements == 41
    assert [record.__dict__["job_id"] for record in messages(caplog, PASSED_OVER)] == walk.refused


def test_a_full_set_keeps_no_more_jobs_and_says_so_and_the_claim_still_walks_past_them(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = [0.0]
    walk = Walk(10, clock)
    passed = PassedOver(timedelta(seconds=300), clock=lambda: clock[0], limit=5)
    caplog.set_level(logging.WARNING, logger="runtime.store")

    claimed = walked(monkeypatch, walk, passed)

    assert claimed is not None
    assert claimed.id == walk.newer
    assert passed.ids() == walk.refused[:5]
    full = messages(caplog, FULL)
    assert [record.__dict__["job_id"] for record in full] == walk.refused[5:]
    assert {record.__dict__["error"] for record in full} == {
        "IntegrityError (Refused), SQLSTATE 23514"
    }
    assert {record.__dict__["limit"] for record in full} == {5}
    assert all(MARKER not in JsonFormatter().format(record) for record in caplog.records)


def test_a_job_already_kept_is_kept_again_when_the_set_is_full(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = [0.0]
    passed = PassedOver(timedelta(seconds=30), clock=lambda: clock[0], limit=1)
    caplog.set_level(logging.WARNING, logger="runtime.store")
    passed.add(UUID(int=1), IntegrityError("x", None, Refused()))
    clock[0] = 20.0

    passed.add(UUID(int=1), IntegrityError("x", None, Refused()))
    clock[0] = 45.0

    assert passed.ids() == [UUID(int=1)]
    assert messages(caplog, FULL) == []


def test_a_full_set_takes_a_job_again_once_an_old_one_is_over() -> None:
    clock = [0.0]
    passed = PassedOver(timedelta(seconds=30), clock=lambda: clock[0], limit=1)
    passed.add(UUID(int=1), IntegrityError("x", None, Refused()))
    clock[0] = 30.0

    passed.add(UUID(int=2), IntegrityError("x", None, Refused()))

    assert passed.ids() == [UUID(int=2)]


def test_the_set_holds_ten_thousand_jobs() -> None:
    assert MAX_PASSED_OVER == 10_000
