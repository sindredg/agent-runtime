"""The budget, the deadline and the cancel of `claude_code` jobs, end to end (ADR 0048).

The coding agent's real image runs on the stack's fake provider through a
worker of its own: the stack's worker image, claiming only this kind, with
its own model proxy, guard and container body
(`compose.claude-code-worker.yml`). That worker has a database of its own.
Each line runs RUNS times. The checks read the database, the fake's request
log, Docker's list of containers and the worker's log.

A poller lists the job's containers every 0.2 s and reads the database
clock after each list. The first time none is listed is when they were
gone, at the latest. It must have seen the container and its guard first,
so a list that finds nothing cannot pass.
"""

import asyncio
import time
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from claude_code_workers import (
    POLL,
    POLL_PAST,
    Run,
    Watch,
    Workers,
    cancel_and_clear,
    finish,
    on_workers,
    read,
    started,
    submit,
    tokens,
    until_final,
    until_steps,
    watch,
)
from claude_code_workers import real_image as real_image
from runtime.sandbox.docker import Docker
from runtime.sandbox.runner import JOB_LABEL, LABEL
from runtime.store.jobs import DEADLINE_ERROR, Job, cancel_job
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind
from runtime.worker.budget import BUDGET_FAILURE

from .conftest import database_now

RUNS = 5
PROMPT = "Do the task."
# Every container of the job is gone this long after the deadline or the cancel.
GONE_WITHIN = 5.0
# The worker's line for each call it refuses for the token budget.
REFUSED_LINE = "model call refused for the token budget"


@pytest.fixture(scope="module")
def workers(stack_database_url: str, fake_provider_url: str, real_image: str) -> Iterator[Workers]:
    with started(stack_database_url, fake_provider_url, real_image) as found:
        yield found


# Over the budget
#
# Sized from the coding agent's calls (CLI 2.1.332, arm64) before the first
# run of this line. A call of `claude-code-budget` costs its input estimate
# (5,156 tokens for the first call, about 83 more for each later one) plus
# 36 output tokens. 4,000 of that input are cache tokens: 3,000 read and
# 1,000 written, on every turn. The proxy reserves the call's bound (22,321
# for the first call, about 331 more for each later one) plus 32,000 output
# tokens, lowered to what fits. With BUDGET the 8th call is refused, after
# about 38,000 tokens. Broken:
# - no reservation check: all 17 calls run, about 99,000 tokens;
# - cache tokens not counted: each call counts 4,000 less, so all 17 fit by
#   the proxy's count, and `tokens_used` falls short of the fake's sum.
BUDGET = 60_000
BUDGET_MODEL = "claude-code-budget"


@pytest.mark.parametrize("run", range(1, RUNS + 1))
def test_an_over_budget_job_spends_at_most_its_budget_and_fails_for_it(
    workers: Workers, run: int
) -> None:
    async def body(engine: AsyncEngine, docker: Docker) -> tuple[Run, list[dict[str, Any]]]:
        job = await submit(engine, PROMPT, BUDGET_MODEL, BUDGET, 600)
        try:
            await until_final(engine, job.id, 240)
            listed = await docker.containers({LABEL: "1", JOB_LABEL: str(job.id)})
            return await finish(workers, engine, job.id), listed
        finally:
            await cancel_and_clear(engine, job.id)

    ran, listed = on_workers(workers, body)
    answered = ran.answered
    spent = sum(tokens(entry) for entry in answered)
    assert answered
    for entry in answered:
        assert entry["usage"]["cache_read_input_tokens"] > 0
        assert entry["usage"]["cache_creation_input_tokens"] > 0
    # (b) is exact only with no call recorded at its reservation.
    assert not [step for step in ran.of(StepKind.MODEL_RESPONSE) if step.payload.get("cut")]
    # (a) and (b) in one line, so a failure shows both.
    within, counted = spent <= BUDGET, ran.job.tokens_used == spent
    assert (within, counted) == (True, True), (spent, ran.job.tokens_used)
    # (c)
    assert ran.job.status is JobStatus.FAILED
    assert ran.job.error is not None
    assert ran.job.error.startswith(BUDGET_FAILURE)
    (ended,) = ran.of(StepKind.CONTAINER_ENDED)
    assert ended.payload["ended"] == "budget"
    # (d)
    assert listed == []
    # The fake got only the calls that fit.
    assert len(ran.requests) == len(ran.of(StepKind.MODEL_REQUEST)) == len(answered)
    # The first refusal is the budget's. A later one is a call refused as the
    # claim ends, at once and spending nothing: a side call of the coding
    # agent, or the refused call sent again unchanged, which the coding agent
    # may do. A body sent again with another `max_tokens` would mean the
    # refusal's text invited a smaller retry.
    refused = [
        line
        for line in workers.log()
        if line.get("message") == REFUSED_LINE and line.get("job_id") == str(ran.job.id)
    ]
    assert [line["refusal"] for line in refused] == ["budget"] + ["claim_ending"] * (
        len(refused) - 1
    )
    first: dict[str, int] = {}
    for line in refused:
        first.setdefault(line["body_sha256"], line["max_tokens"])
    asked = [(line["body_sha256"], line["max_tokens"]) for line in refused]
    assert all(isinstance(tokens, int) for _, tokens in asked), asked
    assert all(tokens == first[digest] for digest, tokens in asked), asked


def calling(steps: list[Step]) -> bool:
    return any(step.kind is StepKind.MODEL_REQUEST for step in steps)


# The deadline and the cancel
#
# `claude-code-waits` holds the first answer 900 s: the coding agent's
# container would still run long after the deadline or the cancel.
WAITS_MODEL = "claude-code-waits"
# From the job's creation: time for the claim, the guard and the container.
DEADLINE_IN = 30.0
LARGE_BUDGET = 10_000_000


@pytest.mark.parametrize("run", range(1, RUNS + 1))
def test_a_late_jobs_containers_are_gone_within_5_s_of_its_deadline(
    workers: Workers, run: int
) -> None:
    async def body(engine: AsyncEngine, docker: Docker) -> Job:
        job = await submit(engine, PROMPT, WAITS_MODEL, LARGE_BUDGET, DEADLINE_IN)
        try:
            seen = Watch(time.monotonic() + DEADLINE_IN + POLL_PAST)
            await watch(docker, engine, job.id, seen)
            # Before the cleanup, whose wait would otherwise fail first.
            assert seen.both_at is not None
            assert seen.both_at < job.deadline
            assert seen.gone_at is not None, f"still listed {POLL_PAST:g} s after the deadline"
            assert (seen.gone_at - job.deadline).total_seconds() <= GONE_WITHIN
            return await until_final(engine, job.id, 60)
        finally:
            await cancel_and_clear(engine, job.id)

    final = on_workers(workers, body)
    assert (final.status, final.error) == (JobStatus.FAILED, DEADLINE_ERROR)


@pytest.mark.parametrize("run", range(1, RUNS + 1))
def test_a_cancelled_jobs_containers_are_gone_within_5_s_of_the_cancel(
    workers: Workers, run: int
) -> None:
    async def body(engine: AsyncEngine, docker: Docker) -> Job:
        job = await submit(engine, PROMPT, WAITS_MODEL, LARGE_BUDGET, 600)
        try:
            seen = Watch(time.monotonic() + 300)
            watching = asyncio.ensure_future(watch(docker, engine, job.id, seen))
            # Its call is upstream, held by the fake.
            await until_steps(engine, job.id, calling, 120)
            async with asyncio.timeout(30):
                while seen.both_at is None:  # noqa: ASYNC110 - the poller sets it
                    await asyncio.sleep(POLL)
            async with engine.begin() as conn:
                await cancel_job(conn, job.id)
                # Read before the commit: the cancel committed after it.
                asked_at = await database_now(conn)
            seen.until = time.monotonic() + POLL_PAST
            await watching
            # Before the cleanup, whose wait would otherwise fail first.
            assert seen.both_at < asked_at
            assert seen.gone_at is not None, f"still listed {POLL_PAST:g} s after the cancel"
            assert (seen.gone_at - asked_at).total_seconds() <= GONE_WITHIN
            return await until_final(engine, job.id, 60)
        finally:
            await cancel_and_clear(engine, job.id)

    final = on_workers(workers, body)
    assert final.status is JobStatus.CANCELLED


# A call unanswered when its worker is killed


@pytest.mark.parametrize("run", range(1, RUNS + 1))
def test_a_call_unanswered_when_its_worker_is_killed_counts_in_the_next_claim(
    workers: Workers, run: int
) -> None:
    def asked(steps: list[Step], epoch: int = 0) -> list[Step]:
        return [s for s in steps if s.kind is StepKind.MODEL_REQUEST and s.lease_epoch > epoch]

    def held(session: str) -> bool:
        return any(entry.get("session_id") == session for entry in workers.requests())

    async def body(engine: AsyncEngine, docker: Docker) -> tuple[list[Step], Step, Step]:
        job = await submit(engine, PROMPT, WAITS_MODEL, LARGE_BUDGET, 600)
        try:
            (first,) = asked(await until_steps(engine, job.id, calling, 120))
            # The fake holds the call: it is upstream when the worker dies.
            session = (await read(engine, job.id))[1][0].payload["session_id"]
            async with asyncio.timeout(30):
                while not held(session):  # noqa: ASYNC110 - the fake has no event for it
                    await asyncio.sleep(0.2)
            workers.kill()
            workers.up()
            steps = await until_steps(
                engine, job.id, lambda steps: bool(asked(steps, first.lease_epoch)), 180
            )
            return steps, first, asked(steps, first.lease_epoch)[0]
        finally:
            await cancel_and_clear(engine, job.id)

    steps, first, second = on_workers(workers, body)
    responses = [s for s in steps if s.kind is StepKind.MODEL_RESPONSE and s.seq < second.seq]
    # No answer of the first call was recorded: the next claim counts it.
    assert [s for s in responses if s.payload["request"] == first.seq] == []
    earlier = sum(s.payload["tokens"] for s in responses)
    sent = first.payload["input_bound"] + first.payload["max_tokens"]
    assert second.payload["tokens_used"] == earlier + sent


# A held answer through the real command line
#
# `claude-code-held` holds its one answer 330 s, past the command line's
# 300 s watchdog. RUNS jobs run at once, one on each of RUNS workers.
HELD_MODEL = "claude-code-held"
HELD_SECONDS = 330


def test_an_answer_held_past_the_watchdog_ends_the_turn_with_one_request(
    workers: Workers,
) -> None:
    async def body(engine: AsyncEngine, docker: Docker) -> list[Run]:
        jobs = [await submit(engine, PROMPT, HELD_MODEL, LARGE_BUDGET, 900) for _ in range(RUNS)]
        try:
            for job in jobs:
                await until_final(engine, job.id, HELD_SECONDS + 300)
            return [await finish(workers, engine, job.id) for job in jobs]
        finally:
            for job in jobs:
                await cancel_and_clear(engine, job.id)

    workers.up(RUNS)
    try:
        runs = on_workers(workers, body)
    finally:
        workers.up(1)
    for ran in runs:
        assert ran.job.status is JobStatus.SUCCEEDED, ran.job.error
        (ended,) = ran.of(StepKind.CONTAINER_ENDED)
        assert ended.payload["is_error"] is False
        assert len(ran.requests) == 1
