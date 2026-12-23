"""SC-009 for a `claude_code` job: a cut database starts nothing new, and the job goes on after it.

Two workers of the test's own run the coding agent's real image with the
default lease (30 s, heartbeat 10 s, `compose.default-lease.yml`). The job
runs the scenario `claude-code-held`: its first answer is held 330 s. Once
the fake provider has the call, the stack's database is cut for 90 s,
paused or stopped (`tests/database_cut.py`, which holds the pass line).
Once it is back the other worker takes the job over, and the held answer
comes again. The job has to succeed, and `runtime verify` to pass on it.

The cut stops the database of the whole stack, so this test runs only by
`make claude-code-cut` (marker `cut`), not with the kill runs. A failed run
keeps its logs (`logs.py`).
"""

import asyncio
import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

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
    until_steps,
)
from database_cut import (
    CUT_SECONDS,
    FORMS,
    HEARTBEAT_SECONDS,
    LEASE_SECONDS,
    Action,
    ContainerEvent,
    Cut,
    EventLog,
    Measured,
    addresses,
    clock_offset,
    container_starts,
    cut,
    ended,
    model_calls,
    now,
    postgres,
    quiet,
    takeover,
    verify,
)
from runtime.sandbox.docker import Docker
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind
from stack_helpers import docker

from .logs import kept_on_failure

pytestmark = pytest.mark.cut

DEFAULT_LEASE = Path(__file__).with_name("compose.default-lease.yml")
MODEL = "claude-code-held"
BUDGET = 1_000_000
# The job's deadline, past the held answer.
DEADLINE = 900
SECONDS = 300
# From the database's return: the takeover, the answer held once more, the end.
FINISH_SECONDS = 600


@pytest.fixture(scope="module")
def workers(stack_database_url: str, fake_provider_url: str, real_image: str) -> Iterator[Workers]:
    with started(
        stack_database_url, fake_provider_url, real_image, files=(COMPOSE_FILE, DEFAULT_LEASE)
    ) as found:
        yield found


def sessions(steps: list[Step]) -> set[str]:
    return {str(s.payload["session_id"]) for s in steps if s.kind is StepKind.CONTAINER_STARTED}


def requests_of(workers: Workers, wanted: set[str]) -> list[dict[str, Any]]:
    return [entry for entry in workers.requests() if entry.get("session_id") in wanted]


def forge_writes(fake_forge_url: str, since: datetime) -> list[Action]:
    listed = httpx2.get(f"{fake_forge_url}/_fake/requests", timeout=30).raise_for_status().json()
    return [
        Action(f"forge {entry['route']}", at, str(entry.get("client")))
        for entry in listed
        if (at := datetime.fromtimestamp(float(entry["at"]), UTC)) > since
    ]


@pytest.mark.parametrize("form", FORMS)
def test_a_cut_database_ends_the_container_and_starts_nothing(
    workers: Workers, fake_forge_url: str, form: str
) -> None:
    with kept_on_failure(workers, fake_forge_url, f"cut-{form}"):
        workers.up(2)
        httpx2.delete(f"{workers.fake_provider_url}/_fake/requests", timeout=30).raise_for_status()
        httpx2.post(f"{fake_forge_url}/_fake/clear", timeout=30).raise_for_status()
        load = quiet()
        seen: dict[str, Any] = {}

        async def body(engine: AsyncEngine, _: Docker) -> None:
            seen["submitted"] = now()
            job = await submit(engine, "Wait for the answer.", MODEL, BUDGET, DEADLINE)
            seen["job"] = job.id
            since = seen["submitted"] - timedelta(seconds=5)
            with EventLog(str(job.id), since) as watched:
                try:
                    steps = await until_steps(engine, job.id, lambda s: bool(sessions(s)), SECONDS)
                    deadline = time.monotonic() + SECONDS
                    while not await asyncio.to_thread(requests_of, workers, sessions(steps)):
                        assert time.monotonic() < deadline, (
                            "the agent's call never reached the fake"
                        )
                        await asyncio.sleep(0.2)
                    held = (await read(engine, job.id))[0]
                    assert held.lease_owner is not None
                    worker = workers.holding(held.lease_owner)
                    running = docker(
                        "docker", "ps", "--filter", f"label=agent-runtime.job={job.id}",
                        "--format", "{{.Names}}",
                    ).split()  # fmt: skip
                    seen.update(
                        worker=worker,
                        epoch=held.lease_epoch,
                        sources=addresses(worker, docker),
                        offset=clock_offset(worker, docker),
                        running=running,
                    )
                    with cut(postgres(docker), form, docker) as done:
                        await asyncio.sleep(CUT_SECONDS)
                    seen["cut"] = done
                    # The pool's connections did not outlive a stopped database.
                    await engine.dispose()
                    seen["final"] = await until_final(engine, job.id, FINISH_SECONDS)
                    seen["steps"] = (await read(engine, job.id))[1]
                finally:
                    await cancel_and_clear(engine, job.id)
                seen["events"] = await asyncio.to_thread(watched.events)

        on_workers(workers, body)
        done: Cut = seen["cut"]
        assert done.began is not None
        assert done.answering_at is not None
        assert done.restore_sent is not None
        job_id = str(seen["job"])
        status, verified = verify(workers.database_url, job_id)
        events: list[ContainerEvent] = seen["events"]
        logged = workers.log()
        texts = ["\n".join(json.dumps(entry) for entry in logged)]
        actions = (
            model_calls(requests_of(workers, sessions(seen["steps"])))
            + container_starts(events)
            + forge_writes(fake_forge_url, done.began)
        )
        measured = Measured(
            loss=done.began,
            back_at=done.restore_sent,
            actions=actions,
            in_flight_end=ended(events, seen["running"]),
            in_flight_how="the containers died",
            old_sources=seen["sources"],
            old_epoch=seen["epoch"],
            takeover_at=takeover(texts, job_id, seen["epoch"]),
        )
        final = seen["final"]
        problems = measured.problems()
        if (final.status, final.takeovers) != (JobStatus.SUCCEEDED, 1):
            problems.append(
                f"the job ended {final.status} after {final.takeovers} takeovers: {final.error}"
            )
        if measured.takeover_at is None:  # Without it nothing judged the old worker's late calls.
            problems.append("no worker logged the takeover")
        line = {
            "test": "cut",
            "form": form,
            "scenario": MODEL,
            "lease_seconds": LEASE_SECONDS,
            "heartbeat_seconds": HEARTBEAT_SECONDS,
            "cut_seconds": CUT_SECONDS,
            "load_average": round(load, 2),
            "container_clock_minus_host_seconds": seen["offset"],
            "job": job_id,
            "status": final.status.value,
            "error": final.error,
            "takeovers": final.takeovers,
            "verify_status": status,
            "containers": seen["running"],
            **done.record(),
            **measured.record(),
            "problems": problems,
        }
        print(json.dumps(line, default=str))
        assert status == 0, verified
        assert problems == [], "\n".join(problems)
