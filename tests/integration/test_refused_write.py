"""A worker that summarises, on a database below migration 0012.

Real Postgres and the stack's fake provider. The check on a step's kind is
put back as 0011 left it, so it refuses a `summary` step. The rest of the
schema stays at head, where the store's statements fit. The start check
refuses such a worker. A worker that runs all the same is refused the
step once and fails the job: it does not drop it for the next worker to pay
for the same summary again.
"""

import asyncio

import asyncpg
import httpx2
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.provider.messages import AnthropicProvider
from runtime.store.engine import create_engine
from runtime.store.jobs import Job, claim_job, get_job
from runtime.store.roles import SchemaError, wait_for_app_role
from runtime.store.status import JobStatus
from runtime.store.steps import StepKind
from runtime.worker.agent import run_job

from .conftest import FIXED, HELLO, Stack, as_owner, on
from .test_refusal import log_records, logged
from .test_summary import TRIGGER, of_kind, run_whole, summary_requests

# Postgres's text for a refused row, which holds the start of its values.
SERVER_TEXT = ["Failing row", "DETAIL", "violates check constraint", "steps_kind_valid"]
REFUSED = "the database refused a write: IntegrityError (CheckViolationError), SQLSTATE 23514"


# The check on a step's kind as migration 0011 left it: no `summary`.
KINDS_AT_0011 = (
    "kind IN ('model_request', 'model_response', 'tool_intent', 'tool_result',"
    " 'error', 'approval_requested', 'approval_given', 'approval_denied', 'status_changed',"
    " 'notification_sent')"
)


def check_kinds_as_at_0011(database_url: str) -> None:
    """Put back 0011's check on a step's kind, as the owner, as 0012's downgrade does.

    Not the downgrade itself: it would also drop the columns of later
    migrations, which the store's statements name.
    """

    async def swap(conn: asyncpg.Connection[asyncpg.Record]) -> None:
        async with conn.transaction():
            await conn.execute("ALTER TABLE steps DROP CONSTRAINT steps_kind_valid")
            await conn.execute(
                f"ALTER TABLE steps ADD CONSTRAINT steps_kind_valid CHECK ({KINDS_AT_0011})"
            )

    on(as_owner(database_url), swap)


def start_check(database_url: str, *, summaries: bool) -> bool:
    async def run() -> bool:
        engine = create_engine(database_url)
        try:
            # Bounded: a check that tries again instead of refusing fails the test.
            return await asyncio.wait_for(
                wait_for_app_role(engine, asyncio.Event(), retry_seconds=0.1, summaries=summaries),
                10,
            )
        finally:
            await engine.dispose()

    return asyncio.run(run())


def test_the_start_check_passes_on_the_current_schema(database_url: str) -> None:
    assert start_check(database_url, summaries=True) is True


def test_a_worker_that_summarises_does_not_start_below_0012(database_url: str) -> None:
    check_kinds_as_at_0011(database_url)

    with pytest.raises(SchemaError) as refusal:
        start_check(database_url, summaries=True)

    assert "0012" in str(refusal.value)
    # The same database serves a worker that never summarises.
    assert start_check(database_url, summaries=False) is True


def test_a_refused_summary_step_fails_the_job_once(stack: Stack) -> None:
    check_kinds_as_at_0011(stack.database_url)

    with log_records() as records:
        job, steps = run_whole(stack, TRIGGER)
    entries = stack.requests_for(job)

    assert job.status == "failed"
    error = job.error
    assert error == REFUSED
    # One summary was paid for and none stored. The job is not handed on.
    assert len(summary_requests(entries)) == 1
    assert of_kind(steps, StepKind.SUMMARY) == []
    assert job.takeovers == 0
    # Its tokens are counted with the failure: the job's count is the provider's.
    billed = [entry["usage"] for entry in entries]
    assert job.tokens_used == sum(each["input_tokens"] + each["output_tokens"] for each in billed)
    assert steps[-1].kind is StepKind.ERROR
    assert steps[-1].payload == {"message": error}
    text = logged(records)
    assert "job finished" in text
    assert REFUSED in text
    for part in SERVER_TEXT:
        assert part not in text


async def _refuse_status_steps(conn: asyncpg.Connection[asyncpg.Record]) -> None:
    """A database whose check turns down the step a waiting job is left with."""
    await conn.execute(
        "CREATE FUNCTION refuse_status() RETURNS trigger LANGUAGE plpgsql AS"
        " $$ BEGIN RAISE EXCEPTION 'Failing row in this test'"
        " USING ERRCODE = 'check_violation'; END $$"
    )
    await conn.execute(
        "CREATE TRIGGER refuse_status BEFORE INSERT ON steps FOR EACH ROW"
        " WHEN (NEW.kind = 'status_changed') EXECUTE FUNCTION refuse_status()"
    )


def test_a_refused_wait_fails_the_job_once(stack: Stack, fake_provider_url: str) -> None:
    on(as_owner(stack.database_url), _refuse_status_steps)
    busy = f"{fake_provider_url}/_fake/busy"
    window = {"model": "hello", "seconds": 300, "status": 429, "retry_after": 5}
    assert httpx2.put(busy, json=window, timeout=10).status_code == 204

    async def body(engine: AsyncEngine, provider: AnthropicProvider) -> Job:
        async with engine.begin() as conn:
            created = await stack.create(conn, HELLO)
            claimed = await claim_job(conn, worker_id="only-worker")
        assert claimed is not None
        left = await run_job(engine, provider, FIXED, claimed, stack.settings())
        assert left is JobStatus.FAILED
        async with engine.begin() as conn:
            job = await get_job(conn, created.id)
        assert job is not None
        return job

    try:
        with log_records() as records:
            job = stack.run(body)
    finally:
        httpx2.delete(busy, timeout=10)

    assert job.status == "failed"
    assert job.error == REFUSED
    assert job.takeovers == 0
    assert "Failing row" not in logged(records)
