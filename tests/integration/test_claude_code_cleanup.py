"""What ends a `claude_code` job's container and removes its workspace, against the real daemon.

The workspace watcher, the claim that ends a job, the container sweep and
the container's own deadline (ADR 0043). Uses the stub and the helpers of
`test_claude_code_job`.
"""

import time
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.sandbox.docker import Docker
from runtime.sandbox.runner import MIB
from runtime.store.jobs import Job
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind
from runtime.worker.claude_code import run_claude_code_job

from .test_claude_code_job import Claude, claim, of, read, spec, submit
from .test_claude_code_job import claude as claude
from .test_claude_code_job import stub_image as stub_image
from .test_sandbox import our_containers
from .test_sandbox import workspace_volume as workspace_volume

# The workspace watcher


@pytest.mark.parametrize(
    ("switches", "limits", "error"),
    [
        (
            {"fill_mib": 8},
            {"workspace_limit": 4 * MIB},
            "the job's workspace holds more than its limit of 4.0 MiB",
        ),
        (
            {"fill_files": 2000},
            {"workspace_entries": 1000},
            "the job's workspace holds more than its limit of 1000 files and directories",
        ),
    ],
)
def test_a_workspace_over_its_limit_while_the_agent_runs_ends_the_container_and_fails_the_job(
    claude: Claude, switches: dict[str, Any], limits: dict[str, Any], error: str
) -> None:
    async def body(engine: AsyncEngine, docker: Docker) -> tuple[Job, list[Step], float]:
        job_id = await submit(engine, spec(**switches, sleep=30))
        job = await claim(engine)
        runner = claude.runner(docker, watch_interval=0.2, **limits)
        started = time.monotonic()
        await run_claude_code_job(engine, runner, job, claude.settings())
        return *(await read(engine, job_id)), time.monotonic() - started

    job, steps, took = claude.run(body)

    assert job.status is JobStatus.FAILED
    assert job.error == error
    # Stopped long before the stub would have ended by itself.
    assert took < 20
    (ended,) = of(steps, StepKind.CONTAINER_ENDED)
    assert ended["ended"] == "workspace"
    assert our_containers(claude.volume) == []
    assert not claude.workspace(job.id).exists()
