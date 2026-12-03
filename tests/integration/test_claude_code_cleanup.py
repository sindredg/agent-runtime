"""What ends a `claude_code` job's container and removes its workspace, against the real daemon.

The workspace watcher, the claim that ends a job, the container sweep and
the container's own deadline (ADR 0043). Uses the stub and the helpers of
`test_claude_code_job`.
"""

import time
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.sandbox.docker import Docker, SandboxError
from runtime.sandbox.runner import MIB
from runtime.store.jobs import Job
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind
from runtime.worker.claude_code import container_name, run_claude_code_job

from .test_claude_code_job import Claude, claim, exists, of, read, spec, submit
from .test_claude_code_job import claude as claude
from .test_claude_code_job import stub_image as stub_image
from .test_sandbox import docker_cli, our_containers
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


# The worker's own removal


class RemoveFails:
    """A Docker client whose removals fail: the daemon answers, then errs."""

    def __init__(self, docker: Docker) -> None:
        self.docker = docker

    async def remove(self, container_id: str, *, within: float = 10.0) -> None:
        raise SandboxError("Docker could not be reached: the removal")

    def __getattr__(self, name: str) -> Any:
        return getattr(self.docker, name)


def test_a_container_the_worker_could_not_remove_keeps_the_workspace(claude: Claude) -> None:
    """The coding agent may still run in it: the workspace would be walked beside it."""

    async def body(engine: AsyncEngine, docker: Docker) -> tuple[Job, str]:
        job_id = await submit(engine, spec())
        job = await claim(engine)
        await run_claude_code_job(
            engine, claude.runner(RemoveFails(docker)), job, claude.settings()
        )
        return (await read(engine, job_id))[0], container_name(job.id, job.lease_epoch)

    job, name = claude.run(body)
    try:
        assert job.status is JobStatus.SUCCEEDED, job.error
        assert exists(name)
        assert claude.workspace(job.id).is_dir()
    finally:
        docker_cli("rm", "--force", name)
