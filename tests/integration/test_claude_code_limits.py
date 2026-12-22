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
import json
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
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
from runtime.worker import model_proxy
from runtime.worker.budget import BUDGET_FAILURE

from .conftest import database_now
from .test_claude_code_image import Ran, Real, on_docker, reach_the_fake
from .test_claude_code_image import fake_network as fake_network
from .test_claude_code_image import real as real
from .test_claude_code_job import model_worker as model_worker
from .test_claude_code_job import worker_path as worker_path
from .test_sandbox import docker_cli
from .test_sandbox import workspace_volume as workspace_volume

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


# Two long waits through the real command line, at the same time
#
# `claude-code-held` holds its one answer 330 s, past the command line's
# 300 s watchdog for a silent stream. RUNS jobs run at once, one on each of
# RUNS workers. One more job, on a worker of its own, finds the provider busy
# for BUSY_SECONDS. The command line's ten retries alone would end within
# 200 s. Under its retry watchdog it asks for the tenth time 255.5 s or more
# after the first, and within 320 s.
HELD_MODEL = "claude-code-held"
HELD_SECONDS = 330
BUSY_SECONDS = 240
# The agent's ten default retries end before this: 159.5 s of waits, each up to 25 % longer.
DEFAULT_RETRIES_END = 200
HELLO = "claude-code-hello"


def test_a_held_answer_and_a_busy_provider_end_no_job(workers: Workers) -> None:
    async def body(engine: AsyncEngine, docker: Docker) -> list[Run]:
        # The busy one first: when its retries run out, the test ends there.
        models = [HELLO, *[HELD_MODEL] * RUNS]
        jobs = [await submit(engine, PROMPT, model, LARGE_BUDGET, 900) for model in models]
        runs = []
        try:
            for job in jobs:
                await until_final(engine, job.id, HELD_SECONDS + 300)
                runs.append(await finish(workers, engine, job.id))
                assert runs[-1].job.status is JobStatus.SUCCEEDED, runs[-1].job.error
            return runs
        finally:
            for job in jobs:
                await cancel_and_clear(engine, job.id)

    url = f"{workers.fake_provider_url}/_fake/busy"
    trouble = {"model": HELLO, "status": 529, "seconds": BUSY_SECONDS}
    try:
        workers.up(RUNS + 1)
        # Read before the fake starts to count: it is busy at least until then.
        busy_until = datetime.now(UTC) + timedelta(seconds=BUSY_SECONDS)
        assert httpx2.put(url, json=trouble, timeout=10).status_code == 204
        runs = on_workers(workers, body)
    finally:
        try:
            httpx2.delete(url, timeout=10).raise_for_status()
        finally:
            workers.up(1)
    for ran in runs:
        (ended,) = ran.of(StepKind.CONTAINER_ENDED)
        assert ended.payload["is_error"] is False
    busy, *held = runs
    assert [len(ran.requests) for ran in held] == [1] * RUNS
    # The first call is refused until the provider has time. Then every call is answered.
    answered = len(busy.answered)
    refused = len(busy.requests) - answered
    assert refused
    assert [r["status"] for r in busy.requests] == [529] * refused + [200] * answered
    # The provider had no time yet when the default retries would have ended.
    first = datetime.fromisoformat(busy.requests[0]["received_at"])
    assert (busy_until - first).total_seconds() > DEFAULT_RETRIES_END


def in_a_job(
    workers: Workers, route: str, trouble: dict[str, Any], deadline_in: float
) -> tuple[Run, float]:
    """One job on the fake in `trouble`, and the seconds left to its deadline at its end."""

    async def body(engine: AsyncEngine, docker: Docker) -> tuple[Run, float]:
        job = await submit(engine, PROMPT, HELLO, LARGE_BUDGET, deadline_in)
        try:
            await until_final(engine, job.id, deadline_in + 30)
            async with engine.connect() as conn:
                left = (job.deadline - await database_now(conn)).total_seconds()
            return await finish(workers, engine, job.id), left
        finally:
            await cancel_and_clear(engine, job.id)

    url = f"{workers.fake_provider_url}/_fake/{route}"
    try:
        # Inside: the fake may be in trouble although its answer was lost.
        assert httpx2.put(url, json={"model": HELLO, **trouble}, timeout=10).status_code == 204
        return on_workers(workers, body)
    finally:
        httpx2.delete(url, timeout=10).raise_for_status()


@pytest.mark.parametrize(
    ("kind", "count"), [("stream_error", 1), ("broken_stream", 2), ("no_stop_reason", 1)]
)
def test_the_job_retries_a_broken_answer_with_streaming(
    workers: Workers, kind: str, count: int
) -> None:
    fault = {"kind": kind, "count": count}
    if kind == "stream_error":
        fault["error"] = "api_error"
    ran, _ = in_a_job(workers, "fault", fault, 180)
    assert ran.job.status is JobStatus.SUCCEEDED, ran.job.error
    broken = [at for at, r in enumerate(ran.requests) if r.get("fault") == kind]
    assert len(broken) == count
    for at in broken:
        # The same call again: nothing of the broken answer is in it.
        again, before = ran.requests[at + 1]["body"], ran.requests[at]["body"]
        assert again["messages"] == before["messages"]
    assert all(r["body"]["stream"] is True for r in ran.requests)
    responses = ran.of(StepKind.MODEL_RESPONSE)
    assert sum(s.payload.get("withheld") is True for s in responses) == count
    assert not [
        line
        for line in workers.log()
        if line.get("job_id") == str(ran.job.id) and line.get("message") == model_proxy.REFUSED_LINE
    ]


# A refused thinking block through the real command line
#
# Each answer of `claude-code-thinking` starts with a thinking block. The fault
# hits the fourth call, which holds three: the fake refuses these from then on.
THINKING_MODEL = "claude-code-thinking"


def thinking(entry: dict[str, Any]) -> list[str]:
    """The signature of each thinking block the call holds."""
    return [
        block["signature"]
        for message in entry["body"]["messages"]
        if isinstance(message["content"], list)
        for block in message["content"]
        if block["type"] == "thinking"
    ]


def without_thinking(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """The call's messages, less their thinking blocks."""
    return [
        {**message, "content": [b for b in message["content"] if b["type"] != "thinking"]}
        if isinstance(message["content"], list)
        else message
        for message in entry["body"]["messages"]
    ]


def test_a_refused_thinking_block_costs_the_job_one_call_without_tokens(workers: Workers) -> None:
    fault = f"{workers.fake_provider_url}/_fake/fault"

    async def body(engine: AsyncEngine, docker: Docker) -> Run:
        job = await submit(engine, PROMPT, THINKING_MODEL, LARGE_BUDGET, 300)
        try:
            await until_steps(engine, job.id, calling, 120)
            session = (await read(engine, job.id))[1][0].payload["session_id"]

            def calls() -> int:
                return sum(r.get("session_id") == session for r in workers.requests())

            async with asyncio.timeout(120):
                # The fake has the third call, and holds its answer for 10 s.
                while calls() < 3:  # noqa: ASYNC110
                    await asyncio.sleep(0.2)
            put = {"model": THINKING_MODEL, "count": 1, "kind": "stale_thinking"}
            assert httpx2.put(fault, json=put, timeout=10).status_code == 204
            assert calls() == 3, "the fault came after the third answer"
            await until_final(engine, job.id, 330)
            return await finish(workers, engine, job.id)
        finally:
            await cancel_and_clear(engine, job.id)

    try:
        ran = on_workers(workers, body)
    finally:
        httpx2.delete(fault, timeout=10).raise_for_status()
    assert ran.job.status is JobStatus.SUCCEEDED, ran.job.error
    assert [r["status"] for r in ran.requests] == [200, 200, 200, 400, 200, 200, 200]
    refused, again, *later = ran.requests[3:]
    assert refused["fault"] == "stale_thinking"
    stale = thinking(refused)
    assert len(set(stale)) == 3
    # The same call again, less the refused blocks and nothing else.
    assert thinking(again) == []
    assert again["body"]["messages"] == without_thinking(refused)
    # Thinking since then is sent back, and the refused blocks stay out.
    assert [len(thinking(r)) for r in later] == [1, 2]
    assert not set(stale) & set(thinking(later[-1]))
    # The refusal is recorded, at no tokens.
    responses = [s.payload for s in ran.of(StepKind.MODEL_RESPONSE) if s.payload["status"] == 400]
    assert [(r["error_type"], r["tokens"]) for r in responses] == [("invalid_request_error", 0)]


def test_a_provider_busy_past_the_deadline_ends_the_job_there(workers: Workers) -> None:
    busy = {"status": 529, "seconds": 120, "retry_after": 1}
    ran, left = in_a_job(workers, "busy", busy, DEADLINE_IN)
    assert (ran.job.status, ran.job.error) == (JobStatus.FAILED, DEADLINE_ERROR)
    assert left >= -GONE_WITHIN
    assert len(ran.requests) >= 3 and {r["status"] for r in ran.requests} == {529}
    assert len(ran.of(StepKind.CONTAINER_STARTED)) == 1
    assert ran.job.tokens_used == 0


def test_a_spend_cap_ends_the_job_long_before_its_deadline(workers: Workers) -> None:
    """Waiting does not lift it, so the agent is told not to retry this 429."""
    ran, left = in_a_job(workers, "fault", {"kind": "spend_cap", "count": 1000}, 120)
    assert ran.job.status is JobStatus.FAILED
    assert ran.job.error != DEADLINE_ERROR and left >= 60, (ran.job.error, left)
    assert {r["fault"] for r in ran.requests} == {"spend_cap"}
    assert len(ran.requests) <= 3
    assert ran.job.tokens_used == 0


def in_trouble(
    real: Real, fake_network: str, route: str, trouble: dict[str, Any]
) -> tuple[Ran, list[dict[str, Any]]]:
    """One session on the fake in `trouble`, and the calls it got.

    The settings are the worker's, with one retry in place of its ten.
    """

    def change(body: dict[str, Any]) -> None:
        reach_the_fake(fake_network)(body)
        path = real.worker_path
        env = model_proxy.agent_env("not-a-key", path.address, path.port, HELLO)
        ten = f"CLAUDE_CODE_MAX_RETRIES={model_proxy.AGENT_RETRIES}"
        assert ten in env
        env[env.index(ten)] = "CLAUDE_CODE_MAX_RETRIES=1"
        body["Env"] += [item for item in env if item.startswith("CLAUDE_")]

    url = "http://localhost:8000/_fake"
    put = (
        "import urllib.request as r\n"
        f"req = r.Request('{url}/{route}', data={json.dumps(trouble).encode()!r}, method='PUT')\n"
        "req.add_header('Content-Type', 'application/json')\n"
        "r.urlopen(req).close()"
    )
    docker_cli("exec", fake_network, "python", "-c", put)
    ran = on_docker(
        lambda docker: real.start(
            docker, real.workspace(), uuid.uuid4(), PROMPT,
            model=HELLO, change=change, seconds=45, within=50,
        )
    )  # fmt: skip
    read = f"import urllib.request as r; print(r.urlopen('{url}/requests').read().decode())"
    return ran, json.loads(docker_cli("exec", fake_network, "python", "-c", read))


def test_the_watchdog_retries_a_busy_provider_past_one_retry(real: Real, fake_network: str) -> None:
    busy = {"status": 529, "seconds": 15, "retry_after": 1}
    ran, sent = in_trouble(real, fake_network, "busy", busy)
    assert sum(r["status"] == 529 for r in sent) >= 2
    assert ran.result is not None and ran.result["is_error"] is False, ran.stderr
    assert ran.exit_code == 0


def test_a_connection_lost_in_each_answer_ends_the_session_after_the_set_retries(
    real: Real, fake_network: str
) -> None:
    """What the proxy makes of a broken answer: retried as often as set, under the
    watchdog too, and never with a call that asks for no stream."""
    trouble = {"model": HELLO, "count": 20, "kind": "broken_stream"}
    ran, sent = in_trouble(real, fake_network, "fault", trouble)
    assert [(r["fault"], r["body"]["stream"]) for r in sent] == [("broken_stream", True)] * 2
    assert ran.result is not None and ran.result["is_error"] is True, ran.stderr
