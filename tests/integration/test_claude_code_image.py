"""The coding agent's real image, run through the runner's own container body and command.

No key and no network, except in the measurement: the command line ends
"Not logged in" right after its start, which is far enough for the prompt on
stdin, the session file, its refusals, its flags and its processes. A hook
in `.home/.claude/settings.json` holds it alive: hooks run before the login
check, and it waits for them. Each test with a hook first asserts the hook's
start marker, so that it cannot pass on a hook that never ran.

The image is CLAUDE_CODE_TEST_IMAGE, which CI builds before the tests. The
fixture builds it when the tag is absent, and removes only a tag it built.
Workspaces are on the test's volume, as in test_claude_code_job.
"""

import asyncio
import json
import math
import os
import subprocess
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from runtime.config import ClaudeCodeConfig
from runtime.sandbox.docker import Docker, DockerError
from runtime.sandbox.output import Frames
from runtime.sandbox.runner import KILL_MARGIN
from runtime.worker.claude_code import (
    CONTINUE,
    HOME,
    SESSIONS,
    ClaudeCode,
    command,
    container_name,
    prepare_start,
)
from runtime.worker.workspace import prepare_workspace

from .conftest import REPO_ROOT
from .test_claude_code_job import stub_image as stub_image
from .test_sandbox import SOCKET, docker_cli
from .test_sandbox import workspace_volume as workspace_volume

IMAGE = os.environ.get("CLAUDE_CODE_TEST_IMAGE", "agent-runtime-claude-code:test")
# The download is about 185 MB.
BUILD_SECONDS = 900
MODEL = "claude-code-test"
# What the command line says without a key (2.1.332).
NOT_LOGGED_IN = "Not logged in"
TOOLS = ["Bash", "Edit", "Glob", "Grep", "Read", "Write"]


@pytest.fixture(scope="session")
def real_image() -> Iterator[str]:
    inspect = ["docker", "image", "inspect", IMAGE]
    build = ["docker", "build", "--quiet", "--tag", IMAGE, str(REPO_ROOT / "images/claude-code")]
    # The docker CLI from PATH, as in the other tests; the tag from the environment.
    present = subprocess.run(inspect, capture_output=True, check=False, timeout=60).returncode == 0  # noqa: S603
    if not present:
        subprocess.run(build, capture_output=True, check=True, timeout=BUILD_SECONDS)  # noqa: S603
    try:
        yield IMAGE
    finally:
        if not present:
            docker_cli("image", "rm", "--force", IMAGE)


@dataclass
class Ran:
    """What one container printed, and how it ended."""

    # None: removed by the test before it ended, or still running at the bound.
    exit_code: int | None
    # From the start to the end of its output. Infinite: still running at the bound.
    seconds: float
    stdout: bytes
    stderr: str

    @property
    def events(self) -> list[dict[str, Any]]:
        found = []
        for line in self.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                found.append(event)
        return found

    @property
    def init(self) -> dict[str, Any]:
        (init,) = [
            e for e in self.events if (e.get("type"), e.get("subtype")) == ("system", "init")
        ]
        return init

    @property
    def result(self) -> dict[str, Any] | None:
        results = [event for event in self.events if event.get("type") == "result"]
        return results[-1] if results else None

    def tool_results(self) -> list[dict[str, Any]]:
        return [
            block
            for event in self.events
            if event.get("type") == "user"
            for block in event.get("message", {}).get("content", [])
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]


async def run_container(
    docker: Docker,
    name: str,
    body: dict[str, Any],
    *,
    within: float = 60.0,
    during: Callable[[], Awaitable[None]] | None = None,
) -> Ran:
    """Create, attach and start the container as the runner does, and read it to its end.

    `during` runs beside it. Past `within` seconds the container counts as
    still running. It is removed at the end, whatever happened.
    """
    frames, stdout, stderr = Frames(), bytearray(), bytearray()
    await docker.create(name, body)
    try:
        async with docker.attach(name) as stream:
            await docker.start(name)
            started = time.monotonic()
            beside = asyncio.ensure_future(during()) if during else None
            seconds = math.inf
            try:
                async with asyncio.timeout(within):
                    async for chunk in stream:
                        for kind, data in frames.split(chunk):
                            (stdout if kind == 1 else stderr).extend(data)
                seconds = time.monotonic() - started
            except TimeoutError:
                pass
            if beside is not None:
                await beside
        exit_code = None
        if seconds < math.inf:
            try:
                exit_code = await docker.wait(name)
            except DockerError:
                # Removed by the test.
                exit_code = None
        return Ran(exit_code, seconds, bytes(stdout), bytes(stderr).decode("utf-8", "replace"))
    finally:
        await docker.remove(name)


def on_docker[T](body: Callable[[Docker], Awaitable[T]]) -> T:
    async def go() -> T:
        docker = Docker(SOCKET)
        try:
            return await body(docker)
        finally:
            await docker.aclose()

    return asyncio.run(go())


async def until_file(path: Path, seconds: float = 30.0) -> None:
    async with asyncio.timeout(seconds):
        while not await asyncio.to_thread(path.exists):  # noqa: ASYNC110 - no event to wait on
            await asyncio.sleep(0.05)


@dataclass
class Real:
    """Workspaces on the test's volume, and a runner of the real image or the stub."""

    root: Path
    volume: str
    image: str
    epochs: dict[uuid.UUID, int] = field(default_factory=dict)

    def runner(self, docker: Docker, image: str | None = None, **limits: Any) -> ClaudeCode:
        config = ClaudeCodeConfig(image=image or self.image, **limits)
        return ClaudeCode(docker, config, volume=self.volume, user=f"{os.getuid()}:{os.getgid()}")

    def workspace(self, files: dict[str, str] | None = None) -> uuid.UUID:
        job_id = uuid.uuid4()
        prepare_workspace(self.root, job_id, files or {})
        return job_id

    def path(self, job_id: uuid.UUID) -> Path:
        return self.root / str(job_id)

    def hook(self, job_id: uuid.UUID, script: str) -> None:
        """A SessionStart hook, written as the worker's uid: the API refuses `.home` in seeds."""
        settings = self.path(job_id) / HOME / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True)
        hooks = [{"type": "command", "command": script, "timeout": 120}]
        settings.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": hooks}]}}))

    def session_files(self, job_id: uuid.UUID) -> list[Path]:
        return sorted(self.path(job_id).joinpath(HOME, *SESSIONS).glob("*.jsonl"))

    async def start(
        self,
        docker: Docker,
        job_id: uuid.UUID,
        session_id: uuid.UUID,
        prompt: str,
        *,
        image: str | None = None,
        resume: bool | None = None,
        seconds: float = 60.0,
        within: float = 60.0,
        during: Callable[[], Awaitable[None]] | None = None,
        change: Callable[[dict[str, Any]], None] | None = None,
        **limits: Any,
    ) -> Ran:
        """One start as the runner makes it: the prompt file, the body and the command.

        `resume` None: as the runner picks, from the session file.
        """
        present = await asyncio.to_thread(prepare_start, self.root, job_id, session_id, prompt)
        runner = self.runner(docker, image, **limits)
        epoch = self.epochs[job_id] = self.epochs.get(job_id, 0) + 1
        cmd = command(seconds, MODEL, session_id, resume=present if resume is None else resume)
        body = runner.container_config(job_id, epoch, cmd)
        if change is not None:
            change(body)
        return await run_container(
            docker, container_name(job_id, epoch), body, within=within, during=during
        )


@pytest.fixture
def real(workspace_volume: tuple[Path, str], real_image: str) -> Real:
    return Real(*workspace_volume, real_image)


def user_messages(session_file: Path) -> list[str]:
    """The text of each `user` message in a session file."""
    found = []
    for line in session_file.read_text().splitlines():
        entry = json.loads(line)
        if entry.get("type") != "user":
            continue
        content = entry.get("message", {}).get("content")
        if isinstance(content, str):
            found.append(content)
        elif isinstance(content, list):
            found += [
                block["text"]
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            ]
    return found


# The prompt and the session


def test_the_prompt_on_stdin_reaches_the_coding_agent_also_when_it_looks_like_a_flag(
    real: Real,
) -> None:
    prompt = "-x is not a flag. Say hello."
    job_id = real.workspace()
    session = uuid.uuid4()
    assert not (real.path(job_id) / HOME).exists()

    ran = on_docker(lambda docker: real.start(docker, job_id, session, prompt))

    assert ran.result is not None and ran.result["is_error"] is True, ran.stderr
    assert str(ran.result["result"]).startswith(NOT_LOGGED_IN)
    # The coding agent made its home, and its session file where the runner looks.
    assert prepare_start(real.root, job_id, session, prompt) is True
    (session_file,) = real.session_files(job_id)
    assert session_file.name == f"{session}.jsonl"
    assert user_messages(session_file) == [prompt]


def test_a_resumed_session_takes_the_continue_prompt_in_the_same_file(real: Real) -> None:
    job_id = real.workspace()
    session = uuid.uuid4()

    async def body(docker: Docker) -> tuple[Ran, bool, Ran]:
        first = await real.start(docker, job_id, session, "Build it.")
        present = await asyncio.to_thread(prepare_start, real.root, job_id, session, "Build it.")
        second = await real.start(docker, job_id, session, "Build it.")
        return first, present, second

    first, present, second = on_docker(body)

    assert present is True
    for ran in (first, second):
        assert ran.result is not None and str(ran.result["result"]).startswith(NOT_LOGGED_IN)
    assert second.init["session_id"] == str(session)
    (session_file,) = real.session_files(job_id)
    assert user_messages(session_file) == ["Build it.", CONTINUE]


def refusals(real: Real, docker: Docker, image: str) -> Awaitable[list[tuple[int | None, str]]]:
    """A start that makes the session, then its id again, then an unknown id to resume."""

    async def body() -> list[tuple[int | None, str]]:
        job_id = real.workspace()
        session, unknown = uuid.uuid4(), uuid.uuid4()
        made = await real.start(docker, job_id, session, "Build it.", image=image)
        assert real.session_files(job_id), made.stderr
        reused = await real.start(docker, job_id, session, "Again.", image=image, resume=False)
        missing = await real.start(docker, job_id, unknown, "Again.", image=image, resume=True)
        found = []
        for ran in (reused, missing):
            text = ran.stderr.replace(str(session), "<id>").replace(str(unknown), "<id>")
            (line,) = [line for line in text.splitlines() if "<id>" in line]
            found.append((ran.exit_code, line))
        return found

    return body()


def test_the_stub_refuses_a_session_id_as_the_coding_agent_does(
    real: Real, stub_image: str
) -> None:
    async def body(docker: Docker) -> tuple[list[tuple[int | None, str]], ...]:
        return await refusals(real, docker, real.image), await refusals(real, docker, stub_image)

    agent, stub = on_docker(body)

    assert agent == [
        (1, "Error: Session ID <id> is already in use."),
        (1, "No conversation found with session ID: <id>"),
    ]
    assert stub == agent


# The flags and the environment


def test_the_flags_and_the_environment_reach_the_coding_agent(real: Real) -> None:
    # A seeded MCP server, which `--strict-mcp-config` keeps out.
    server = {"mcpServers": {"seeded": {"type": "stdio", "command": "/bin/cat"}}}
    job_id = real.workspace({".mcp.json": json.dumps(server)})

    ran = on_docker(lambda docker: real.start(docker, job_id, uuid.uuid4(), "Say hello."))

    init = ran.init
    assert sorted(init["tools"]) == TOOLS
    assert init["permissionMode"] == "bypassPermissions"
    assert init["mcp_servers"] == []
    assert init["analytics_disabled"] is True


# The container's processes (ADR 0044)

STOP_TIMEOUTS = (
    "for p in /proc/[0-9]*; do"
    ' [ "$(cat $p/comm 2>/dev/null)" = timeout ]'
    ' && kill -STOP "${p#/proc/}" && echo "stopped ${p#/proc/}" >> /workspace/hook-start;'
    " done; kill -STOP 1; echo started >> /workspace/hook-start;"
    " sleep 60; echo after > /workspace/hook-after"
)


def test_the_deadline_holds_when_the_coding_agent_stops_its_timeout(real: Real) -> None:
    job_id = real.workspace()
    real.hook(job_id, STOP_TIMEOUTS)
    seconds = 8.0
    bound = math.ceil(seconds + KILL_MARGIN) + 3

    ran = on_docker(
        lambda docker: real.start(
            docker, job_id, uuid.uuid4(), "Say hello.", seconds=seconds, within=bound + 10
        )
    )

    marker = (real.path(job_id) / "hook-start").read_text().splitlines()
    assert "started" in marker
    # It found a `timeout` and sent it SIGSTOP. Nothing removed the container.
    assert any(line.startswith("stopped ") for line in marker), marker
    assert ran.seconds <= bound, (ran.seconds, marker)
    assert ran.exit_code == 137
    assert not (real.path(job_id) / "hook-after").exists()


ORPHANS = (
    "for i in 1 2 3 4 5; do (sleep 1 & echo $! >> /workspace/orphans); done;"
    " echo started > /workspace/hook-start; sleep 30"
)


def processes(name: str) -> dict[int, str]:
    """Each process in the container, with its state, read from /proc inside it.

    Not Docker's own list: it reads the cgroup, which holds no zombie.
    """
    listed = docker_cli("exec", name, "sh", "-c", "cat /proc/[0-9]*/stat 2>/dev/null || true")
    found = {}
    for line in listed.splitlines():
        # The name is in parentheses and may hold spaces; the state follows it.
        pid, _, rest = line.partition(" ")
        found[int(pid)] = rest.rpartition(")")[2].split()[0]
    return found


def test_orphaned_processes_are_reaped(real: Real) -> None:
    job_id = real.workspace()
    real.hook(job_id, ORPHANS)
    workspace = real.path(job_id)
    seen: dict[int, str] = {}

    async def look() -> None:
        await until_file(workspace / "hook-start")
        # The orphans end after 1 s.
        await asyncio.sleep(3)
        seen.update(await asyncio.to_thread(processes, container_name(job_id, 1)))
        await asyncio.to_thread(docker_cli, "rm", "--force", container_name(job_id, 1))

    on_docker(lambda docker: real.start(docker, job_id, uuid.uuid4(), "Hi.", during=look))

    orphans = [int(pid) for pid in (workspace / "orphans").read_text().split()]
    assert len(orphans) == 5
    assert seen, "no process was read"
    assert [pid for pid, state in seen.items() if state == "Z"] == []
    assert set(orphans) & seen.keys() == set()


CHILD = "echo started > /workspace/hook-start; sleep 5; echo written > /workspace/child.txt"


def test_a_removal_during_a_child_process_ends_the_child(real: Real) -> None:
    job_id = real.workspace()
    real.hook(job_id, CHILD)
    workspace = real.path(job_id)
    removed: list[int] = []

    async def body(docker: Docker) -> None:
        async def remove() -> None:
            await until_file(workspace / "hook-start")
            # The worker's removal of a final job's containers.
            removed.append(await real.runner(docker).remove_all(job_id))

        await real.start(docker, job_id, uuid.uuid4(), "Hi.", during=remove)
        # Past the child's sleep.
        await asyncio.sleep(7)

    on_docker(body)

    assert removed == [1]
    assert not (workspace / "child.txt").exists()
