"""`claude_code` jobs against the real Docker daemon, with a stub in place of the coding agent.

Needs the stack's Postgres and Docker. The stub's image is built once per
session from tests/claude_stub. As in test_sandbox, the job workspaces are a
directory under the test's temporary directory, bound to a named volume. The
stub reads what to do from `stub.json`, which a job seeds through its files.
"""

import asyncio
import json
import os
import subprocess
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.config import (
    CLAUDE_CODE_MEMORY_MIB,
    CLAUDE_CODE_STOP_SECONDS,
    MODEL_PROXY_PORT,
    STOP_MARGIN_SECONDS,
    ClaudeCodeConfig,
    ProviderConfig,
    SandboxConfig,
)
from runtime.provider.messages import AnthropicProvider
from runtime.sandbox.docker import Docker, SandboxError
from runtime.sandbox.runner import EPOCH_LABEL, JOB_LABEL, LABEL, MIB
from runtime.store.clock import seconds_until
from runtime.store.jobs import DEADLINE_ERROR, Job, cancel_job, claim_job, create_job, get_job
from runtime.store.kinds import JobKind
from runtime.store.status import FINAL_STATUSES, JobStatus
from runtime.store.steps import Step, StepKind, read_steps
from runtime.tools.base import ToolRegistry
from runtime.worker.agent import AgentSettings
from runtime.worker.claude_code import (
    CONTINUE,
    ClaudeCode,
    ModelPath,
    guard_name,
    model_path,
    run_claude_code_job,
)
from runtime.worker.loop import work
from runtime.worker.model_proxy import ModelProxy

from .conftest import REPO_ROOT, Stack, database_now, expire_lease
from .test_sandbox import SOCKET, docker_cli, our_containers, running
from .test_sandbox import workspace_volume as workspace_volume

STUB = "agent-runtime-claude-stub:test"
TASK = "Build it."
SESSIONS = Path(".home/.claude/projects/-workspace")
GUARD_IMAGE = os.environ.get("GUARD_IMAGE", "agent-runtime-guard:dev")
# The model proxy's upstream. The stub makes no model call.
UNCALLED = ProviderConfig(api_key="not-a-key", base_url=None, model="stub-model", max_tokens=1)
# The worker's ports in the stand-in: the one the path opens, and one more.
OTHER_PORT = MODEL_PROXY_PORT + 1
LISTEN = (
    "import socket, threading\n"
    "def serve(port):\n"
    "    server = socket.create_server(('0.0.0.0', port))\n"
    "    while True:\n"
    "        conn, _ = server.accept()\n"
    "        conn.sendall(b'worker port %d\\n' % port)\n"
    "        conn.close()\n"
    "for port in PORTS:\n"
    "    threading.Thread(target=serve, args=(port,), daemon=True).start()\n"
    "print('listening', flush=True)\n"
    "threading.Event().wait()\n"
)


@pytest.fixture(scope="session")
def stub_image() -> Iterator[str]:
    docker_cli("build", "--quiet", "--tag", STUB, str(REPO_ROOT / "tests" / "claude_stub"))
    try:
        yield STUB
    finally:
        docker_cli("image", "rm", "--force", STUB)


def compose_service(name: str) -> dict[str, Any]:
    """A service of docker-compose.yml as Compose merges it."""
    env = {**os.environ, "DOCKER_GID": os.environ.get("DOCKER_GID", "999")}
    merged = subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "config", "--format", "json"],  # noqa: S607
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    service: dict[str, Any] = json.loads(merged.stdout)["services"][name]
    return service


@pytest.fixture(scope="session")
def model_worker() -> Iterator[str]:
    """A stand-in for a worker of the kind: the stack's image on the stack's networks, as
    compose attaches the worker, listening on the model port and one more.

    Returns its host name, which Docker sets to its id.
    """
    worker = compose_service("worker")
    networks = [f"agent-runtime_{name}" for name in worker["networks"]]
    name = f"test-model-worker-{uuid.uuid4().hex[:12]}"
    docker_cli(
        "run", "--detach", "--name", name, "--network", networks[0], "--read-only",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
        "--env", f"PORTS={MODEL_PROXY_PORT},{OTHER_PORT}", worker["image"],
        "python", "-I", "-c", "import os; PORTS = map(int, os.environ['PORTS'].split(','))\n"
        + LISTEN,
    )  # fmt: skip
    try:
        for network in networks[1:]:
            docker_cli("network", "connect", network, name)
        deadline = time.monotonic() + 30
        while "listening" not in docker_cli("logs", name):
            assert time.monotonic() < deadline, "the stand-in worker does not listen"
            time.sleep(0.1)
        yield docker_cli("inspect", "--format", "{{.Config.Hostname}}", name).strip()
    finally:
        docker_cli("rm", "--force", name)


def worker_networks() -> tuple[str, tuple[str, ...]]:
    """The stack worker's models network, and the networks its deny list is made of."""
    env = {key: str(value) for key, value in compose_service("worker")["environment"].items()}
    sandbox = SandboxConfig.from_env(env)
    assert sandbox is not None
    return env["MODEL_PROXY_NETWORK"], sandbox.denied_networks


@pytest.fixture(scope="session")
def worker_path(model_worker: str) -> ModelPath:
    """The stand-in's path, read as a worker of the kind reads its own at its start."""
    network, denied = worker_networks()

    async def read() -> ModelPath:
        docker = Docker(SOCKET)
        try:
            return await model_path(
                docker,
                guard_image=GUARD_IMAGE,
                network=network,
                port=MODEL_PROXY_PORT,
                hostname=model_worker,
                denied_networks=denied,
            )
        finally:
            await docker.aclose()

    return asyncio.run(read())


class NeverRemoves(ClaudeCode):
    """The runner of a worker that is gone: nothing removes its own container."""

    async def _remove(self, name: str) -> bool:
        return True


class ListFails:
    """A Docker client whose list of containers cannot be read."""

    def __init__(self, docker: Docker) -> None:
        self.docker = docker

    async def containers(self, labels: dict[str, str]) -> list[dict[str, Any]]:
        raise SandboxError("Docker could not be reached: the list")

    def __getattr__(self, name: str) -> Any:
        return getattr(self.docker, name)


@dataclass
class Claude:
    """What a test needs for `claude_code` jobs: the stack, the volume, the stub and the path."""

    stack: Stack
    root: Path
    volume: str
    worker_path: ModelPath

    def runner(
        self,
        docker: Any,
        *,
        kind: type[ClaudeCode] = ClaudeCode,
        image: str = STUB,
        memory_mib: int = CLAUDE_CODE_MEMORY_MIB,
        **limits: Any,
    ) -> ClaudeCode:
        config = ClaudeCodeConfig(image=image, memory=memory_mib * MIB, **limits)
        user = f"{os.getuid()}:{os.getgid()}"
        return kind(
            docker,
            config,
            volume=self.volume,
            user=user,
            path=self.worker_path,
            proxy=ModelProxy(UNCALLED),
        )

    def settings(self, **changes: Any) -> AgentSettings:
        return self.stack.settings("stub-model", **changes)

    def workspace(self, job_id: uuid.UUID) -> Path:
        return self.root / str(job_id)

    def starts(self, job_id: uuid.UUID) -> list[dict[str, Any]]:
        log = self.workspace(job_id) / "stub-starts.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def session_files(self, job_id: uuid.UUID) -> list[Path]:
        return sorted((self.workspace(job_id) / SESSIONS).glob("*.jsonl"))

    def switch(self, job_id: uuid.UUID, **switches: Any) -> None:
        (self.workspace(job_id) / "stub.json").write_text(json.dumps(switches))

    def run[T](self, body: Callable[[AsyncEngine, Docker], Awaitable[T]]) -> T:
        return self.stack.run(lambda engine, provider: with_docker(body, engine))


async def with_docker[T](
    body: Callable[[AsyncEngine, Docker], Awaitable[T]], engine: AsyncEngine
) -> T:
    docker = Docker(SOCKET)
    try:
        return await body(engine, docker)
    finally:
        await docker.aclose()


@pytest.fixture
def claude(
    stack: Stack, workspace_volume: tuple[Path, str], stub_image: str, worker_path: ModelPath
) -> Claude:
    assert stack.workspace_root == workspace_volume[0]
    return Claude(stack, *workspace_volume, worker_path)


def spec(**switches: Any) -> dict[str, Any]:
    files = {"stub.json": json.dumps(switches)} if switches else {}
    return {"prompt": TASK, "files": files}


async def submit(engine: AsyncEngine, job_spec: dict[str, Any], seconds: float = 3600) -> uuid.UUID:
    async with engine.begin() as conn:
        deadline = await database_now(conn) + timedelta(seconds=seconds)
        job = await create_job(
            conn, spec=job_spec, token_budget=1000, deadline=deadline, kind=JobKind.CLAUDE_CODE
        )
    return job.id


async def claim(engine: AsyncEngine, worker: str = "w1") -> Job:
    async with engine.begin() as conn:
        job = await claim_job(conn, worker_id=worker, kinds=(JobKind.CLAUDE_CODE,))
    assert job is not None
    return job


async def read(engine: AsyncEngine, job_id: uuid.UUID) -> tuple[Job, list[Step]]:
    async with engine.begin() as conn:
        job = await get_job(conn, job_id)
        steps = await read_steps(conn, job_id)
    assert job is not None
    return job, steps


async def until(check: Callable[[], bool], seconds: float = 30.0) -> None:
    async with asyncio.timeout(seconds):
        while not check():  # noqa: ASYNC110 - Docker and the files have no event to wait on
            await asyncio.sleep(0.05)


async def until_final(engine: AsyncEngine, job_id: uuid.UUID, seconds: float = 60.0) -> None:
    async with asyncio.timeout(seconds):
        while (await read(engine, job_id))[0].status not in FINAL_STATUSES:  # noqa: ASYNC110
            await asyncio.sleep(0.1)


def of(steps: list[Step], kind: StepKind) -> list[dict[str, Any]]:
    return [step.payload for step in steps if step.kind is kind]


def started_by(result: str) -> dict[str, Any]:
    """The stub's start, as its result text gives it."""
    start: dict[str, Any] = json.loads(result)
    return start


def exists(container: str) -> bool:
    return bool(docker_cli("ps", "--all", "--quiet", "--filter", f"name=^{container}$").strip())


def own_container(job: Job) -> str:
    return f"agent-runtime-claude-code-{job.id}-{job.lease_epoch}"


def labelled(job_id: uuid.UUID, epoch: int) -> str:
    """A container with the job's labels and `epoch`, made by the test and never started."""
    name = f"test-claude-code-{uuid.uuid4().hex}"
    docker_cli(
        "create", "--name", name,
        "--label", f"{LABEL}=1", "--label", f"{JOB_LABEL}={job_id}",
        "--label", f"{EPOCH_LABEL}={epoch}",
        STUB, "true",
    )  # fmt: skip
    return name


@pytest.fixture
def made() -> Iterator[list[str]]:
    """Names of containers a test makes itself, removed afterwards."""
    names: list[str] = []
    yield names
    for name in names:
        docker_cli("rm", "--force", name)


def one_job(
    claude: Claude,
    job_spec: dict[str, Any],
    *,
    image: str = STUB,
    memory_mib: int = CLAUDE_CODE_MEMORY_MIB,
    seconds: float = 3600,
    time_left: Callable[[AsyncEngine, datetime], Awaitable[float]] | None = None,
) -> tuple[Job, list[Step]]:
    """Submit one job, claim it and run it to its end."""

    async def body(engine: AsyncEngine, docker: Docker) -> tuple[Job, list[Step]]:
        job_id = await submit(engine, job_spec, seconds)
        job = await claim(engine)
        runner = claude.runner(docker, image=image, memory_mib=memory_mib)
        await run_claude_code_job(
            engine, runner, job, claude.settings(), time_left=time_left or seconds_until
        )
        return await read(engine, job_id)

    return claude.run(body)


# The job runs in its container


def test_a_claude_code_job_runs_in_one_container_that_is_gone_at_its_end(
    claude: Claude,
) -> None:
    async def body(engine: AsyncEngine, provider: AnthropicProvider) -> tuple[Job, list[Step]]:
        docker = Docker(SOCKET)
        job_id = await submit(engine, spec())
        stop = asyncio.Event()
        # The worker's loop, as a worker that claims only this kind runs it.
        loop = asyncio.create_task(
            work(
                engine,
                provider=provider,
                tools=ToolRegistry(),
                settings=claude.settings(),
                worker_id="w1",
                poll_interval=0.05,
                stop=stop,
                kinds=(JobKind.CLAUDE_CODE,),
                claude_code=claude.runner(docker),
            )
        )
        try:
            await until_final(engine, job_id)
        finally:
            stop.set()
            await loop
            await docker.aclose()
        return await read(engine, job_id)

    job, steps = claude.stack.run(body)

    assert job.status is JobStatus.SUCCEEDED, job.error
    assert [step.kind for step in steps] == [StepKind.CONTAINER_STARTED, StepKind.CONTAINER_ENDED]
    (started,) = of(steps, StepKind.CONTAINER_STARTED)
    (ended,) = of(steps, StepKind.CONTAINER_ENDED)
    assert started["image"] == STUB and started["resume"] is False
    result = ended.pop("result")
    assert ended == {
        "container": started["container"],
        "ended": "finished",
        "exit_code": 0,
        "oom_killed": False,
        "is_error": False,
        "lines_skipped": 0,
    }
    start = started_by(result)
    assert start["prompt"] == TASK
    assert start["flags"]["--model"] == "stub-model"
    assert start["flags"]["--session-id"] == started["session_id"]
    assert our_containers(claude.volume) == []
    assert not claude.workspace(job.id).exists()


def test_a_create_that_fails_leaves_the_session_id_in_the_log(claude: Claude) -> None:
    job, steps = one_job(claude, spec(), image="agent-runtime-claude-stub:not-there")

    assert job.status is JobStatus.FAILED
    # Docker's message, which names the image, goes to the worker's log only.
    assert job.error == "Docker refused the job's container (status 404)"
    assert [step.kind for step in steps] == [
        StepKind.CONTAINER_STARTED,
        StepKind.CONTAINER_ENDED,
        StepKind.ERROR,
    ]
    (started,) = of(steps, StepKind.CONTAINER_STARTED)
    assert uuid.UUID(started["session_id"]).version == 4
    assert of(steps, StepKind.CONTAINER_ENDED)[0]["ended"] == "docker"


def test_the_prompt_reaches_the_coding_agent_on_stdin_also_when_it_looks_like_a_flag(
    claude: Claude,
) -> None:
    job, steps = one_job(claude, {"prompt": "--help, then build it"})

    assert job.status is JobStatus.SUCCEEDED, job.error
    start = started_by(of(steps, StepKind.CONTAINER_ENDED)[0]["result"])
    assert start["prompt"] == "--help, then build it"
    assert "--help, then build it" not in json.dumps(start["flags"])


# Stop, and the session across claims


def released(
    claude: Claude, job_id: uuid.UUID, ready: Callable[[], bool]
) -> Callable[[AsyncEngine, Docker], Awaitable[float]]:
    """A claim that is stopped once `ready` is true. Returns the seconds the release took."""

    async def body(engine: AsyncEngine, docker: Docker) -> float:
        job = await claim(engine)
        stop = asyncio.Event()
        task = asyncio.create_task(
            run_claude_code_job(engine, claude.runner(docker), job, claude.settings(), stop=stop)
        )
        await until(ready)
        stop.set()
        stopped = time.monotonic()
        assert await task is JobStatus.QUEUED
        return time.monotonic() - stopped

    return body


def next_claim(
    claude: Claude, job_id: uuid.UUID
) -> Callable[[AsyncEngine, Docker], Awaitable[tuple[Job, list[Step]]]]:
    """The next claim of a released job, run to its end."""

    async def body(engine: AsyncEngine, docker: Docker) -> tuple[Job, list[Step]]:
        job = await claim(engine, "w2")
        await run_claude_code_job(engine, claude.runner(docker), job, claude.settings())
        return await read(engine, job_id)

    return body


def test_a_stopped_job_is_released_and_its_next_claim_resumes_the_session(
    claude: Claude,
) -> None:
    job_id = claude.run(lambda engine, docker: submit(engine, spec(sleep=120)))

    took = claude.run(released(claude, job_id, lambda: bool(claude.session_files(job_id))))

    # The container goes with the stop; the coding agent is not waited for.
    assert took < CLAUDE_CODE_STOP_SECONDS + STOP_MARGIN_SECONDS
    assert our_containers(claude.volume) == []
    claude.switch(job_id)
    job, steps = claude.run(next_claim(claude, job_id))

    assert job.status is JobStatus.SUCCEEDED, job.error
    first_start, second_start = of(steps, StepKind.CONTAINER_STARTED)
    first_end, second_end = of(steps, StepKind.CONTAINER_ENDED)
    assert first_end["ended"] == "stopped"
    assert (first_start["resume"], second_start["resume"]) == (False, True)
    assert first_start["session_id"] == second_start["session_id"]
    start = started_by(second_end["result"])
    assert start["flags"]["--resume"] == first_start["session_id"]
    assert start["prompt"] == CONTINUE


def test_a_kill_before_the_session_file_sends_the_task_again(claude: Claude) -> None:
    job_id = claude.run(lambda engine, docker: submit(engine, spec(before_session=120)))

    claude.run(released(claude, job_id, lambda: bool(claude.starts(job_id))))

    assert claude.session_files(job_id) == []
    claude.switch(job_id)
    job, steps = claude.run(next_claim(claude, job_id))

    assert job.status is JobStatus.SUCCEEDED, job.error
    first_start, second_start = of(steps, StepKind.CONTAINER_STARTED)
    assert second_start["resume"] is False
    assert second_start["session_id"] == first_start["session_id"]
    start = started_by(of(steps, StepKind.CONTAINER_ENDED)[-1]["result"])
    assert start["flags"]["--session-id"] == first_start["session_id"]
    assert start["prompt"] == TASK


def test_a_stop_ends_the_coding_agents_child_too(claude: Claude) -> None:
    job_id = claude.run(
        lambda engine, docker: submit(engine, spec(child_after=3, child_file="child.txt"))
    )
    # The child starts right after the session file is written.
    claude.run(released(claude, job_id, lambda: bool(claude.session_files(job_id))))

    time.sleep(5)
    assert not (claude.workspace(job_id) / "child.txt").exists()


# Takeover


def test_a_takeover_removes_the_container_its_dead_worker_left(claude: Claude) -> None:
    async def body(engine: AsyncEngine, docker: Docker) -> tuple[Job, list[Step], str, str]:
        job_id = await submit(engine, spec(sleep=120))
        first = await claim(engine)
        name, guard = own_container(first), guard_name(first.id, first.lease_epoch)
        dying = asyncio.create_task(
            run_claude_code_job(
                engine, claude.runner(docker, kind=NeverRemoves), first, claude.settings()
            )
        )
        await until(lambda: bool(claude.session_files(job_id)))
        # The worker is gone. Its container is not.
        dying.cancel()
        await asyncio.gather(dying, return_exceptions=True)
        assert await asyncio.to_thread(running, name)

        claude.switch(job_id)
        async with engine.begin() as conn:
            await expire_lease(conn, job_id)
        second = await claim(engine, "w2")
        assert second.lease_epoch == first.lease_epoch + 1
        await run_claude_code_job(engine, claude.runner(docker), second, claude.settings())
        job, steps = await read(engine, job_id)
        return job, steps, name, guard

    job, steps, name, guard = claude.run(body)

    assert job.status is JobStatus.SUCCEEDED, job.error
    assert not exists(name)
    # Its guard too: it has no workspace mount, so our_containers does not see it.
    assert not exists(guard)
    assert our_containers(claude.volume) == []
    assert [start["resume"] for start in of(steps, StepKind.CONTAINER_STARTED)] == [False, True]


def test_a_container_of_the_claims_own_epoch_is_left_alone(claude: Claude, made: list[str]) -> None:
    async def body(engine: AsyncEngine, docker: Docker) -> Job:
        job_id = await submit(engine, spec())
        job = await claim(engine)
        made.append(labelled(job_id, job.lease_epoch))
        await run_claude_code_job(engine, claude.runner(docker), job, claude.settings())
        return (await read(engine, job_id))[0]

    job = claude.run(body)

    assert job.status is JobStatus.SUCCEEDED, job.error
    assert exists(made[0])


def test_a_lost_lease_removes_this_workers_container_and_no_other(
    claude: Claude, made: list[str]
) -> None:
    async def body(engine: AsyncEngine, docker: Docker) -> tuple[JobStatus | None, list[Step], str]:
        job_id = await submit(engine, spec(sleep=120))
        first = await claim(engine)
        task = asyncio.create_task(
            run_claude_code_job(
                engine,
                claude.runner(docker),
                first,
                claude.settings(lease=5.0, heartbeat=0.5),
            )
        )
        await until(lambda: bool(claude.session_files(job_id)))
        # Another worker takes the job over and starts its own container.
        async with engine.begin() as conn:
            await expire_lease(conn, job_id)
        second = await claim(engine, "w2")
        made.append(labelled(job_id, second.lease_epoch))
        async with asyncio.timeout(15):
            status = await task
        return status, (await read(engine, job_id))[1], own_container(first)

    status, steps, own = claude.run(body)

    assert status is None
    assert not exists(own)
    assert exists(made[0])
    assert [step.kind for step in steps] == [StepKind.CONTAINER_STARTED]


# Cancel and deadline


def test_a_cancel_removes_the_container(claude: Claude) -> None:
    async def body(engine: AsyncEngine, docker: Docker) -> tuple[Job, list[Step]]:
        job_id = await submit(engine, spec(sleep=120))
        job = await claim(engine)
        task = asyncio.create_task(
            run_claude_code_job(engine, claude.runner(docker), job, claude.settings())
        )
        await until(lambda: bool(claude.session_files(job_id)))
        async with engine.begin() as conn:
            await cancel_job(conn, job_id)
        async with asyncio.timeout(15):
            assert await task is JobStatus.CANCELLED
        return await read(engine, job_id)

    job, steps = claude.run(body)

    assert job.status is JobStatus.CANCELLED
    assert our_containers(claude.volume) == []
    assert of(steps, StepKind.CONTAINER_ENDED)[0]["ended"] == "cancelled"


def test_the_deadline_removes_the_container(claude: Claude) -> None:
    started = time.monotonic()
    job, steps = one_job(claude, spec(sleep=120), seconds=8)

    # Removed by the worker at the deadline: the timeout in the container
    # would only end it, two seconds later, and leave it listed.
    assert time.monotonic() - started < 8 + 15
    assert job.status is JobStatus.FAILED and job.error == DEADLINE_ERROR
    assert our_containers(claude.volume) == []
    assert of(steps, StepKind.CONTAINER_ENDED)[0]["ended"] == "deadline"


def test_a_start_with_no_time_left_makes_no_container(claude: Claude) -> None:
    async def none_left(engine: AsyncEngine, deadline: datetime) -> float:
        return 0.0

    job, steps = one_job(claude, spec(), time_left=none_left)

    assert job.status is JobStatus.FAILED and job.error == DEADLINE_ERROR
    assert [step.kind for step in steps] == [StepKind.CONTAINER_STARTED, StepKind.ERROR]
    assert our_containers(claude.volume) == []


# The outcome


@pytest.mark.parametrize(
    ("switches", "error"),
    [
        ({"exit": 1}, "the coding agent ended with exit status 1"),
        # stderr reaches the worker as stderr, past the shells before the agent.
        (
            {"exit": 1, "stderr": "said on stderr"},
            "the coding agent ended with exit status 1: said on stderr",
        ),
        ({"is_error": True}, "the stub reports an error"),
        ({"no_result": True}, "the coding agent ended without a result (exit status 0)"),
        (
            {"result_size": 1_100_000},
            "the coding agent ended without a result (exit status 0); 1 lines over 1 MiB skipped",
        ),
    ],
)
def test_only_exit_0_with_a_result_that_is_not_an_error_succeeds(
    claude: Claude, switches: dict[str, Any], error: str
) -> None:
    job, _ = one_job(claude, spec(**switches))

    assert job.status is JobStatus.FAILED
    assert job.error is not None and job.error.startswith(error)


def test_a_result_of_100_kib_is_read_and_kept_cut(claude: Claude) -> None:
    job, steps = one_job(claude, spec(result_size=100 * 1024))

    assert job.status is JobStatus.SUCCEEDED, job.error
    result = of(steps, StepKind.CONTAINER_ENDED)[0]["result"]
    assert len(result) == 1000 and result.endswith(" [cut]")


def test_a_container_out_of_memory_reads_as_such(claude: Claude) -> None:
    job, steps = one_job(claude, spec(allocate_mib=512), memory_mib=64)

    # Bound first: a failure shows how the container ended.
    ended = of(steps, StepKind.CONTAINER_ENDED)[0]
    exit_code, oom_killed = ended["exit_code"], ended["oom_killed"]
    # Docker can miss the kill: the reason then names the exit status.
    reason = (
        "the coding agent's container ran out of memory"
        if oom_killed
        else "the coding agent ended without a result (exit status 137)"
    )
    assert exit_code == 137, (exit_code, oom_killed)
    assert job.status is JobStatus.FAILED, (exit_code, oom_killed)
    assert job.error == reason, (exit_code, oom_killed)


def test_a_docker_daemon_that_fails_leaves_the_job_for_the_next_claim(claude: Claude) -> None:
    async def body(engine: AsyncEngine, docker: Docker) -> tuple[JobStatus | None, Job, list[Step]]:
        job_id = await submit(engine, spec())
        job = await claim(engine)
        # Made by an earlier claim. This one fails before it would make it:
        # older claims' containers are removed first.
        claude.workspace(job_id).mkdir(parents=True)
        status = await run_claude_code_job(
            engine, claude.runner(ListFails(docker)), job, claude.settings()
        )
        return status, *(await read(engine, job_id))

    status, job, steps = claude.run(body)

    assert status is None
    assert job.status is JobStatus.RUNNING
    assert steps == []
    assert claude.workspace(job.id).is_dir()
