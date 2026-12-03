"""What ends a `claude_code` job's container and removes its workspace, against the real daemon.

The workspace watcher, the claim that ends a job, the container sweep and
the container's own deadline (ADR 0043). Uses the stub and the helpers of
`test_claude_code_job`.
"""

import asyncio
import time
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.sandbox.docker import Docker, SandboxError
from runtime.sandbox.runner import MIB
from runtime.store.jobs import Job, cancel_job
from runtime.store.kinds import JobKind
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind
from runtime.tools.base import ToolRegistry
from runtime.worker.claude_code import container_name, run_claude_code_job
from runtime.worker.loop import work
from runtime.worker.workspace import prepare_workspace

from .conftest import expire_lease
from .test_claude_code_job import (
    Claude,
    claim,
    exists,
    labelled,
    of,
    read,
    spec,
    submit,
    until,
)
from .test_claude_code_job import claude as claude
from .test_claude_code_job import made as made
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


# The claim that ends a job


def test_a_claim_that_ends_a_job_removes_its_containers_of_every_epoch_then_its_workspace(
    claude: Claude, made: list[str]
) -> None:
    async def body(engine: AsyncEngine, docker: Docker) -> Job:
        job_id = await submit(engine, spec())
        first = await claim(engine)
        async with engine.begin() as conn:
            await expire_lease(conn, job_id)
        second = await claim(engine, "w2")
        made.extend(labelled(job_id, epoch) for epoch in (first.lease_epoch, second.lease_epoch))
        workspace = prepare_workspace(claude.root, job_id, {"a.txt": "a"})
        # Cancelled while held, then its worker is gone: the next claim ends it.
        async with engine.begin() as conn:
            await cancel_job(conn, job_id)
            await expire_lease(conn, job_id)
        stop = asyncio.Event()
        loop = asyncio.create_task(
            work(
                engine,
                provider=None,  # type: ignore[arg-type]
                tools=ToolRegistry(),
                settings=claude.settings(),
                worker_id="w3",
                poll_interval=0.05,
                stop=stop,
                kinds=(JobKind.CLAUDE_CODE,),
                claude_code=claude.runner(docker),
            )
        )
        try:
            # In the background, beside the loop: waited for with a bound.
            await until(lambda: not any(map(exists, made)) and not workspace.exists(), seconds=30)
        finally:
            stop.set()
            await loop
        return (await read(engine, job_id))[0]

    job = claude.run(body)

    assert job.status is JobStatus.CANCELLED
    assert not any(map(exists, made))
