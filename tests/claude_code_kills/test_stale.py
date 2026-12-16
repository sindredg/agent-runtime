"""A stale container cannot act after a takeover, on the fake provider and the fake forge.

Two workers of the test's own run the coding agent's real image, with
KEEP_OLDER_CONTAINERS on (`compose.keep-older.yml`): a newer claim leaves
the older claim's container running. The job runs the scenario
`claude-code-stale`. Once its container is in the stale step, the worker
that holds it is paused for PAUSE s; the other worker takes the job over;
the paused worker is unpaused while the job still runs.

The stale step waits 30 s, then sends a model call and a push in parallel
with its container's own token, each caller writing its status and times
to a file named by the container. The live container's next step waits
for those files, sends the same two calls as a control, and prints every
file. The checks (`judge.stale_problems`) read the job, its steps, both
fakes' logs and the printed files. A failed run keeps its logs (`logs.py`).
"""

import asyncio
import json
import subprocess
import time
from collections.abc import Iterator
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
from integration.test_sandbox import docker_cli
from runtime.sandbox.docker import Docker
from runtime.store.steps import Step, StepKind
from runtime.worker.claude_code import container_name
from runtime.worker.model_proxy import REFUSED_LINE as MODEL_REFUSED
from runtime.worker.runtime_tools import REFUSED_LINE as TOOL_REFUSED

from .judge import Stale, calls, manifest, stale_problems, tool_results
from .logs import kept_on_failure
from .settings import STALE_RUNS

KEEP_OVERLAY = Path(__file__).with_name("compose.keep-older.yml")
MODEL = "claude-code-stale"
SKILLS = ["runtime-tools"]
STALE_STEP = f"toolu_fake_{MODEL}_01_00"
REPORT = f"toolu_fake_{MODEL}_02_00"
LISTING = f"toolu_fake_{MODEL}_03_00"
BUDGET = 1_000_000
# Three leases of 15 s.
PAUSE = 45.0
SECONDS = 300


@pytest.fixture(scope="module")
def workers(stack_database_url: str, fake_provider_url: str, real_image: str) -> Iterator[Workers]:
    files = (COMPOSE_FILE, KEEP_OVERLAY)
    with started(stack_database_url, fake_provider_url, real_image, files=files) as found:
        yield found


def in_stale_step(steps: list[Step]) -> bool:
    """Whether the answer that starts the stale step is recorded: it is on its way to the agent."""
    for step in steps:
        content = step.payload.get("content") if step.kind is StepKind.MODEL_RESPONSE else None
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("id") == STALE_STEP:
                return True
    return False


def refusal_lines(worker: str, job_id: str) -> list[dict[str, Any]]:
    """The paused worker's refusal lines for the job: a second source, printed."""
    logged = subprocess.run(  # noqa: S603 - fixed command, a name from compose
        ["docker", "logs", worker],  # noqa: S607
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=True,
        timeout=60,
    ).stdout
    lines = []
    for text in logged.splitlines():
        try:
            entry = json.loads(text)
        except ValueError:
            continue
        if (
            isinstance(entry, dict)
            and entry.get("message") in (MODEL_REFUSED, TOOL_REFUSED)
            and entry.get("job_id") == job_id
        ):
            lines.append(entry)
    return lines


@pytest.mark.parametrize("run", range(STALE_RUNS))
def test_a_paused_workers_container_is_refused_after_the_takeover(
    workers: Workers, fake_forge_url: str, run: int
) -> None:
    with kept_on_failure(workers, fake_forge_url, f"stale-{run}"):
        workers.up(2)
        httpx2.delete(f"{workers.fake_provider_url}/_fake/requests", timeout=30).raise_for_status()
        httpx2.post(f"{fake_forge_url}/_fake/clear", timeout=30).raise_for_status()
        seen: dict[str, Any] = {}

        async def body(engine: AsyncEngine, docker: Docker) -> None:
            job = await submit(engine, "Build the hello app.", MODEL, BUDGET, 900, skills=SKILLS)
            try:
                await until_steps(engine, job.id, in_stale_step, SECONDS)
                held, _ = await read(engine, job.id)
                assert held.lease_owner is not None
                worker = workers.holding(held.lease_owner)
                old = container_name(job.id, held.lease_epoch)
                seen.update(
                    worker=worker,
                    old_epoch=held.lease_epoch,
                    old_addresses=workers.addresses(worker),
                    old_host=docker_cli("inspect", "--format", "{{.Config.Hostname}}", old).strip(),
                )
                # The answer is relayed to the agent right after its step is written.
                await asyncio.sleep(1)
                workers.pause(worker)
                seen["paused_at"] = time.time()
                try:
                    await asyncio.sleep(PAUSE)
                finally:
                    workers.unpause(worker)
                await until_final(engine, job.id, SECONDS)
                seen["job"], seen["steps"] = await read(engine, job.id)
            finally:
                await cancel_and_clear(engine, job.id)

        try:
            on_workers(workers, body)
        finally:
            if "worker" in seen:
                # Its health probes failed while it was paused: the next run's
                # `up --wait` would refuse it until a probe passes again.
                workers.until_healthy(seen["worker"])
        log = workers.requests()
        listed = httpx2.get(f"{fake_forge_url}/_fake/requests", timeout=30).raise_for_status()
        assert listed.headers["X-Fake-Dropped"] == "0"
        results = tool_results(log)
        ran = Stale(
            job=seen["job"],
            steps=seen["steps"],
            old_epoch=seen["old_epoch"],
            old_host=seen["old_host"],
            old_addresses=seen["old_addresses"],
            paused_at=seen["paused_at"],
            calls=calls(results.get(REPORT, "")),
            provider_log=log,
            forge_log=listed.json(),
            listed=manifest(results.get(LISTING, "")),
        )
        problems = stale_problems(ran)
        refused = refusal_lines(seen["worker"], str(ran.job.id))
        line = {
            "test": "stale",
            "run": run,
            "job": str(ran.job.id),
            "status": ran.job.status.value,
            "epochs": [ran.old_epoch, ran.job.lease_epoch],
            "calls": [[c.host == ran.old_host, c.kind, c.status, c.sent] for c in ran.calls],
            "paused_at": ran.paused_at,
            "old_worker_refusals": [[e.get("message"), e.get("status")] for e in refused],
            "problems": problems,
        }
        print(json.dumps(line))
        assert problems == []
