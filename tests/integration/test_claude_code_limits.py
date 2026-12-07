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
import os
import subprocess
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx2
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from runtime.sandbox.docker import Docker
from runtime.sandbox.runner import JOB_LABEL, LABEL
from runtime.store.engine import sqlalchemy_url
from runtime.store.jobs import DEADLINE_ERROR, Job, cancel_job, create_job, get_job
from runtime.store.kinds import JobKind
from runtime.store.status import FINAL_STATUSES, JobStatus
from runtime.store.steps import Step, StepKind, read_steps
from runtime.worker.budget import BUDGET_FAILURE

from .conftest import REPO_ROOT, alembic, as_app, database_now, temporary_database
from .test_claude_code_image import real_image as real_image
from .test_sandbox import SOCKET, docker_cli, our_containers

COMPOSE_FILE = Path(__file__).with_name("compose.claude-code-worker.yml")
PROJECT = "agent-runtime-claude-code-worker"
FAKE_PROVIDER = "http://fake-provider:8000"
RUNS = 5
PROMPT = "Do the task."
# Every container of the job is gone this long after the deadline or the cancel.
GONE_WITHIN = 5.0
# The poller's interval, and how long it goes on past the event.
POLL = 0.2
POLL_PAST = 30.0
# The worker's line for each call it refuses for the token budget.
REFUSED_LINE = "model call refused for the token budget"


@dataclass
class Workers:
    """The test's workers of `claude_code` jobs, and the database they claim from."""

    database_url: str
    env: dict[str, str]
    fake_provider_url: str

    def compose(self, *args: str, timeout: float = 300) -> str:
        return subprocess.run(  # noqa: S603 - fixed command, arguments from the tests
            ["docker", "compose", "-p", PROJECT, "-f", str(COMPOSE_FILE), *args],  # noqa: S607
            cwd=REPO_ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
            timeout=timeout,
        ).stdout

    def up(self, count: int = 1) -> None:
        self.compose("up", "--detach", "--wait", "--scale", f"worker={count}")
        for name in self.names():
            url = docker_cli("exec", name, "printenv", "ANTHROPIC_BASE_URL").strip()
            assert url == FAKE_PROVIDER, f"{name} calls {url}"

    def names(self) -> list[str]:
        return sorted(self.compose("ps", "--format", "{{.Name}}", "worker").split())

    def kill(self) -> None:
        self.compose("kill", "worker")

    def log(self) -> list[dict[str, Any]]:
        """Every JSON line the workers logged, in the order of each worker."""
        lines = []
        for name in self.names():
            # The worker logs to stderr.
            logged = subprocess.run(  # noqa: S603 - fixed command, a name from compose
                ["docker", "logs", name],  # noqa: S607
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=True,
                timeout=60,
            ).stdout
            for line in logged.splitlines():
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    lines.append(entry)
        return lines

    def requests(self) -> list[dict[str, Any]]:
        log: list[dict[str, Any]] = httpx2.get(
            f"{self.fake_provider_url}/_fake/requests", timeout=30
        ).json()
        return log


@pytest.fixture(scope="module")
def workers(stack_database_url: str, fake_provider_url: str, real_image: str) -> Iterator[Workers]:
    volume = f"test-workspaces-{uuid.uuid4().hex}"
    with temporary_database(stack_database_url) as owner_url:
        alembic(owner_url, "upgrade", "head")
        env = {
            **os.environ,
            "DOCKER_GID": os.environ.get("DOCKER_GID", str(os.stat("/var/run/docker.sock").st_gid)),
            "CLAUDE_CODE_WORKER_DATABASE": owner_url.rsplit("/", 1)[1],
            "CLAUDE_CODE_WORKER_VOLUME": volume,
            "CLAUDE_CODE_TEST_IMAGE": real_image,
        }
        found = Workers(as_app(owner_url), env, fake_provider_url)
        # Empty: Docker fills it from the worker image's directory, with its owner.
        docker_cli("volume", "create", volume)
        try:
            found.up()
            yield found
        finally:
            found.compose("down", "--timeout", "90")
            # A failed run can leave a container that holds the volume.
            for container in our_containers(volume):
                docker_cli("rm", "--force", container)
            docker_cli("volume", "rm", "--force", volume)


# One job


@dataclass
class Watch:
    """What the poller saw of one job's containers, by the database clock."""

    # It stops at this monotonic time if the containers are not gone by then.
    until: float
    # The first list that showed both the container and its guard.
    both_at: datetime | None = None
    seen: set[str] = field(default_factory=set)
    # The first list with none, after both were seen.
    gone_at: datetime | None = None


async def watch(docker: Docker, engine: AsyncEngine, job_id: UUID, seen: Watch) -> Watch:
    """List the job's containers every POLL s until none is listed after both were seen,
    or until `seen.until`."""
    prefix = f"agent-runtime-claude-code-{job_id}-"
    async with engine.connect() as conn:
        while True:
            listed = await docker.containers({LABEL: "1", JOB_LABEL: str(job_id)})
            # Read after the list: the containers were gone by this time.
            now = await database_now(conn)
            await conn.rollback()
            names = {name.lstrip("/") for each in listed for name in each.get("Names", [])}
            seen.seen |= names
            ours = {name for name in names if name.startswith(prefix)}
            guards = {name for name in ours if name.endswith("-guard")}
            if seen.both_at is None and guards and ours - guards:
                seen.both_at = now
            if not names and seen.both_at is not None:
                seen.gone_at = now
                return seen
            if time.monotonic() >= seen.until:
                return seen
            await asyncio.sleep(POLL)


@dataclass
class Run:
    job: Job
    steps: list[Step]
    # The fake's log of the job's sessions.
    requests: list[dict[str, Any]]

    def of(self, kind: StepKind) -> list[Step]:
        return [step for step in self.steps if step.kind is kind]

    @property
    def answered(self) -> list[dict[str, Any]]:
        """The fake's answers to the job's calls."""
        return [entry for entry in self.requests if entry.get("status") == 200]


@asynccontextmanager
async def connected(workers: Workers) -> AsyncIterator[tuple[AsyncEngine, Docker]]:
    engine = create_async_engine(sqlalchemy_url(workers.database_url), pool_size=3)
    docker = Docker(SOCKET)
    try:
        yield engine, docker
    finally:
        await docker.aclose()
        await engine.dispose()


def on_workers[T](workers: Workers, body: Callable[[AsyncEngine, Docker], Awaitable[T]]) -> T:
    async def go() -> T:
        async with connected(workers) as (engine, docker):
            return await body(engine, docker)

    return asyncio.run(go())


async def submit(engine: AsyncEngine, model: str, budget: int, deadline_in: float) -> Job:
    async with engine.begin() as conn:
        now = await database_now(conn)
        return await create_job(
            conn,
            spec={"prompt": PROMPT, "model": model},
            token_budget=budget,
            deadline=now + timedelta(seconds=deadline_in),
            kind=JobKind.CLAUDE_CODE,
        )


async def read(engine: AsyncEngine, job_id: UUID) -> tuple[Job, list[Step]]:
    async with engine.connect() as conn:
        job = await get_job(conn, job_id)
        assert job is not None
        return job, await read_steps(conn, job_id)


async def until_steps(
    engine: AsyncEngine, job_id: UUID, check: Callable[[list[Step]], bool], seconds: float
) -> list[Step]:
    deadline = time.monotonic() + seconds
    while True:
        _, steps = await read(engine, job_id)
        if check(steps):
            return steps
        assert time.monotonic() < deadline, f"no such steps within {seconds:g} s"
        await asyncio.sleep(0.5)


async def until_final(engine: AsyncEngine, job_id: UUID, seconds: float) -> Job:
    deadline = time.monotonic() + seconds
    while True:
        job, _ = await read(engine, job_id)
        if job.status in FINAL_STATUSES:
            return job
        assert time.monotonic() < deadline, f"job still {job.status} after {seconds:g} s"
        await asyncio.sleep(0.5)


async def finish(workers: Workers, engine: AsyncEngine, job_id: UUID) -> Run:
    """Read back the job, its steps and the fake's log of its sessions."""
    job, steps = await read(engine, job_id)
    sessions = {s.payload["session_id"] for s in steps if s.kind is StepKind.CONTAINER_STARTED}
    log = [entry for entry in workers.requests() if entry.get("session_id") in sessions]
    return Run(job, steps, log)


def remove_containers(job_id: UUID) -> None:
    """Remove what a failed run left of the job: its containers, by name."""
    listed = docker_cli(
        "ps", "--all", "--format", "{{.Names}}", "--filter", f"label={JOB_LABEL}={job_id}"
    )
    prefix = f"agent-runtime-claude-code-{job_id}-"
    for name in listed.split():
        if name.startswith(prefix):
            docker_cli("rm", "--force", name)


async def cancel_and_clear(engine: AsyncEngine, job_id: UUID) -> None:
    """End a job a failed run left, so that the worker takes the next one."""
    job, _ = await read(engine, job_id)
    if job.status not in FINAL_STATUSES:
        async with engine.begin() as conn:
            await cancel_job(conn, job_id)
        await until_final(engine, job_id, 120)
    remove_containers(job_id)


def tokens(entry: dict[str, Any]) -> int:
    """A call's tokens by the fake's count: input, both cache counts and output."""
    usage = entry["usage"]
    return sum(
        usage[name]
        for name in (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
            "output_tokens",
        )
    )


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
        job = await submit(engine, BUDGET_MODEL, BUDGET, 600)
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
# `claude-code-waits` holds the first answer 600 s: the coding agent's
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
        job = await submit(engine, WAITS_MODEL, LARGE_BUDGET, DEADLINE_IN)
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
        job = await submit(engine, WAITS_MODEL, LARGE_BUDGET, 600)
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
        job = await submit(engine, WAITS_MODEL, LARGE_BUDGET, 600)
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
        jobs = [await submit(engine, HELD_MODEL, LARGE_BUDGET, 900) for _ in range(RUNS)]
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
