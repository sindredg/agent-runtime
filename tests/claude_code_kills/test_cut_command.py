"""A worker is killed while the coding agent's command runs, on the fake provider.

The random kills of `test_kills.py` meet commands of 1.5 s, which end before the next
claim removes their container. Here the command waits 90 s after half its work, so the
takeover cuts it. The session then has to learn that the outcome is unknown, that its
`/tmp` is gone, and go on from what is in the workspace.
"""

import asyncio
import json
import subprocess
import time
from collections.abc import Iterator

import httpx2
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from claude_code_workers import (
    COMPOSE_FILE,
    Workers,
    cancel_and_clear,
    on_workers,
    read,
    submit,
    until_final,
    until_steps,
)
from claude_code_workers import started as started_workers
from runtime.sandbox.docker import Docker
from runtime.store.jobs import Job
from runtime.store.status import JobStatus
from runtime.store.steps import Step
from runtime.worker.claude_code import CONTINUE, container_name
from stack_helpers import docker as docker_cli

from .judge import STALE_FILES, manifest, scripted, served_turns, started, tool_results
from .logs import kept_on_failure

MODEL = "claude-code-cut-command"
CUT, STATE, LISTING = (f"toolu_fake_{MODEL}_{turn:02d}_00" for turn in range(3))
SECONDS = 300


@pytest.fixture(scope="module")
def workers(stack_database_url: str, fake_provider_url: str, real_image: str) -> Iterator[Workers]:
    files = (COMPOSE_FILE,)
    with started_workers(stack_database_url, fake_provider_url, real_image, files=files) as found:
        yield found


async def half_done(engine: AsyncEngine, job: Job) -> tuple[str, str]:
    """The job's worker and container, once the command has written the app and waits."""
    deadline = time.monotonic() + SECONDS
    while True:
        held, _ = await read(engine, job.id)
        if held.lease_owner is not None:
            name = container_name(job.id, held.lease_epoch)
            looked = ["docker", "exec", name, "test", "-e", "/workspace/app/src/hello.py"]
            seen = await asyncio.to_thread(subprocess.run, looked, capture_output=True, check=False)
            if seen.returncode == 0:
                return held.lease_owner, name
        assert time.monotonic() < deadline, f"no app within {SECONDS} s"
        await asyncio.sleep(0.5)


def test_a_command_cut_by_a_takeover_is_unknown_to_the_session_and_the_job_goes_on(
    workers: Workers, fake_forge_url: str
) -> None:
    with kept_on_failure(workers, fake_forge_url, "cut-command"):
        workers.up(2)
        httpx2.delete(f"{workers.fake_provider_url}/_fake/requests", timeout=30).raise_for_status()

        async def body(engine: AsyncEngine, docker: Docker) -> tuple[Job, list[Step]]:
            job = await submit(engine, "Build the hello app.", MODEL, 1_000_000, 900)
            try:
                owner, container = await half_done(engine, job)
                workers.kill_one(workers.holding(owner))
                await until_steps(engine, job.id, lambda steps: len(started(steps)) == 2, SECONDS)
                # Its command would run on for a while: the takeover removed it.
                left = ["docker", "ps", "-aq", "--filter", f"name=^{container}$"]
                assert await asyncio.to_thread(docker_cli, *left) == ""
                await until_final(engine, job.id, SECONDS)
                return await read(engine, job.id)
            finally:
                await cancel_and_clear(engine, job.id)

        job, steps = on_workers(workers, body)
        log = workers.requests()
        results = tool_results(log)
        print(json.dumps({"test": "cut-command", "job": str(job.id), "told": results.get(CUT)}))
        assert (job.status, job.takeovers) == (JobStatus.SUCCEEDED, 1), job.error
        assert [step.payload["resume"] for step in started(steps)] == [False, True]
        # The cut command is not sent again, and the session never hears that it worked.
        assert served_turns(log, MODEL) == [0, 1, 2, 3]
        assert "unknown" in results[CUT]
        assert CONTINUE in json.dumps([entry.get("body") for entry in log])
        # It did half its work, and nothing more after the takeover.
        assert results[STATE].splitlines() == [
            "/tmp/note gone",  # noqa: S108
            "README.md gone",
            "app/src/hello.py there",
        ]
        assert manifest(results[LISTING]) == scripted(STALE_FILES)
