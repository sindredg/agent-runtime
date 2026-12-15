"""A `claude_code` job survives a worker stopping (B1), on the fake provider and the fake forge.

Two workers of the test's own run the coding agent's real image. Each
build is one job of the scenario `claude-code-kills`: it writes an app in
two steps, pushes it and opens a pull request with the runtime tools'
CLI, each call twice, then lists every workspace file with its SHA-256.

Three builds run uninterrupted first: the shortest span from the claim to
the end is the one the kill times are drawn from. Then each build is
stopped once: by `docker kill` of the worker that holds it at a seeded
random time inside that span, or at a failpoint (`FAILPOINT`, on both
workers; the worker that takes over gets past it).
The checks (`judge.kill_problems`) read the job, its steps and the fake's
log, cleared before each build. Builds run one at a time. A failed build
keeps its logs (`logs.py`).
"""

import asyncio
import json
import random
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx2
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from claude_code_workers import (
    COMPOSE_FILE,
    Workers,
    cancel_and_clear,
    on_workers,
    read,
    started,
    submit,
    until_final,
)
from integration.conftest import REPO_ROOT
from runtime.sandbox.docker import Docker
from runtime.store.jobs import Job
from runtime.store.status import FINAL_STATUSES
from runtime.store.steps import Step

from .judge import kill_problems, manifest, served_turns, tool_results
from .logs import kept_on_failure
from .settings import POINT_RUNS, RUNS, SEED

FAILPOINT_OVERLAY = REPO_ROOT / "tests" / "integration" / "compose.claude-code-failpoint.yml"
MODEL = "claude-code-kills"
SKILLS = ["runtime-tools"]
LISTING = f"toolu_fake_{MODEL}_06_00"
POINTS = (
    "after_claim",
    "after_model_request",
    "after_tool_intent",
    "after_tool_ran",
    "after_tool_result",
)
BUDGET = 1_000_000
# A build's bound, kill and takeover included.
SECONDS = 600
# Uninterrupted builds that measure the span. Kill times are drawn from
# this part of the shortest, so a build a little faster is still killed
# before its end.
MEASURED = 3
SPAN_PART = 0.8

Kill = Callable[[AsyncEngine, Job, float], Awaitable[None]]


@pytest.fixture(scope="module")
def workers(stack_database_url: str, fake_provider_url: str, real_image: str) -> Iterator[Workers]:
    files = (COMPOSE_FILE, FAILPOINT_OVERLAY)
    with started(stack_database_url, fake_provider_url, real_image, files=files) as found:
        yield found


@dataclass
class Build:
    job: Job
    steps: list[Step]
    # The fake's log of the build: cleared before it.
    log: list[dict[str, Any]]
    # Seconds from the claim to the end.
    span: float

    @property
    def listed(self) -> dict[str, str]:
        return manifest(tool_results(self.log).get(LISTING, ""))

    def problems(self) -> list[str]:
        return kill_problems(self.job, self.steps, self.listed, served_turns(self.log, MODEL))


async def until_claimed(engine: AsyncEngine, job_id: UUID) -> tuple[Job, float]:
    """The job once a worker holds it, and the monotonic time it was seen held."""
    deadline = time.monotonic() + 120
    while True:
        job, _ = await read(engine, job_id)
        if job.lease_owner is not None:
            return job, time.monotonic()
        assert time.monotonic() < deadline, "the job was not claimed within 120 s"
        await asyncio.sleep(0.2)


def build(
    workers: Workers, fake_forge_url: str, point: str = "", kill: Kill | None = None
) -> Build:
    """One build on two workers, `point` switched on in both, `kill` run once it is claimed."""
    workers.env.update(FAILPOINT=point, FAILPOINT_TOOL="")
    # Also brings back a worker that a kill or a failpoint ended.
    workers.up(2)
    httpx2.delete(f"{workers.fake_provider_url}/_fake/requests", timeout=30).raise_for_status()
    httpx2.post(f"{fake_forge_url}/_fake/clear", timeout=30).raise_for_status()

    async def body(engine: AsyncEngine, docker: Docker) -> tuple[Job, list[Step], float]:
        job = await submit(engine, "Build the hello app.", MODEL, BUDGET, 900, skills=SKILLS)
        try:
            held, claimed = await until_claimed(engine, job.id)
            if kill is not None:
                await kill(engine, held, claimed)
            await until_final(engine, job.id, SECONDS)
            span = time.monotonic() - claimed
            ended, steps = await read(engine, job.id)
            return ended, steps, span
        finally:
            await cancel_and_clear(engine, job.id)

    job, steps, span = on_workers(workers, body)
    return Build(job, steps, workers.requests(), span)


def report(ran: Build, **more: Any) -> list[str]:
    """Print the build's line and return its problems."""
    problems = ran.problems()
    line = {
        "test": "B1",
        "seed": SEED,
        "job": str(ran.job.id),
        "status": ran.job.status.value,
        "takeovers": ran.job.takeovers,
        "span": round(ran.span, 1),
        **more,
        "problems": problems,
    }
    print(json.dumps(line))
    return problems


@pytest.fixture(scope="module")
def span(workers: Workers, fake_forge_url: str) -> float:
    """The shortest span of MEASURED uninterrupted builds, which must pass every check but
    the takeover. The first build of a session can be the slowest."""
    spans = []
    for measured in range(MEASURED):
        with kept_on_failure(workers, fake_forge_url, f"B1-measured-{measured}"):
            ran = build(workers, fake_forge_url)
            problems = [p for p in report(ran, kill="none") if not p.startswith("2:")]
            assert problems == []
            assert ran.job.takeovers == 0
        spans.append(ran.span)
    return min(spans)


def kill_at(workers: Workers, offset: float) -> Kill:
    """Kill the worker that holds the job, `offset` s after it was seen claimed."""

    async def kill(engine: AsyncEngine, held: Job, claimed: float) -> None:
        await asyncio.sleep(max(0.0, claimed + offset - time.monotonic()))
        job, _ = await read(engine, held.id)
        if job.status in FINAL_STATUSES or job.lease_owner is None:
            # Too late: the build's check 2 says so.
            return
        workers.kill_one(workers.holding(job.lease_owner))

    return kill


@pytest.mark.parametrize("run", range(RUNS))
def test_a_build_killed_at_a_random_time_ends_with_its_workspace(
    workers: Workers, fake_forge_url: str, span: float, run: int
) -> None:
    offset = random.Random(f"{SEED}:{run}").uniform(0, SPAN_PART * span)  # noqa: S311 - not a secret
    with kept_on_failure(workers, fake_forge_url, f"B1-random-{run}"):
        ran = build(workers, fake_forge_url, kill=kill_at(workers, offset))
        assert report(ran, kill="random", run=run, offset=round(offset, 2)) == []


@pytest.mark.parametrize("run", range(POINT_RUNS))
@pytest.mark.parametrize("point", POINTS)
def test_a_build_stopped_at_a_failpoint_ends_with_its_workspace(
    workers: Workers, fake_forge_url: str, point: str, run: int
) -> None:
    with kept_on_failure(workers, fake_forge_url, f"B1-{point}-{run}"):
        ran = build(workers, fake_forge_url, point=point)
        assert report(ran, kill=point, run=run) == []
