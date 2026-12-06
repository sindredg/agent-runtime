"""What ends a `claude_code` job's container and removes its workspace, against the real daemon.

The workspace watcher, the claim that ends a job, the container sweep and
the container's own deadline (ADR 0043). Uses the stub and the helpers of
`test_claude_code_job`.
"""

import asyncio
import json
import math
import time
import uuid
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.provider.messages import AnthropicProvider
from runtime.sandbox.docker import Docker, SandboxError
from runtime.sandbox.runner import EPOCH_LABEL, JOB_LABEL, KILL_MARGIN, KIND_LABEL, LABEL, MIB
from runtime.store.jobs import DEADLINE_ERROR, Job, cancel_job, fail_overdue
from runtime.store.kinds import JobKind
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind
from runtime.tools.base import ToolRegistry
from runtime.worker.claude_code import ClaudeCode, container_name, guard_name, run_claude_code_job
from runtime.worker.loop import work
from runtime.worker.sweep import sweep_workspaces
from runtime.worker.workspace import prepare_workspace

from .conftest import Stack, expire_lease
from .test_claude_code_job import (
    STUB,
    Claude,
    NeverRemoves,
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
from .test_claude_code_job import model_worker as model_worker
from .test_claude_code_job import stub_image as stub_image
from .test_claude_code_job import worker_path as worker_path
from .test_sandbox import docker_cli, docker_spans, our_containers, running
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


# The container sweep

# Only the containers of one test carry its value of this label, and the
# sweep a test runs lists only those: a sweep under test never sees the
# containers of another stack or test on the same daemon.
TEST_LABEL = "agent-runtime.test"


class Scoped:
    """A Docker client that lists only one test's containers, and marks those it makes."""

    def __init__(self, docker: Any, scope: str) -> None:
        self.docker = docker
        self.scope = scope

    async def containers(self, labels: dict[str, str]) -> list[dict[str, Any]]:
        return list(await self.docker.containers({**labels, TEST_LABEL: self.scope}))

    async def create(self, name: str, config: dict[str, Any]) -> None:
        config["Labels"][TEST_LABEL] = self.scope
        await self.docker.create(name, config)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.docker, name)


class RemoveFailsFor(Scoped):
    """As Scoped, but the removal of the containers named here fails."""

    def __init__(self, docker: Any, scope: str, names: set[str]) -> None:
        super().__init__(docker, scope)
        self.names = names
        self.ids: set[str] = set()

    async def containers(self, labels: dict[str, str]) -> list[dict[str, Any]]:
        found = await super().containers(labels)
        self.ids |= {c["Id"] for c in found if {f"/{n}" for n in self.names} & set(c["Names"])}
        return found

    async def remove(self, container_id: str, *, within: float = 10.0) -> None:
        if container_id in self.ids:
            raise SandboxError("Docker could not be reached: the removal")
        await self.docker.remove(container_id, within=within)


class RemoveFails:
    """A Docker client whose removals fail, as the worker's own can."""

    def __init__(self, docker: Any) -> None:
        self.docker = docker

    async def remove(self, container_id: str, *, within: float = 10.0) -> None:
        raise SandboxError("Docker could not be reached: the removal")

    def __getattr__(self, name: str) -> Any:
        return getattr(self.docker, name)


class ListFailsFor(Scoped):
    """As Scoped, but the first list of a pass fails."""

    def __init__(self, docker: Any, scope: str) -> None:
        super().__init__(docker, scope)
        self.lists = 0

    async def containers(self, labels: dict[str, str]) -> list[dict[str, Any]]:
        self.lists += 1
        if self.lists == 1:
            raise SandboxError("Docker could not be reached: the list")
        return await super().containers(labels)


@pytest.fixture
def scope() -> str:
    return uuid.uuid4().hex


class Make(Protocol):
    def __call__(
        self, job_id: uuid.UUID | str, epoch: int | str, *, kind: bool = True, start: bool = False
    ) -> str: ...


@pytest.fixture
def sweep_made(scope: str) -> Iterator[Make]:
    """Makes a `claude_code` container of the test, never started; all removed afterwards.

    Without `kind`, it is a sandbox tool container of that job: it has no kind
    label. With `start`, it is started and runs until it is removed.
    """
    names: list[str] = []

    def make(
        job_id: uuid.UUID | str, epoch: int | str, *, kind: bool = True, start: bool = False
    ) -> str:
        name = f"test-claude-code-{uuid.uuid4().hex}"
        kind_label = ["--label", f"{KIND_LABEL}=claude_code"] if kind else []
        docker_cli(
            "create", "--name", name,
            "--label", f"{LABEL}=1", *kind_label,
            "--label", f"{JOB_LABEL}={job_id}", "--label", f"{EPOCH_LABEL}={epoch}",
            "--label", f"{TEST_LABEL}={scope}",
            STUB, *(["sleep", "300"] if start else ["true"]),
        )  # fmt: skip
        names.append(name)
        if start:
            docker_cli("start", name)
        return name

    yield make
    for name in names:
        docker_cli("rm", "--force", name)


def workspace_of(claude: Claude, job_id: uuid.UUID) -> Path:
    path = claude.workspace(job_id)
    path.mkdir()
    (path / "a.txt").write_text("a")
    return path


def swept(claude: Claude, docker: Any, scope: str) -> ClaudeCode:
    """The runner a worker of the kind sweeps with, seeing only this test's containers."""
    return claude.runner(Scoped(docker, scope))


def test_the_sweep_removes_the_containers_of_jobs_made_final_without_a_claim(
    claude: Claude, scope: str, sweep_made: Make
) -> None:
    """An API cancel of a job no worker holds, and the deadline of a dead worker's job.

    A sandbox tool container of a final job stays: it is not of the kind."""

    async def body(engine: AsyncEngine, docker: Docker) -> tuple[list[Job], list[str], str, int]:
        cancelled = await submit(engine, spec())
        async with engine.begin() as conn:
            await cancel_job(conn, cancelled)
        overdue = await submit(engine, spec(), seconds=2)
        held = await claim(engine)
        assert held.id == overdue
        async with engine.begin() as conn:
            await expire_lease(conn, overdue)
        names = [sweep_made(cancelled, 0), sweep_made(overdue, held.lease_epoch, start=True)]
        tool = sweep_made(cancelled, 0, kind=False)
        for job_id in (cancelled, overdue):
            workspace_of(claude, job_id)
        await asyncio.sleep(2.5)
        async with engine.begin() as conn:
            assert [job.id for job in await fail_overdue(conn)] == [overdue]
        # Still running when the pass removes it.
        assert running(names[1])
        removed = await sweep_workspaces(engine, claude.root, swept(claude, docker, scope))
        jobs = [(await read(engine, job_id))[0] for job_id in (cancelled, overdue)]
        return jobs, names, tool, removed

    (cancelled, overdue), names, tool, removed = claude.run(body)

    assert cancelled.status is JobStatus.CANCELLED
    assert overdue.status is JobStatus.FAILED and overdue.error == DEADLINE_ERROR
    assert not any(map(exists, names))
    assert exists(tool)
    # Their containers gone, their workspaces went too.
    assert removed == 2
    assert not claude.workspace(cancelled.id).exists()
    assert not claude.workspace(overdue.id).exists()


def test_the_sweep_removes_a_running_jobs_older_containers_and_keeps_the_current_one(
    claude: Claude, scope: str, sweep_made: Make
) -> None:
    async def body(engine: AsyncEngine, docker: Docker) -> tuple[dict[str, str], int]:
        job_id = await submit(engine, spec())
        first = await claim(engine)
        async with engine.begin() as conn:
            await expire_lease(conn, job_id)
        second = await claim(engine, "w2")
        names = {
            "older": sweep_made(job_id, first.lease_epoch),
            "unreadable": sweep_made(job_id, "x"),
            "current": sweep_made(job_id, second.lease_epoch),
        }
        workspace_of(claude, job_id)
        return names, await sweep_workspaces(engine, claude.root, swept(claude, docker, scope))

    names, removed = claude.run(body)

    assert not exists(names["older"])
    assert not exists(names["unreadable"])
    assert exists(names["current"])
    assert removed == 0


def test_the_sweep_leaves_the_container_and_workspace_of_a_job_this_database_does_not_know(
    claude: Claude, scope: str, sweep_made: Make
) -> None:
    """Another stack's job on the same daemon, or one from before a database reset."""
    unknown = uuid.uuid4()

    async def body(engine: AsyncEngine, docker: Docker) -> tuple[list[str], int]:
        names = [sweep_made(unknown, 1), sweep_made(str(unknown).upper(), 1)]
        workspace_of(claude, unknown)
        return names, await sweep_workspaces(engine, claude.root, swept(claude, docker, scope))

    names, removed = claude.run(body)

    assert all(map(exists, names))
    assert claude.workspace(unknown).is_dir()
    assert removed == 0


def test_a_workspace_whose_container_could_not_be_swept_is_kept(
    claude: Claude, scope: str, sweep_made: Make
) -> None:
    async def body(
        engine: AsyncEngine, docker: Docker
    ) -> tuple[dict[str, str], dict[str, uuid.UUID]]:
        jobs = {"stuck": await submit(engine, spec()), "gone": await submit(engine, spec())}
        async with engine.begin() as conn:
            for job_id in jobs.values():
                await cancel_job(conn, job_id)
        names = {key: sweep_made(job_id, 0) for key, job_id in jobs.items()}
        for job_id in jobs.values():
            workspace_of(claude, job_id)
        client = RemoveFailsFor(docker, scope, {names["stuck"]})
        await sweep_workspaces(engine, claude.root, claude.runner(client))
        return names, jobs

    names, jobs = claude.run(body)

    assert exists(names["stuck"])
    assert claude.workspace(jobs["stuck"]).is_dir()
    assert not exists(names["gone"])
    assert not claude.workspace(jobs["gone"]).exists()


def test_a_container_list_that_fails_skips_the_workspace_sweep(
    claude: Claude, scope: str, caplog: pytest.LogCaptureFixture
) -> None:
    unknown = uuid.uuid4()

    async def body(engine: AsyncEngine, docker: Docker) -> tuple[uuid.UUID, int]:
        job_id = await submit(engine, spec())
        async with engine.begin() as conn:
            await cancel_job(conn, job_id)
        workspace_of(claude, job_id)
        workspace_of(claude, unknown)
        client = ListFailsFor(docker, scope)
        return job_id, await sweep_workspaces(engine, claude.root, claude.runner(client))

    job_id, removed = claude.run(body)

    assert removed == 0
    assert claude.workspace(job_id).is_dir()
    assert claude.workspace(unknown).is_dir()
    assert any(r.getMessage().startswith("container sweep failed") for r in caplog.records)


def test_the_sweep_removes_a_container_the_worker_could_not_then_the_workspace(
    claude: Claude, scope: str
) -> None:
    async def body(engine: AsyncEngine, docker: Docker) -> tuple[Job, str, bool]:
        job_id = await submit(engine, spec())
        job = await claim(engine)
        runner = claude.runner(RemoveFails(Scoped(docker, scope)))
        await run_claude_code_job(engine, runner, job, claude.settings())
        kept = claude.workspace(job_id).is_dir()
        await sweep_workspaces(engine, claude.root, swept(claude, docker, scope))
        return (await read(engine, job_id))[0], container_name(job.id, job.lease_epoch), kept

    job, name, kept = claude.run(body)

    assert job.status is JobStatus.SUCCEEDED, job.error
    assert kept
    assert not exists(name)
    assert not claude.workspace(job.id).exists()


# A worker without the kind


def test_a_worker_without_the_kind_keeps_a_final_claude_code_jobs_workspace(
    stack: Stack,
) -> None:
    """It cannot see the job's containers: workers of the kind sweep that workspace."""
    root = stack.workspace_root

    async def body(engine: AsyncEngine, _: AnthropicProvider) -> tuple[dict[str, Path], int]:
        coding = await submit(engine, spec())
        async with engine.begin() as conn:
            agent = await stack.create(conn, {"prompt": "an agent job"})
            await cancel_job(conn, coding)
            await cancel_job(conn, agent.id)
        paths = {
            "coding": prepare_workspace(root, coding, {}),
            "agent": prepare_workspace(root, agent.id, {}),
            "unknown": prepare_workspace(root, uuid.uuid4(), {}),
        }
        return paths, await sweep_workspaces(engine, root)

    paths, removed = stack.run(body)

    assert paths["coding"].is_dir()
    assert not paths["agent"].exists()
    assert not paths["unknown"].exists()
    assert removed == 2


# The container's own deadline


def test_a_container_whose_worker_is_gone_ends_at_the_jobs_deadline(claude: Claude) -> None:
    """Nothing removes it: `timeout`, its PID 1, ends it. That this holds when the
    real coding agent stops every `timeout` it sees: test_claude_code_image."""
    left = 3.0

    async def time_left(engine: AsyncEngine, deadline: datetime) -> float:
        return left

    async def body(engine: AsyncEngine, docker: Docker) -> tuple[str, str]:
        job_id = await submit(engine, spec(sleep=120))
        job = await claim(engine)
        runner = claude.runner(docker, kind=NeverRemoves)
        dying = asyncio.create_task(
            run_claude_code_job(engine, runner, job, claude.settings(), time_left=time_left)
        )
        await until(lambda: bool(claude.session_files(job_id)))
        # The worker is gone. Its container is not.
        dying.cancel()
        await asyncio.gather(dying, return_exceptions=True)
        return container_name(job.id, job.lease_epoch), guard_name(job.id, job.lease_epoch)

    name, guard = claude.run(body)
    try:
        give_up = time.monotonic() + 30
        while running(name) and time.monotonic() < give_up:
            time.sleep(0.2)
        state = json.loads(docker_cli("inspect", "--format", "{{json .State}}", name))
        ran = docker_spans(name)["ran"]

        assert not state["Running"], state
        # The time to the deadline plus the margin, in whole seconds, by Docker's clock.
        bound = math.ceil(left + KILL_MARGIN)
        assert ran is not None and bound - 1 < ran < bound + 3, (ran, state)
        assert state["ExitCode"] != 0, state
    finally:
        # Nothing removed its guard either: the next claim or the sweep would.
        docker_cli("rm", "--force", name, guard)
