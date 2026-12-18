"""A write the database refuses for good fails a job once. A step that ends a job and is
refused leaves the job as it was, passed over, and the other jobs go on (ADR 0055).

Real Postgres, each test on a database of its own, and the stack's fake provider.
Each refusal is a trigger the owner adds to that database, as an owner's own
check, limit or trigger would refuse a step. The trigger's text reaches
neither a job's error nor the log.
"""

import asyncio
import logging
from datetime import timedelta
from typing import Any
from uuid import UUID

import httpx2
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from fake_provider.messages import encode_sse, stream_events
from runtime.provider.messages import AnthropicProvider
from runtime.store import held
from runtime.store.engine import create_engine
from runtime.store.jobs import (
    TAKEOVER_LIMIT,
    Job,
    PassedOver,
    cancel_job,
    claim_job,
    create_job,
    fail_overdue,
    get_job,
)
from runtime.store.status import FINAL_STATUSES, JobStatus
from runtime.store.steps import Step, StepKind, read_steps
from runtime.worker.agent import run_job
from runtime.worker.held_job import HeldJob, Outcome, hold, run_held
from runtime.worker.loop import work

from .conftest import (
    FIXED,
    HELLO,
    Connection,
    Stack,
    as_owner,
    database_now,
    expire_lease,
    on,
    with_engine,
)
from .test_refusal import log_records, logged

K = StepKind
S = JobStatus
# The trigger's own text: it stands for the server's text of a refused row.
SERVER_TEXT = "server-text-of-this-refusal"
PASSED_OVER = "job passed over: the database refused the step that ends it"


def refuse_steps(database_url: str, kind: str, sqlstate: str, job_id: UUID | None = None) -> None:
    """Refuse every new step of `kind`, or only the job's, with `sqlstate`. As the owner."""
    only = f" AND NEW.job_id = '{job_id}'" if job_id is not None else ""

    async def add(conn: Connection) -> None:
        await conn.execute(
            "CREATE FUNCTION refuse_step() RETURNS trigger LANGUAGE plpgsql AS"
            f" $$ BEGIN RAISE EXCEPTION '{SERVER_TEXT}' USING ERRCODE = '{sqlstate}'; END $$"
        )
        await conn.execute(
            "CREATE TRIGGER refuse_step BEFORE INSERT ON steps FOR EACH ROW"
            f" WHEN (NEW.kind = '{kind}'{only}) EXECUTE FUNCTION refuse_step()"
        )

    on(as_owner(database_url), add)


def refuse_counts(database_url: str) -> None:
    """Refuse any change of a job's token count with 23514, as an owner's check on it would."""

    async def add(conn: Connection) -> None:
        await conn.execute(
            "CREATE FUNCTION refuse_count() RETURNS trigger LANGUAGE plpgsql AS"
            f" $$ BEGIN RAISE EXCEPTION '{SERVER_TEXT}' USING ERRCODE = '23514'; END $$"
        )
        await conn.execute(
            "CREATE TRIGGER refuse_count BEFORE UPDATE ON jobs FOR EACH ROW"
            " WHEN (NEW.tokens_used <> OLD.tokens_used) EXECUTE FUNCTION refuse_count()"
        )

    on(as_owner(database_url), add)


def records_of(records: list[logging.LogRecord], message: str) -> list[logging.LogRecord]:
    return [record for record in records if record.getMessage() == message]


def dropped(records: list[logging.LogRecord]) -> list[logging.LogRecord]:
    return [record for record in records if record.getMessage().startswith("job dropped")]


async def read(engine: AsyncEngine, job_id: UUID) -> tuple[Job, list[Step]]:
    async with engine.connect() as conn:
        job = await get_job(conn, job_id)
        assert job is not None
        return job, await read_steps(conn, job_id)


async def later(conn: AsyncConnection, seconds: float = 3600) -> Any:
    """A deadline `seconds` after the database clock now."""
    return await database_now(conn) + timedelta(seconds=seconds)


async def at_the_takeover_limit(conn: AsyncConnection, stack: Stack) -> Job:
    """A job whose worker went away after its last allowed takeover: the next claim fails it."""
    job = await stack.create(conn, HELLO)
    assert await claim_job(conn, worker_id="gone") is not None
    await conn.execute(
        text("UPDATE jobs SET takeovers = :limit WHERE id = :id"),
        {"limit": TAKEOVER_LIMIT, "id": job.id},
    )
    await expire_lease(conn, job.id)
    return job


# A refused write in a job: failed once


def test_a_response_refused_for_good_is_paid_for_once_and_counted(stack: Stack) -> None:
    refuse_steps(stack.database_url, "model_response", "54000")

    with log_records() as records:
        ran = stack.run_one(HELLO)

    error = "the database refused a write: DBAPIError (Error), SQLSTATE 54000"
    assert (ran.job.status, ran.job.error, ran.job.takeovers) == (S.FAILED, error, 0)
    assert ran.kinds == [K.MODEL_REQUEST, K.ERROR]
    # One call paid for, and its tokens counted with the failure.
    assert len(ran.requests) == 1
    billed = ran.requests[0]["usage"]
    assert billed["output_tokens"] > 0
    assert ran.job.tokens_used == billed["input_tokens"] + billed["output_tokens"]
    assert [record.__dict__["error"] for record in records_of(records, "job finished")] == [error]
    assert dropped(records) == []
    assert SERVER_TEXT not in logged(records)


def test_a_failure_refused_for_its_count_goes_in_without_it(stack: Stack) -> None:
    """The count is what the database refuses: the response's step, then the failure with
    its tokens. The failure goes in once more without them, and the job is paid for once."""
    refuse_counts(stack.database_url)

    with log_records() as records:
        ran = stack.run_one(HELLO)

    error = "the database refused a write: IntegrityError (CheckViolationError), SQLSTATE 23514"
    assert (ran.job.status, ran.job.error, ran.job.takeovers) == (S.FAILED, error, 0)
    assert ran.job.tokens_used == 0
    assert ran.kinds == [K.MODEL_REQUEST, K.ERROR]
    assert len(ran.requests) == 1
    billed = ran.requests[0]["usage"]
    (line,) = records_of(records, "failure refused with its tokens: sent again without them")
    assert line.__dict__["tokens"] == billed["input_tokens"] + billed["output_tokens"] > 0
    assert dropped(records) == []
    assert SERVER_TEXT not in logged(records)


# A message whose id is longer than the runtime stores, with valid counts.
LONG_ID = {
    "id": "msg_" + "i" * 300,
    "type": "message",
    "role": "assistant",
    "model": "m",
    "content": [{"type": "text", "text": "Done."}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 3, "output_tokens": 9},
}


def test_a_response_with_a_wrong_field_is_counted_with_the_failure(stack: Stack) -> None:
    sent: list[int] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(1)
        chunks = [encode_sse(event, data) for event, data in stream_events(LONG_ID)]
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=b"".join(chunks)
        )

    async def go() -> tuple[Job, list[Step]]:
        engine = create_engine(stack.database_url)
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
        provider = AnthropicProvider(api_key="test", base_url="http://provider", http_client=http)
        try:
            async with engine.begin() as conn:
                created = await stack.create(conn, {"prompt": "go", "model": "m"})
                claimed = await claim_job(conn, worker_id="test-worker")
            assert claimed is not None
            await run_job(engine, provider, FIXED, claimed, stack.settings())
            return await read(engine, created.id)
        finally:
            await provider.aclose()
            await engine.dispose()

    job, steps = asyncio.run(go())

    assert job.status is S.FAILED
    assert job.error == "model call failed: not what a message holds: the response's id (str)"
    assert [step.kind for step in steps] == [K.MODEL_REQUEST, K.ERROR]
    assert sent == [1]
    assert job.tokens_used == 3 + 9


def test_a_park_refused_for_its_question_fails_the_job_once_and_names_the_park(
    stack: Stack,
) -> None:
    """The park names a question that is not the job's last: the notification's reason is NULL."""

    def question(seq: int) -> dict[str, Any]:
        return {
            "tool_use_id": f"toolu_{seq}",
            "name": "run_shell",
            "input": {"command": "ls"},
            "operation_id": f"op_{seq}",
            "reason": "the job's spec asks for a person's approval before this tool runs",
        }

    async def body(running: HeldJob) -> Outcome:
        first = await running.writer.append(K.APPROVAL_REQUESTED, question(1))
        await running.writer.append(K.APPROVAL_REQUESTED, question(2))
        asked = held.Question(first.seq, held.QuestionReason.BEFORE_RUN)
        return Outcome(S.NEEDS_APPROVAL, question=asked)

    async def go(engine: AsyncEngine) -> tuple[JobStatus | None, Job]:
        async with engine.begin() as conn:
            created = await stack.create(conn, HELLO)
            claimed = await claim_job(conn, worker_id="test-worker")
        assert claimed is not None

        async def run(lease: Any, halt: Any) -> JobStatus:
            return await run_held(engine, claimed, lease, asyncio.Event(), halt, body)

        left = await hold(engine, claimed, run, lease=timedelta(seconds=30), heartbeat=10)
        job, _ = await read(engine, created.id)
        return left, job

    with log_records() as records:
        left, job = with_engine(stack.database_url, go)

    error = "the database refused a write: IntegrityError (NotNullViolationError), SQLSTATE 23502"
    assert (left, job.status, job.error, job.takeovers) == (S.FAILED, S.FAILED, error, 0)
    (move,) = records_of(records, "move refused by the database")
    assert (move.__dict__["move"], move.__dict__["question"]) == ("park", 1)
    assert move.__dict__["error"] == error
    assert [record.__dict__["error"] for record in records_of(records, "job finished")] == [error]
    assert dropped(records) == []
    assert "Failing row" not in logged(records)


# A refused step that ends a job: the job is passed over, the others go on


def test_a_job_whose_error_step_is_refused_is_passed_over_and_a_newer_job_runs(
    stack: Stack,
) -> None:
    refuse_steps(stack.database_url, "error", "23514")
    passed_over = PassedOver(timedelta(seconds=60))

    async def go(engine: AsyncEngine, provider: AnthropicProvider) -> tuple[Job, list[Step], Job]:
        async with engine.begin() as conn:
            stuck = await at_the_takeover_limit(conn, stack)
            newer = await stack.create(conn, HELLO)
        stop = asyncio.Event()

        async def until_the_newer_job_ends() -> None:
            # The job ends in the database: no event to wait on.
            while (await read(engine, newer.id))[0].status not in FINAL_STATUSES:  # noqa: ASYNC110
                await asyncio.sleep(0.05)
            stop.set()

        async with asyncio.timeout(60):
            await asyncio.gather(
                work(
                    engine,
                    provider,
                    FIXED,
                    stack.settings(),
                    worker_id="w",
                    poll_interval=0.05,
                    stop=stop,
                    passed_over=passed_over,
                ),
                until_the_newer_job_ends(),
            )
        stuck_now, stuck_steps = await read(engine, stuck.id)
        return stuck_now, stuck_steps, (await read(engine, newer.id))[0]

    with log_records() as records:
        stuck, stuck_steps, newer = stack.run(go)

    assert newer.status is S.SUCCEEDED
    # Left as it was: not failed without its `error` step.
    assert (stuck.status, stuck.error, stuck.takeovers) == (S.RUNNING, None, TAKEOVER_LIMIT)
    assert stuck_steps == []
    assert passed_over.ids() == [stuck.id]
    (line,) = records_of(records, PASSED_OVER)
    assert line.__dict__["job_id"] == stuck.id
    assert line.__dict__["error"] == "IntegrityError (CheckViolationError), SQLSTATE 23514"
    assert records_of(records, "claim failed") == []
    assert SERVER_TEXT not in logged(records)


def test_a_cancel_whose_step_is_refused_is_passed_over_by_the_claim(database_url: str) -> None:
    refuse_steps(database_url, "status_changed", "P0001")
    passed_over = PassedOver(timedelta(seconds=60))

    async def go(engine: AsyncEngine) -> tuple[Job, Job | None, list[Job], Job, list[Step]]:
        async with engine.begin() as conn:
            asked = await create_job(
                conn, spec=HELLO, token_budget=1000, deadline=await later(conn)
            )
            assert await claim_job(conn, worker_id="gone") is not None
            # Under a live lease the cancel is only requested; the claim makes it.
            assert (await cancel_job(conn, asked.id))[1] is False
            await expire_lease(conn, asked.id)
            newer = await create_job(
                conn, spec=HELLO, token_budget=1000, deadline=await later(conn)
            )
        failed: list[Job] = []
        async with engine.begin() as conn:
            claimed = await claim_job(conn, worker_id="w", failed=failed, passed_over=passed_over)
        job, steps = await read(engine, asked.id)
        return newer, claimed, failed, job, steps

    with log_records() as records:
        newer, claimed, failed, job, steps = with_engine(database_url, go)

    assert claimed is not None
    assert claimed.id == newer.id
    assert failed == []
    assert (job.status, job.cancel_requested) == (S.RUNNING, True)
    assert steps == []
    assert passed_over.ids() == [job.id]
    (line,) = records_of(records, PASSED_OVER)
    assert line.__dict__["error"] == "DBAPIError (Error), SQLSTATE P0001"
    assert SERVER_TEXT not in logged(records)


def test_fail_overdue_passes_over_a_refused_job_and_fails_the_others(database_url: str) -> None:
    passed_over = PassedOver(timedelta(seconds=60))

    async def make(engine: AsyncEngine) -> tuple[UUID, UUID]:
        async with engine.begin() as conn:
            jobs = [
                await create_job(
                    conn, spec=HELLO, token_budget=1000, deadline=await later(conn, -1)
                )
                for _ in range(2)
            ]
        return jobs[0].id, jobs[1].id

    refused, other = with_engine(database_url, make)
    refuse_steps(database_url, "error", "23514", job_id=refused)

    async def go(
        engine: AsyncEngine,
    ) -> tuple[list[Job], list[Job], tuple[Job, list[Step]], Job]:
        async with engine.begin() as conn:
            ended = await fail_overdue(conn, passed_over)
        # The next pass, a second later: the refused job is not tried again.
        async with engine.begin() as conn:
            again = await fail_overdue(conn, passed_over)
        return ended, again, await read(engine, refused), (await read(engine, other))[0]

    with log_records() as records:
        ended, again, (job, steps), failed = with_engine(database_url, go)

    assert [found.id for found in ended] == [other]
    assert again == []
    assert failed.status is S.FAILED
    assert (job.status, job.error, steps) == (S.QUEUED, None, [])
    assert passed_over.ids() == [refused]
    (line,) = records_of(records, PASSED_OVER)
    assert line.__dict__["job_id"] == refused
    assert SERVER_TEXT not in logged(records)


def test_a_lost_connection_on_the_claims_step_still_fails_the_whole_claim(stack: Stack) -> None:
    """A backend ended while it writes the step: that may pass, so nothing is passed over."""

    async def make(engine: AsyncEngine) -> Job:
        async with engine.begin() as conn:
            return await at_the_takeover_limit(conn, stack)

    async def terminate(conn: Connection) -> None:
        await conn.execute(
            "CREATE FUNCTION end_backend() RETURNS trigger LANGUAGE plpgsql AS"
            " $$ BEGIN PERFORM pg_terminate_backend(pg_backend_pid()); RETURN NEW; END $$"
        )
        await conn.execute(
            "CREATE TRIGGER end_backend BEFORE INSERT ON steps FOR EACH ROW"
            " WHEN (NEW.kind = 'error') EXECUTE FUNCTION end_backend()"
        )

    stuck = with_engine(stack.database_url, make)
    on(as_owner(stack.database_url), terminate)
    passed_over = PassedOver(timedelta(seconds=60))

    async def go(engine: AsyncEngine) -> tuple[BaseException | None, Job, list[Step]]:
        raised: BaseException | None = None
        try:
            async with engine.begin() as conn:
                await claim_job(conn, worker_id="w", passed_over=passed_over)
        except Exception as error:
            raised = error
        job, steps = await read(engine, stuck.id)
        return raised, job, steps

    with log_records() as records:
        raised, job, steps = with_engine(stack.database_url, go)

    assert raised is not None
    assert (job.status, job.error, steps) == (S.RUNNING, None, [])
    assert passed_over.ids() == []
    assert records_of(records, PASSED_OVER) == []
