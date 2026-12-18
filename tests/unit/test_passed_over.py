"""The jobs a worker passes over: one array parameter, a cap, and a claim that walks past
them, at most MAX_WALK a claim, with the lease counted from its last statement (ADR 0055)."""

import asyncio
import builtins
import contextlib
import logging
import re
from collections.abc import AsyncIterator, Sequence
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
    MAX_WALK,
    OVERDUE_BATCH,
    PassedOver,
    claim_job,
    claim_statement,
    overdue_statement,
)
from runtime.store.status import JobStatus
from runtime.worker.lease import Lease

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

    # Below the 64 subtransactions Postgres keeps per transaction.
    assert OVERDUE_BATCH == 50
    assert " LIMIT 50 FOR UPDATE SKIP LOCKED" in " ".join(str(compiled).split())


# A claim that walks past refused jobs


class Refused(Exception):
    def __init__(self) -> None:
        super().__init__(MARKER)
        self.sqlstate = "23514"


class Walk:
    """A database of `refused` jobs, oldest first, each ended by the claim with a step the
    database refuses (or, with `refuses` False, stores), and one newer job the claim hands
    out. Each statement takes a second."""

    def __init__(self, refused: int, clock: list[float], *, refuses: bool = True) -> None:
        self.refused = [UUID(int=n) for n in range(1, refused + 1)]
        self.newer = UUID(int=refused + 1)
        self.clock = clock
        self.refuses = refuses
        self.ended: set[UUID] = set()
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
            if job_id not in statement.excluded and job_id not in self.ended:
                status = JobStatus.RUNNING if job_id == self.newer else JobStatus.FAILED
                row = SimpleNamespace(id=job_id, status=status, previous_status="running")
                break
        return SimpleNamespace(one_or_none=lambda: row)


def walked(
    monkeypatch: pytest.MonkeyPatch,
    walk: Walk,
    passed: PassedOver,
    sent_at: list[float] | None = None,
    failed: list[Any] | None = None,
) -> SimpleNamespace | None:
    built = jobs_module.claim_statement

    def statement(worker_id: str, lease: timedelta, kinds: Any, passed_over: Sequence[UUID]) -> Any:
        # The statement is built as the claim builds it; the walk reads what it leaves out.
        built(worker_id, lease, kinds, passed_over)
        return SimpleNamespace(excluded=set(passed_over))

    async def record_end(conn: Any, job: Any, previous: str) -> None:
        if walk.refuses:
            raise IntegrityError("INSERT INTO steps", None, Refused())
        walk.ended.add(job.id)

    monkeypatch.setattr(jobs_module, "claim_statement", statement)
    monkeypatch.setattr(jobs_module, "job_from_row", lambda row: row)
    monkeypatch.setattr(jobs_module, "_record_end", record_end)
    claimed: Any = asyncio.run(
        claim_job(
            walk,  # type: ignore[arg-type]
            worker_id="w",
            lease=LEASE,
            passed_over=passed,
            failed=failed,
            clock=lambda: walk.clock[0],
            sent_at=sent_at,
        )
    )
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


def test_a_job_claimed_after_a_walk_longer_than_the_lease_has_a_live_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lease counts from the statement that claimed the job, not from the walk's start."""
    clock = [0.0]
    walk = Walk(40, clock)
    passed = PassedOver(LEASE, clock=lambda: clock[0])
    sent_at: list[float] = []

    claimed = walked(monkeypatch, walk, passed, sent_at=sent_at)

    assert claimed is not None
    assert claimed.id == walk.newer
    # One reading before each statement is sent: the walk took 40 s of a 30 s lease.
    assert sent_at == [float(n) for n in range(41)]
    lease = Lease(claimed.id, 1, LEASE, claimed_at=sent_at[-1], clock=lambda: clock[0])
    lease.check()
    assert lease.remaining() == 29.0


@pytest.mark.parametrize("refuses", [True, False], ids=["passed-over", "ended"])
def test_a_claim_walks_past_at_most_max_walk_jobs_and_the_next_claim_goes_on(
    monkeypatch: pytest.MonkeyPatch, refuses: bool
) -> None:
    """Each job a claim passes over or ends is a savepoint of its transaction."""
    clock = [0.0]
    walk = Walk(MAX_WALK + 10, clock, refuses=refuses)
    passed = PassedOver(timedelta(seconds=300), clock=lambda: clock[0])
    failed: list[Any] = []

    first = walked(monkeypatch, walk, passed, failed=failed)

    assert first is None
    assert walk.statements == MAX_WALK
    assert len(passed.ids()) + len(failed) == MAX_WALK

    second = walked(monkeypatch, walk, passed, failed=failed)

    assert second is not None
    assert second.id == walk.newer
    assert walk.statements == MAX_WALK + 11


def test_a_claim_sorts_the_passed_over_jobs_once_however_far_it_walks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The set is read once a claim: the work for each job passed over does not grow by a
    sort of the whole set."""
    clock = [0.0]
    walk = Walk(40, clock)
    passed = PassedOver(LEASE, clock=lambda: clock[0])
    sorts: list[int] = []

    def counted(items: Any, **named: Any) -> list[Any]:
        listed = builtins.sorted(items, **named)
        sorts.append(len(listed))
        return listed

    monkeypatch.setattr(jobs_module, "sorted", counted, raising=False)

    claimed = walked(monkeypatch, walk, passed)

    assert claimed is not None
    assert walk.statements == 41
    assert sorts == [0]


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


def test_a_job_passed_over_again_ends_at_its_new_time_and_the_others_at_theirs() -> None:
    clock = [0.0]
    passed = PassedOver(timedelta(seconds=30), clock=lambda: clock[0])
    passed.add(UUID(int=1), IntegrityError("x", None, Refused()))
    clock[0] = 10.0
    passed.add(UUID(int=2), IntegrityError("x", None, Refused()))
    clock[0] = 20.0
    passed.add(UUID(int=1), IntegrityError("x", None, Refused()))
    clock[0] = 45.0

    assert passed.ids() == [UUID(int=1)]


def test_the_set_holds_ten_thousand_jobs() -> None:
    assert MAX_PASSED_OVER == 10_000


def test_a_claim_takes_at_most_fifty_savepoints() -> None:
    # Below the 64 subtransactions Postgres keeps per transaction.
    assert MAX_WALK == 50
