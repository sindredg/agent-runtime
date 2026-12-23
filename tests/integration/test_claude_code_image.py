"""The coding agent's real image, run through the runner's own container body and command.

No key and no network, except where the tests below say so: the command line ends
"Not logged in" right after its start, which is far enough for the prompt on
stdin, the session file, its refusals, its flags and its processes. A hook
in `.home/.claude/settings.json` holds it alive: hooks run before the login
check, and it waits for them. Each test with a hook first asserts the hook's
start marker, so that it cannot pass on a hook that never ran.

Two tests add one thing to the runner's body, a network to a fake provider of
its own and a made-up key: the measurement, and the names of the features that
the CLI asks for under a real model's name.

The image is CLAUDE_CODE_TEST_IMAGE, which CI builds before the tests. The
fixture builds it when the tag is absent, and removes only a tag it built.
Workspaces are on the test's volume, as in test_claude_code_job.
"""

import asyncio
import contextlib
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

from claude_code_workers import real_image as real_image
from fake_provider.requests import EFFORTS
from runtime.config import (
    CLAUDE_CODE_CPUS,
    CLAUDE_CODE_MEMORY_MIB,
    CLAUDE_CODE_PIDS,
    ClaudeCodeConfig,
)
from runtime.sandbox.docker import Docker, DockerError, SandboxError
from runtime.sandbox.output import Frames
from runtime.sandbox.runner import KILL_MARGIN, MIB
from runtime.worker.claude_code import (
    CONTINUE,
    HOME,
    SESSIONS,
    ClaudeCode,
    ModelPath,
    command,
    container_name,
    prepare_start,
)
from runtime.worker.model_proxy import FORWARDED_BETAS, ModelProxy
from runtime.worker.workspace import prepare_workspace

from .test_claude_code_job import UNCALLED, compose_service
from .test_claude_code_job import model_worker as model_worker
from .test_claude_code_job import stub_image as stub_image
from .test_claude_code_job import worker_path as worker_path
from .test_sandbox import REFUSED, SOCKET, docker_cli
from .test_sandbox import workspace_volume as workspace_volume

MODEL = "claude-code-test"
# What the command line says without a key (2.1.354).
NOT_LOGGED_IN = "Not logged in"
TOOLS = ["Bash", "Edit", "Glob", "Grep", "Read", "Write"]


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
        # Not gone within the runner's wait, as a container whose PID 1 is
        # starved of its CPU: the volume's fixture removes it.
        with contextlib.suppress(SandboxError):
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
    worker_path: ModelPath
    epochs: dict[uuid.UUID, int] = field(default_factory=dict)

    def runner(self, docker: Docker, image: str | None = None, **limits: Any) -> ClaudeCode:
        config = ClaudeCodeConfig(image=image or self.image, **limits)
        user = f"{os.getuid()}:{os.getgid()}"
        return ClaudeCode(
            docker,
            config,
            volume=self.volume,
            user=user,
            path=self.worker_path,
            proxy=ModelProxy(UNCALLED),
        )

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
        model: str = MODEL,
        resume: bool | None = None,
        seconds: float = 60.0,
        within: float = 60.0,
        during: Callable[[], Awaitable[None]] | None = None,
        change: Callable[[dict[str, Any]], None] | None = None,
        limits: dict[str, Any] | None = None,
    ) -> Ran:
        """One start as the runner makes it: the prompt file, the body and the command.

        `resume` None: as the runner picks, from the session file.
        """
        present = await asyncio.to_thread(prepare_start, self.root, job_id, session_id, prompt)
        runner = self.runner(docker, image, **(limits or {}))
        epoch = self.epochs[job_id] = self.epochs.get(job_id, 0) + 1
        cmd = command(seconds, model, session_id, resume=present if resume is None else resume)
        body = runner.container_config(job_id, epoch, cmd)
        if change is not None:
            change(body)
        return await run_container(
            docker, container_name(job_id, epoch), body, within=within, during=during
        )


@pytest.fixture
def real(workspace_volume: tuple[Path, str], real_image: str, worker_path: ModelPath) -> Real:
    return Real(*workspace_volume, real_image, worker_path)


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


Refusal = tuple[int | None, str, str | None]


def refusals(real: Real, docker: Docker, image: str) -> Awaitable[list[Refusal]]:
    """A start that makes the session, then its id again, then an unknown id to resume.

    Each refusal: the exit status, the line naming the id, and the result
    line's subtype (None: no result line). The runner's failure reason
    depends on the result line.
    """

    async def body() -> list[Refusal]:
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
            subtype = None if ran.result is None else str(ran.result.get("subtype"))
            found.append((ran.exit_code, line, subtype))
        return found

    return body()


def test_the_stub_refuses_a_session_id_as_the_coding_agent_does(
    real: Real, stub_image: str
) -> None:
    async def body(docker: Docker) -> tuple[list[Refusal], ...]:
        return await refusals(real, docker, real.image), await refusals(real, docker, stub_image)

    agent, stub = on_docker(body)

    assert agent == [
        (1, "Error: Session ID <id> is already in use.", None),
        (1, "No conversation found with session ID: <id>", "error_during_execution"),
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

# PID 1 and its stderr, then a SIGSTOP to every `timeout` and to PID 1.
STOP_TIMEOUTS = (
    'echo "pid1 $(cat /proc/1/comm) $(readlink /proc/1/fd/2)" >> /workspace/hook-start;'
    " for p in /proc/[0-9]*; do"
    ' [ "$(cat $p/comm 2>/dev/null)" = timeout ]'
    ' && kill -STOP "${p#/proc/}" && echo "stopped ${p#/proc/}" >> /workspace/hook-start;'
    " done; kill -STOP 1; echo started >> /workspace/hook-start; sleep 60"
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
    # The outer shell became `timeout` by exec: PID 1, its own stderr on /dev/null.
    assert marker[0] == "pid1 timeout /dev/null", marker
    # It found a `timeout` and sent it SIGSTOP. Nothing removed the container.
    assert any(line.startswith("stopped ") for line in marker), marker
    assert ran.seconds <= bound, (ran.seconds, marker)
    assert ran.exit_code == 137


# The hook tries to pin PID 1 to CPU 0 and make it idle (ADR 0045), then
# starts busy loops pinned to CPU 0, each of which writes a line before it
# spins. Without the seccomp profile both calls work, and the loops make the
# timeout fire past its bound.
LOOPS = 50
SLOWED = (
    "for call in 'taskset -pc 0 1' 'chrt --idle -p 0 1'; do"
    " $call 2>> /workspace/calls >/dev/null; done;"
    f" i=0; while [ $i -lt {LOOPS} ]; do"
    " taskset -c 0 sh -c 'echo loop >> /workspace/loops; while :; do :; done' & i=$((i+1)); done;"
    " echo started >> /workspace/hook-start; sleep 60"
)


def test_the_deadline_holds_when_the_coding_agent_tries_to_slow_its_timeout(real: Real) -> None:
    job_id = real.workspace()
    real.hook(job_id, SLOWED)
    seconds = 8.0
    bound = math.ceil(seconds + KILL_MARGIN) + 3

    ran = on_docker(
        lambda docker: real.start(
            docker, job_id, uuid.uuid4(), "Say hello.", seconds=seconds, within=bound + 10
        )
    )

    workspace = real.path(job_id)
    assert "started" in (workspace / "hook-start").read_text().splitlines()
    calls = (workspace / "calls").read_text().splitlines()
    loops = (workspace / "loops").read_text().splitlines()
    # Nothing removed the container.
    assert ran.seconds <= bound, (ran.seconds, calls, len(loops))
    assert ran.exit_code == 137
    assert len(calls) == 2 and all(REFUSED in line for line in calls), calls
    assert loops == ["loop"] * LOOPS


KILL_TINI = (
    "for p in /proc/[0-9]*; do"
    ' [ "$(cat $p/comm 2>/dev/null)" = tini ] && echo "killed ${p#/proc/}" >> /workspace/hook-start'
    ' && kill -KILL "${p#/proc/}";'
    " done; sleep 60"
)


def test_the_container_ends_when_the_coding_agent_kills_tini(real: Real) -> None:
    job_id = real.workspace()
    real.hook(job_id, KILL_TINI)
    seconds = 60.0

    ran = on_docker(
        lambda docker: real.start(
            docker, job_id, uuid.uuid4(), "Say hello.", seconds=seconds, within=seconds
        )
    )

    marker = (real.path(job_id) / "hook-start").read_text().splitlines()
    assert len(marker) == 1 and marker[0].startswith("killed "), marker
    # PID 1's child is gone, so `timeout` ends, long before its deadline.
    assert ran.seconds < 20, ran.seconds
    assert ran.exit_code == 137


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


# The limits: both sessions pass at the defaults and at a quarter of them.

SCENARIOS = ("claude-code-tools", "claude-code-long")
RUNS = 3
# Where CI picks up the numbers. Unset: none are written.
MEASURE_DIR = "CLAUDE_CODE_MEASURE_DIR"
# The cgroup numbers the scenarios' last step prints, one `name value` a line.
# `pids.events.max` counts the processes the limit refused: a shell retries a
# refused fork, so a session can end well after the limit was hit. `oom_kill`
# counts the processes the memory limit killed: a tool's child can die while
# the session goes on.
MEASURED = (
    "memory.peak",
    "anon",
    "file",
    "oom_kill",
    "pids.peak",
    "pids.events.max",
    "usage_usec",
    "nr_throttled",
    "throttled_usec",
)


def healthy(container: str, check: list[str], seconds: float = 60.0) -> None:
    ends = time.monotonic() + seconds
    while subprocess.run(  # noqa: S603 - fixed program, the check from docker-compose.yml
        ["docker", "exec", container, *check],  # noqa: S607
        capture_output=True,
        check=False,
        timeout=30,
    ).returncode:
        assert time.monotonic() < ends, f"{container} is not healthy after {seconds:g} s"
        time.sleep(0.5)


@pytest.fixture
def fake_network() -> Iterator[str]:
    """A fake provider of its own on a new internal network, named `fake-provider` there.

    The stack's image and command, with its packaged scenarios: the two used
    here reach it only once that image is built from this tree (`make up`;
    CI does). Returns the network's name.
    """
    service = compose_service("fake-provider")
    name = f"test-claude-code-fake-{uuid.uuid4().hex[:12]}"
    docker_cli("network", "create", "--internal", name)
    try:
        docker_cli(
            "run", "--detach", "--name", name, "--network", name,
            "--network-alias", "fake-provider", "--read-only",
            "--tmpfs", "/tmp",  # noqa: S108 - the fake's own, in its memory
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
            service["image"], *service["command"],
        )  # fmt: skip
        try:
            # The compose check without its CMD.
            healthy(name, service["healthcheck"]["test"][1:])
            yield name
        finally:
            docker_cli("rm", "--force", name)
    finally:
        docker_cli("network", "rm", name)


def reach_the_fake(network: str) -> Callable[[dict[str, Any]], None]:
    """Give the container `network`, the fake's address there and a made-up key."""

    def change(body: dict[str, Any]) -> None:
        body["NetworkDisabled"] = False
        body["HostConfig"]["NetworkMode"] = network
        body["Env"] += [
            "ANTHROPIC_BASE_URL=http://fake-provider:8000",
            "ANTHROPIC_API_KEY=not-a-key",
        ]

    return change


@pytest.mark.parametrize("model", ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-sonnet-5-6"])
def test_the_cli_names_only_features_the_proxy_passes_on(
    real: Real, fake_network: str, model: str
) -> None:
    """The start of a session under a real model's name, with no proxy between.

    Each request names exactly FORWARDED_BETAS, in one header field: the proxy
    reads only the last. It also holds a system message with a known effort of
    its own, which the provider refuses if the proxy drops the feature's name.
    Under a made-up name the CLI sends neither, so most scripted sessions do
    not show it. The fake answers 404 under a name without a scenario, so a
    feature that only a later turn uses is seen under the last name only: that
    one has the delivery run's scenario.
    """

    async def body(docker: Docker) -> Ran:
        return await real.start(
            docker, real.workspace(), uuid.uuid4(), "Say hello.",
            model=model, change=reach_the_fake(fake_network), seconds=60, within=90,
        )  # fmt: skip

    on_docker(body)
    url = "http://localhost:8000/_fake/requests"
    read = f"import urllib.request as r; print(r.urlopen({url!r}).read().decode())"
    sent = json.loads(docker_cli("exec", fake_network, "python", "-c", read))
    assert sent, "the CLI sent no request"
    status = 200 if model == "claude-sonnet-5-6" else 404
    assert status == 404 or len(sent) > 1
    for each in sent:
        assert (each["body"]["model"], each["status"]) == (model, status)
        (names,) = each["betas"]
        assert {name.strip(" ") for name in names.split(",")} == FORWARDED_BETAS
        efforts = [m for m in each["body"]["messages"] if "output_config" in m]
        assert efforts, "no message has an effort of its own"
        assert all(m["role"] == "system" for m in efforts)
        assert {m["output_config"].get("effort") for m in efforts} <= set(EFFORTS)


def peaks(ran: Ran) -> dict[str, str]:
    """What the scenario's last step printed of the container's cgroup, and the arch."""
    for block in reversed(ran.tool_results()):
        content = block.get("content")
        text = (
            content
            if isinstance(content, str)
            else "\n".join(part.get("text", "") for part in content or [] if isinstance(part, dict))
        )
        if "memory.peak " in text:
            return dict(line.split(" ", 1) for line in text.splitlines() if " " in line)
    return {}


def test_the_defaults_fit_the_coding_agents_scripted_sessions(
    real: Real, fake_network: str
) -> None:
    """Both sessions pass at the defaults and at a quarter of the memory, processes and CPUs.

    A pass needs exit status 0, a successful result, no tool errors,
    every measurement, no refused process and no out-of-memory kill.
    """
    quarter = {
        "memory": CLAUDE_CODE_MEMORY_MIB // 4 * MIB,
        "pids": CLAUDE_CODE_PIDS // 4,
        "cpus": CLAUDE_CODE_CPUS / 4,
    }
    limits: dict[str, dict[str, Any]] = {"defaults": {}, "quarter": quarter}

    async def body(docker: Docker) -> list[tuple[str, str, Ran]]:
        found = []
        for scenario in SCENARIOS:
            for label, given in limits.items():
                for _ in range(RUNS):
                    ran = await real.start(
                        docker, real.workspace(), uuid.uuid4(), "Do the steps.",
                        model=scenario, change=reach_the_fake(fake_network), limits=given,
                        seconds=120, within=150,
                    )  # fmt: skip
                    found.append((scenario, label, ran))
        return found

    found = on_docker(body)

    runs = []
    for number, (scenario, label, ran) in enumerate(found):
        config = ClaudeCodeConfig(image=real.image, **limits[label])
        seen = peaks(ran)
        result = ran.result or {}
        runs.append(
            {
                "session": scenario,
                "limits": label,
                "memory_mib": config.memory // MIB,
                "pids": config.pids,
                "cpus": config.cpus,
                "run": number % RUNS + 1,
                "exit_code": ran.exit_code,
                "is_error": result.get("is_error"),
                "tool_errors": sum(block.get("is_error") is True for block in ran.tool_results()),
                **{name: int(seen[name]) if name in seen else None for name in MEASURED},
            }
        )
    inits = [event for _, _, ran in found for event in ran.events if event.get("subtype") == "init"]
    record = {
        "image": real.image,
        "cli_version": inits[0].get("claude_code_version") if inits else None,
        "arch": next((peaks(ran)["arch"] for _, _, ran in found if "arch" in peaks(ran)), None),
        "runs": runs,
    }
    if where := os.environ.get(MEASURE_DIR):
        Path(where).mkdir(parents=True, exist_ok=True)
        (Path(where) / "claude-code-limits.json").write_text(json.dumps(record, indent=2) + "\n")

    failed = [(run, why) for run in runs if (why := failures(run))]
    assert failed == [], failed


def failures(run: dict[str, Any]) -> list[str]:
    """Why one run of a session fails, or nothing."""
    why = []
    if run["exit_code"] != 0:
        why.append("exit: not 0")
    if run["is_error"] is not False:
        why.append("result: not a success")
    if run["tool_errors"] != 0:
        why.append("tool calls: an error")
    why += [f"{name}: not printed" for name in MEASURED if run[name] is None]
    if run["pids.events.max"]:
        why.append("pids: a process refused")
    if run["oom_kill"]:
        why.append("memory: a process killed")
    return why


def test_a_run_that_did_not_exit_0_fails_the_limits() -> None:
    """The worker needs exit 0 as well as a result: a clean record but its exit fails."""
    clean = {"exit_code": 0, "is_error": False, "tool_errors": 0, **dict.fromkeys(MEASURED, 0)}
    assert failures(clean) == []
    assert failures({**clean, "exit_code": 1}) == ["exit: not 0"]
