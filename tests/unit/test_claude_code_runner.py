"""The runner of `claude_code` jobs against a stand-in for Docker.

The order of one start, what its outcome is, and when its container goes.
The whole job against the real daemon is in
`tests/integration/test_claude_code_job.py`.
"""

import asyncio
import dataclasses
import gc
import ipaddress
import json
import logging
import re
import struct
import threading
import time
import uuid
import warnings
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from runtime.api.models import JobSubmission
from runtime.config import ClaudeCodeConfig, ConfigError, ProviderConfig
from runtime.failpoints import Failpoints
from runtime.sandbox.docker import DockerError, SandboxError
from runtime.sandbox.runner import EPOCH_LABEL, JOB_LABEL, KIND_LABEL, LABEL, MIB, MODELS_LABEL
from runtime.sandbox.seccomp import SECURITY_OPT
from runtime.sandbox.workspace import Bounds
from runtime.scope import FIXED_DENY
from runtime.store.held import LeaseLost
from runtime.store.jobs import Job
from runtime.store.payload import check_json
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind
from runtime.tools import sandboxed
from runtime.worker import skills
from runtime.worker.agent import AgentSettings
from runtime.worker.claude_code import (
    CONTINUE,
    LINE_LIMIT,
    ClaudeCode,
    ModelPath,
    Transcript,
    check_cpus,
    command,
    failure,
    model_path,
    run_claude_code_job,
)
from runtime.worker.halt import Halt, Halted, HaltReason
from runtime.worker.held_job import (
    Dropped,
    HeldJob,
    JobFailed,
    Outcome,
    StoreUnreachable,
    hold,
    run_held,
)
from runtime.worker.lease import Lease
from runtime.worker.model_proxy import ClaimState, ModelProxy, Refused
from skill_hash import skill_hash

JOB = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947906")
SESSION = uuid.UUID("11111111-2222-4333-8444-555555555555")
NOW = datetime.now(UTC)
CONFIG = ClaudeCodeConfig(image="claude-code:test", memory=512 * MIB, pids=128, cpus=1.5)
NAME = f"agent-runtime-claude-code-{JOB}-3"
GUARD = f"{NAME}-guard"
PATH = ModelPath(
    "guard:test",
    "models",
    ipaddress.IPv4Address("10.9.0.2"),
    8081,
    (*FIXED_DENY, ipaddress.ip_network("172.21.0.0/16")),
)
# The worker's model endpoint. No test here calls it: the stand-in for
# Docker runs no coding agent.
PROVIDER = ProviderConfig(
    api_key="sk-provider-key-never-in-a-container", base_url=None, model="m", max_tokens=1
)
# What a claim asks Docker for its guard, before the container.
GUARD_SET_UP = ["time", "guard create", "guard created", "guard attach", "guard start", "time"]


def frame(stream: int, data: bytes) -> bytes:
    return struct.pack(">BxxxI", stream, len(data)) + data


def result_line(*, is_error: object = False, text: str = "done", **more: object) -> bytes:
    return json.dumps({"type": "result", "is_error": is_error, "result": text, **more}).encode()


INIT = json.dumps({"type": "system", "subtype": "init", "session_id": str(SESSION)}).encode()
GOOD = INIT + b"\n" + result_line() + b"\n"


class FakeDocker:
    """Answers the runner's calls and logs them in `events`, with the steps written.

    Like Docker, a container's output reaches only the attachments made
    before its start. The guard's calls are logged with `guard` before them;
    its start says it is ready, with the token of its body, unless
    `guard_silent`.
    """

    def __init__(
        self,
        events: list[str],
        *,
        stdout: bytes = GOOD,
        stderr: bytes = b"",
        exit_code: int = 0,
        oom: bool = False,
        refuse: dict[str, SandboxError] | None = None,
        runs: bool = False,
        create_takes: float = 0.0,
        found: list[dict[str, Any]] | None = None,
        guard_create_takes: float = 0.0,
        guard_silent: bool = False,
        remove_takes: float = 0.0,
    ) -> None:
        self.events = events
        self.remove_takes = remove_takes
        self.stdout = stdout
        self.stderr = stderr
        self.exit_code = exit_code
        self.oom = oom
        self.refuse = refuse or {}
        # Keeps running until it is removed.
        self.runs = runs
        self.create_takes = create_takes
        self.found = found or []
        self.body: dict[str, Any] = {}
        self.guard_create_takes = guard_create_takes
        self.guard_silent = guard_silent
        self.guard_body: dict[str, Any] = {}
        self._guard_attached: list[asyncio.Queue[bytes | None]] = []
        self._attached: list[asyncio.Queue[bytes | None]] = []
        self._started = False
        self.removed = asyncio.Event()

    def _answer(self, call: str) -> None:
        self.events.append(call)
        if call in self.refuse:
            raise self.refuse[call]

    async def containers(self, labels: dict[str, str]) -> list[dict[str, Any]]:
        self._answer("list")
        return self.found

    async def remove(self, name: str) -> None:
        self.events.append(f"remove {name}")
        if name.endswith("-guard"):
            for queue in self._guard_attached:
                queue.put_nowait(None)
            if "remove guard" in self.refuse:
                raise self.refuse["remove guard"]
            return
        await asyncio.sleep(self.remove_takes)
        self.removed.set()
        for queue in self._attached:
            queue.put_nowait(None)
        if "remove" in self.refuse:
            raise self.refuse["remove"]

    async def create(self, name: str, body: dict[str, Any]) -> None:
        if name.endswith("-guard"):
            self.events.append("guard create")
            self.guard_body = body
            await asyncio.sleep(self.guard_create_takes)
            self._answer("guard created")
            return
        self.events.append("create")
        self.body = body
        await asyncio.sleep(self.create_takes)
        self._answer("created")

    @asynccontextmanager
    async def attach(self, name: str) -> AsyncIterator[AsyncIterator[bytes]]:
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        if name.endswith("-guard"):
            self._answer("guard attach")
            self._guard_attached.append(queue)

            async def said() -> AsyncIterator[bytes]:
                while (chunk := await queue.get()) is not None:
                    yield chunk

            yield said()
            return
        self._answer("attach")
        self._attached.append(queue)
        if self._started and not self.runs:
            # Attached after the end: the output is gone.
            queue.put_nowait(None)

        async def stream() -> AsyncIterator[bytes]:
            while (chunk := await queue.get()) is not None:
                yield chunk

        yield stream()

    async def start(self, name: str) -> None:
        if name.endswith("-guard"):
            self._answer("guard start")
            ready = next(e for e in self.guard_body["Env"] if e.startswith("READY="))
            if not self.guard_silent:
                for queue in self._guard_attached:
                    queue.put_nowait(frame(1, f"ready {ready.removeprefix('READY=')}\n".encode()))
            return
        self._answer("start")
        self._started = True
        for queue in self._attached:
            for stream, data in ((1, self.stdout), (2, self.stderr)):
                if data:
                    queue.put_nowait(frame(stream, data))
            if not self.runs:
                queue.put_nowait(None)

    async def wait(self, name: str) -> int:
        self._answer("wait")
        return self.exit_code

    async def inspect(self, name: str) -> dict[str, Any]:
        self._answer("inspect")
        return {"State": {"OOMKilled": self.oom}}


class Writer:
    """Records the steps the worker writes, checked as the store checks them."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.steps: list[tuple[StepKind, dict[str, Any]]] = []

    async def append(self, kind: StepKind, payload: dict[str, Any], *, tokens: int = 0) -> None:
        check_json(payload)
        self.events.append(f"step {kind}")
        self.steps.append((kind, payload))

    def payload(self, kind: StepKind) -> dict[str, Any]:
        (found,) = [payload for step, payload in self.steps if step is kind]
        return found


def job(spec: dict[str, Any] | None = None) -> Job:
    return Job(
        id=JOB,
        status=JobStatus.RUNNING,
        spec=spec or {"prompt": "Build it."},
        token_budget=1000,
        tokens_used=0,
        deadline=NOW + timedelta(hours=1),
        not_before=None,
        lease_owner="w",
        lease_expires_at=None,
        lease_epoch=3,
        takeovers=0,
        cancel_requested=False,
        error=None,
        created_at=NOW,
    )


def started(session: uuid.UUID = SESSION) -> Step:
    payload = {"container": "c", "epoch": 2, "image": "i", "session_id": str(session)}
    return Step(JOB, 1, StepKind.CONTAINER_STARTED, {**payload, "resume": False}, 2, NOW)


class Run:
    """One claim of a job by the runner, with the stand-ins it used."""

    def __init__(
        self,
        tmp_path: Path,
        docker: FakeDocker,
        events: list[str],
        config: ClaudeCodeConfig = CONFIG,
        kind: type[ClaudeCode] = ClaudeCode,
    ) -> None:
        self.root = tmp_path / "workspaces"
        self.docker = docker
        self.events = events
        self.proxy = ModelProxy(PROVIDER)
        self.runner = kind(
            docker,  # type: ignore[arg-type]
            config,
            volume="workspaces",
            user="10001:10001",
            path=PATH,
            proxy=self.proxy,
        )
        self.writer = Writer(events)
        self.stop = asyncio.Event()
        self.lease = Lease(JOB, 3, timedelta(hours=1), claimed_at=0.0, clock=lambda: 1.0)
        self.halt = Halt(JOB)

    def go(
        self,
        spec: dict[str, Any] | None = None,
        *,
        steps: list[Step] | None = None,
        left: float = 600.0,
        during: Any = None,
        at_time_left: Any = None,
    ) -> Outcome:
        """Run the claim. `during`, if given, is awaited beside it. `at_time_left`, if
        given, is called with this run when the time left is read."""

        async def time_left(engine: Any, deadline: datetime) -> float:
            self.events.append("time")
            if at_time_left is not None:
                at_time_left(self)
            return left

        async def scenario() -> Outcome:
            runner = self.runner
            running = HeldJob(
                job(spec),
                self.lease,
                self.halt,
                self.stop,
                self.writer,  # type: ignore[arg-type]
                steps or [],
            )
            settings = AgentSettings(default_model="m", max_tokens=1, workspace_root=self.root)
            claim = asyncio.ensure_future(runner.run(None, running, settings, time_left))  # type: ignore[arg-type]
            if during is not None:
                await during(self)
            async with asyncio.timeout(10):
                return await claim

        return asyncio.run(scenario())

    @property
    def prompt(self) -> str:
        return (self.root / str(JOB) / ".runtime" / "prompt").read_text()


@pytest.fixture
def events() -> list[str]:
    return []


def a_run(
    tmp_path: Path,
    events: list[str],
    *,
    config: ClaudeCodeConfig = CONFIG,
    kind: type[ClaudeCode] = ClaudeCode,
    **docker: Any,
) -> Run:
    return Run(tmp_path, FakeDocker(events, **docker), events, config, kind)


# One start, in order


def test_a_start_attaches_before_it_starts_and_removes_its_container_after_its_end(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events)

    outcome = run.go()

    assert outcome == Outcome(JobStatus.SUCCEEDED)
    assert events == [
        "list",
        "step container_started",
        # The time for the guard's life, the guard ready, then the time for the container.
        "time",
        "guard create",
        "guard created",
        "guard attach",
        "guard start",
        "time",
        "create",
        "created",
        "attach",
        "start",
        "wait",
        "inspect",
        # The container first, then its guard.
        f"remove {NAME}",
        f"remove {GUARD}",
        "step container_ended",
    ]


def test_the_steps_say_what_was_started_and_how_it_ended(tmp_path: Path, events: list[str]) -> None:
    run = a_run(tmp_path, events)
    run.go()

    started_payload = run.writer.payload(StepKind.CONTAINER_STARTED)
    session = started_payload.pop("session_id")
    assert uuid.UUID(session).version == 4
    assert started_payload == {
        "container": NAME,
        "guard": GUARD,
        "epoch": 3,
        "image": "claude-code:test",
        "resume": False,
        "skills": {},
    }
    assert run.writer.payload(StepKind.CONTAINER_ENDED) == {
        "container": NAME,
        "ended": "finished",
        "exit_code": 0,
        "oom_killed": False,
        "is_error": False,
        "result": "done",
        "lines_skipped": 0,
    }


def test_the_container_is_this_kinds_and_gets_the_prompt_on_stdin(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events)
    run.go({"prompt": "--dangerously-do-anything", "model": "opus-ish"})

    body = run.docker.body
    session = run.writer.payload(StepKind.CONTAINER_STARTED)["session_id"]
    assert body["Image"] == "claude-code:test"
    assert body["User"] == "10001:10001"
    assert body["WorkingDir"] == "/workspace"
    *fixed, key, idle, watchdog, retries, fallback, haiku, small = body["Env"]
    assert fixed == [
        "HOME=/workspace/.home",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1",
        "DISABLE_AUTOUPDATER=1",
        # The worker's model proxy, at its address on the models network.
        "ANTHROPIC_BASE_URL=http://10.9.0.2:8081",
    ]
    # The claim's own token, 32 random bytes.
    assert re.fullmatch(r"ANTHROPIC_API_KEY=[A-Za-z0-9_-]{43}", key)
    assert idle == "CLAUDE_STREAM_IDLE_TIMEOUT_MS=1800000"
    assert watchdog == "CLAUDE_CODE_RETRY_WATCHDOG=1"
    assert retries == "CLAUDE_CODE_MAX_RETRIES=10"
    assert fallback == "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK=1"
    assert (haiku, small) == (
        "ANTHROPIC_DEFAULT_HAIKU_MODEL=opus-ish",
        "ANTHROPIC_SMALL_FAST_MODEL=opus-ish",
    )
    assert body["Labels"] == {
        LABEL: "1",
        JOB_LABEL: str(JOB),
        EPOCH_LABEL: "3",
        KIND_LABEL: "claude_code",
    }
    host = body["HostConfig"]
    # `timeout` is PID 1, not an init of Docker's: the agent cannot stop it.
    assert host["Init"] is False
    # In the guard's network namespace: what its rules allow and nothing else.
    assert host["NetworkMode"] == f"container:{GUARD}"
    assert body["NetworkDisabled"] is False
    assert "ExtraHosts" not in host
    assert (host["Memory"], host["MemorySwap"], host["PidsLimit"], host["NanoCpus"]) == (
        512 * MIB,
        512 * MIB,
        128,
        1_500_000_000,
    )
    assert host["Mounts"][0]["VolumeOptions"]["Subpath"] == str(JOB)
    assert host["CapDrop"] == ["ALL"] and host["ReadonlyRootfs"] is True
    # Eight times a tool call's: a build's tests write there.
    assert host["Tmpfs"] == {"/tmp": "rw,noexec,nosuid,nodev,size=128m"}  # noqa: S108
    # A tool call's security options, the seccomp profile among them.
    assert host["SecurityOpt"] == ["no-new-privileges:true", SECURITY_OPT]
    # No raised priority and no real-time policy for any process in it.
    assert host["Ulimits"] == [
        {"Name": "nice", "Soft": 0, "Hard": 0},
        {"Name": "rtprio", "Soft": 0, "Hard": 0},
    ]
    # A shell that becomes `timeout` with its own stderr on /dev/null, as
    # for a tool call, then the shell that reads the prompt on stdin.
    assert body["Cmd"] == [
        "/bin/sh",
        "-c",
        'exec 3>&2 2>/dev/null; exec /usr/bin/timeout --signal=KILL -- "$0"'
        ' /bin/sh -c \'exec 2>&3 3>&-; exec "$@"\' sh "$@"',
        "602",
        "/usr/bin/tini",
        "-s",
        "--",
        "/bin/sh",
        "-c",
        'exec "$@" < /workspace/.runtime/prompt',
        "sh",
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "bypassPermissions",
        "--tools",
        "Bash,Edit,Read,Write,Glob,Grep",
        "--strict-mcp-config",
        "--model",
        "opus-ish",
        "--session-id",
        session,
    ]
    # The prompt is a file on stdin, never an argument.
    assert run.prompt == "--dangerously-do-anything"


def test_the_providers_key_is_in_no_part_of_the_containers_body(
    tmp_path: Path, events: list[str]
) -> None:
    """The container is untrusted: it gets the claim's token, and the proxy holds the key."""
    run = a_run(tmp_path, events)
    run.go()

    body = json.dumps(run.docker.body)
    assert "ANTHROPIC_API_KEY=" in body
    assert PROVIDER.api_key not in body
    assert PROVIDER.api_key not in json.dumps(run.docker.guard_body)


def test_a_claims_token_is_known_to_the_proxy_only_while_its_container_runs(
    tmp_path: Path, events: list[str]
) -> None:
    seen: list[set[str]] = []

    async def during(run: Run) -> None:
        await run.docker.removed.wait()
        seen.append(set(run.proxy.claims))

    run = a_run(tmp_path, events)
    run.go(during=during)

    (token,) = seen[0]
    assert f"ANTHROPIC_API_KEY={token}" in run.docker.body["Env"]
    assert run.proxy.claims == {}


def test_the_timeout_is_whole_seconds_also_for_a_long_job() -> None:
    cmd = command(999_999.2, "m", SESSION, resume=True)
    # The seconds follow the shell's script, as $0.
    assert cmd[3] == "1000002"
    assert cmd[-2:] == ["--resume", str(SESSION)]


def test_the_model_is_the_workers_when_the_spec_names_none(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events)
    run.go()
    cmd = run.docker.body["Cmd"]
    assert cmd[cmd.index("--model") + 1] == "m"


# The guard and the path to the worker (ADR 0049)


def test_the_guard_lets_out_tcp_to_the_workers_port_after_the_deny_list(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events)
    run.go()

    body = run.docker.guard_body
    env = dict(entry.split("=", 1) for entry in body["Env"])
    rules = [line.strip() for line in env["RULES"].splitlines()]
    output = rules[rules.index("chain output {") + 2 : rules.index("chain input {") - 1]
    assert output == [
        "ip daddr { 127.0.0.11/32, 169.254.0.0/16, 172.21.0.0/16 } counter name dropped drop",
        "ip6 daddr { fe80::/10, fd00:ec2::254/128 } counter name dropped drop",
        'oifname "lo" ip daddr 127.0.0.0/8 accept',
        'oifname "lo" ip6 daddr ::1 accept',
        "ct state established,related accept",
        # TCP only: no UDP to the worker, and nothing to any other address.
        "ip daddr { 10.9.0.2/32 } tcp dport { 8081 } accept",
        "counter name dropped drop",
    ]
    assert body["Image"] == "guard:test"
    assert body["HostConfig"]["NetworkMode"] == "models"
    # No name pinned: the container is given an address, and has no resolver.
    assert body["HostConfig"]["ExtraHosts"] == []


def test_the_guard_is_named_and_labelled_for_the_claim_and_the_kind(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events)
    run.go()

    # The sweep lists the kind's containers by these labels, the removals by job.
    assert run.docker.guard_body["Labels"] == {
        LABEL: "1",
        JOB_LABEL: str(JOB),
        EPOCH_LABEL: "3",
        KIND_LABEL: "claude_code",
    }
    assert f"remove {GUARD}" in events


async def with_reads(run: Run, reads: Iterator[float]) -> Outcome:
    """The claim, with the time left read from `reads` in turn."""

    async def time_left(engine: Any, deadline: datetime) -> float:
        run.events.append("time")
        return next(reads)

    running = HeldJob(job(), run.lease, run.halt, run.stop, run.writer, [])  # type: ignore[arg-type]
    settings = AgentSettings(default_model="m", max_tokens=1, workspace_root=run.root)
    return await run.runner.run(None, running, settings, time_left)  # type: ignore[arg-type]


def test_the_containers_time_is_read_after_the_guard_is_ready(
    tmp_path: Path, events: list[str]
) -> None:
    """The guard's setup is not taken from the container's time; the guard outlives it."""
    run = a_run(tmp_path, events)

    assert asyncio.run(with_reads(run, iter([600.0, 100.0]))) == Outcome(JobStatus.SUCCEEDED)
    ready = events.index("guard start")
    assert events.index("time", ready) < events.index("create")
    # The container's timeout from the second read, the guard's life from the first.
    assert run.docker.body["Cmd"][3] == "102"
    assert "LIFETIME=612" in run.docker.guard_body["Env"]


def test_a_deadline_that_passes_while_the_guard_is_set_up_starts_no_container(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events)
    reads = iter([600.0, 0.0])

    with pytest.raises(Halted) as halted:
        asyncio.run(with_reads(run, reads))

    assert halted.value.reason is HaltReason.DEADLINE
    assert "create" not in events
    assert events[-2:] == [f"remove {GUARD}", "step container_ended"]
    assert run.writer.payload(StepKind.CONTAINER_ENDED)["ended"] == "deadline"


def test_a_run_that_fails_past_the_deadline_fails_the_job_for_the_deadline(
    tmp_path: Path, events: list[str]
) -> None:
    """Its own timeout killed it: the halt did not come first."""
    run = a_run(tmp_path, events, exit_code=137, stdout=b"")

    with pytest.raises(Halted) as halted:
        asyncio.run(with_reads(run, iter([600.0, 100.0, 0.0])))

    assert halted.value.reason is HaltReason.DEADLINE
    ended = run.writer.payload(StepKind.CONTAINER_ENDED)
    assert (ended["ended"], ended["exit_code"]) == ("deadline", 137)


def test_a_run_that_fails_before_the_deadline_fails_the_job_for_its_exit(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, exit_code=137, stdout=b"")

    with pytest.raises(JobFailed) as failed:
        asyncio.run(with_reads(run, iter([600.0, 100.0, 0.5])))

    assert str(failed.value) == "the coding agent ended without a result (exit status 137)"
    ended = run.writer.payload(StepKind.CONTAINER_ENDED)
    assert (ended["ended"], ended["exit_code"]) == ("finished", 137)


def test_the_deadline_of_a_failed_run_is_read_as_it_ends_before_the_removals(
    tmp_path: Path, events: list[str]
) -> None:
    """The time left is 0.5 s until the first removal starts, and none after it: read
    at the run's end, the failure is not the deadline's."""
    run = a_run(tmp_path, events, exit_code=137, stdout=b"")

    async def claim() -> Outcome:
        async def time_left(engine: Any, at: datetime) -> float:
            run.events.append("time")
            return 0.0 if any(event.startswith("remove ") for event in events) else 0.5

        running = HeldJob(job(), run.lease, run.halt, run.stop, run.writer, [])  # type: ignore[arg-type]
        settings = AgentSettings(default_model="m", max_tokens=1, workspace_root=run.root)
        return await run.runner.run(None, running, settings, time_left)  # type: ignore[arg-type]

    with pytest.raises(JobFailed) as failed:
        asyncio.run(claim())

    assert str(failed.value) == "the coding agent ended without a result (exit status 137)"
    assert events.index("time", events.index("inspect")) < events.index(f"remove {NAME}")


def test_a_failed_read_at_the_runs_end_keeps_its_own_reason(
    tmp_path: Path, events: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    run = a_run(tmp_path, events, exit_code=137, stdout=b"")

    def reads() -> Iterator[float]:
        yield 600.0
        yield 100.0
        raise OSError("the store is gone")

    with caplog.at_level(logging.ERROR), pytest.raises(JobFailed) as failed:
        asyncio.run(with_reads(run, reads()))

    assert str(failed.value) == "the coding agent ended without a result (exit status 137)"
    assert run.writer.payload(StepKind.CONTAINER_ENDED)["ended"] == "finished"
    assert "the time left was not read at the run's end" in caplog.messages


def test_an_out_of_memory_end_keeps_its_reason_past_the_deadline(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, exit_code=137, oom=True, stdout=b"")

    with pytest.raises(JobFailed) as failed:
        asyncio.run(with_reads(run, iter([600.0, 100.0, 0.0])))

    assert str(failed.value) == "the coding agent's container ran out of memory"
    assert run.writer.payload(StepKind.CONTAINER_ENDED)["ended"] == "finished"


def test_a_run_that_succeeds_reads_no_time_after_its_end(tmp_path: Path, events: list[str]) -> None:
    run = a_run(tmp_path, events)

    assert asyncio.run(with_reads(run, iter([600.0, 100.0]))) == Outcome(JobStatus.SUCCEEDED)
    assert events.count("time") == 2


def test_a_stop_during_the_guards_create_removes_the_guard_once_it_is_made(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, guard_create_takes=0.3)

    async def stop(run: Run) -> None:
        async with asyncio.timeout(5):
            while "guard create" not in run.events:  # noqa: ASYNC110 - the fake has no event for it
                await asyncio.sleep(0.01)
        run.stop.set()

    assert run.go(during=stop) == Outcome(JobStatus.QUEUED)
    # The create is answered, then the guard goes; no container is asked for.
    assert events[-4:] == [
        "guard create",
        "guard created",
        f"remove {GUARD}",
        "step container_ended",
    ]
    assert "create" not in events
    assert not run.runner.left_behind(JOB, 3)


def test_a_guard_not_ready_in_time_drops_the_job_and_is_removed(
    tmp_path: Path, events: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from runtime.worker import claude_code

    monkeypatch.setattr(claude_code, "GUARD_START_WITHIN", 0.2)
    run = a_run(tmp_path, events, guard_silent=True)

    with pytest.raises(Dropped, match="the guard was not ready in time"):
        run.go()

    assert "create" not in events
    assert events[-1] == f"remove {GUARD}"


def test_a_guard_whose_removal_failed_leaves_the_workspace_for_the_sweep(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, refuse={"remove guard": DockerError(500, "busy")})

    assert run.go() == Outcome(JobStatus.SUCCEEDED)
    assert run.runner.left_behind(JOB, 3)
    assert not run.runner.left_behind(JOB, 3)


class Networks:
    """A Docker client that knows one container's networks and each network's subnets."""

    def __init__(self, attached: dict[str, str], models: dict[str, Any] | None = None) -> None:
        self.attached = attached
        # The models network as compose makes it: internal, with the label.
        self.models = (
            {"Labels": {MODELS_LABEL: "true"}, "Internal": True} if models is None else models
        )
        self.subnets = {
            "guards": ["172.20.0.0/16"],
            "default": ["172.21.0.0/16"],
            "models": ["172.22.0.0/16"],
        }

    async def inspect(self, name: str) -> dict[str, Any]:
        if name != "worker-host":
            raise DockerError(404, "No such container")
        networks = {net: {"IPAddress": address} for net, address in self.attached.items()}
        return {"NetworkSettings": {"Networks": networks}}

    async def network_subnets(self, name: str) -> list[str]:
        return self.subnets[name]

    async def network(self, name: str) -> dict[str, Any]:
        assert name == "models"
        return self.models


def path_of(docker: Networks, hostname: str = "worker-host") -> ModelPath:
    return asyncio.run(
        model_path(
            docker,  # type: ignore[arg-type]
            guard_image="guard:test",
            network="models",
            port=8081,
            hostname=hostname,
            denied_networks=("guards", "default", "models"),
        )
    )


def test_the_path_is_the_workers_address_on_its_network_and_denies_every_other_network() -> None:
    path = path_of(Networks({"default": "172.21.0.5", "models": "172.22.0.3"}))

    assert path.address == ipaddress.IPv4Address("172.22.0.3")
    assert path.port == 8081
    # The models network holds the worker's address: the guards' rules keep claims apart on it.
    assert path.deny == (
        *FIXED_DENY,
        ipaddress.ip_network("172.20.0.0/16"),
        ipaddress.ip_network("172.21.0.0/16"),
    )


@pytest.mark.parametrize(
    "attached", [{"default": "172.21.0.5"}, {"models": ""}, {"models": "fd00::3"}]
)
def test_a_worker_without_an_ipv4_address_on_the_network_has_no_path(
    attached: dict[str, str],
) -> None:
    with pytest.raises(SandboxError, match="no IPv4 address on the network models"):
        path_of(Networks(attached))


# The CPUs of the Docker host, read once at the start


class Host:
    """Docker's answer about itself."""

    def __init__(self, info: dict[str, Any]) -> None:
        self.answer = info

    async def info(self) -> dict[str, Any]:
        return self.answer


def check_cpus_of(info: dict[str, Any], cpus: float) -> None:
    asyncio.run(check_cpus(Host(info), cpus))  # type: ignore[arg-type]


@pytest.mark.parametrize("cpus", [0.01, 7.9999999999, 8.0])
def test_cpus_up_to_the_docker_hosts_pass(cpus: float) -> None:
    check_cpus_of({"NCPU": 8}, cpus)


@pytest.mark.parametrize("cpus", [8.01, 64.0])
def test_cpus_past_the_docker_hosts_are_refused_by_the_settings_name(cpus: float) -> None:
    """Docker would refuse each container of the kind, at each claim."""
    refusal = f"CLAUDE_CODE_CPUS must be at most 8, the Docker host's CPUs, got {cpus:g}"
    with pytest.raises(ConfigError, match=re.escape(refusal)):
        check_cpus_of({"NCPU": 8}, cpus)


@pytest.mark.parametrize("info", [{}, {"NCPU": "8"}, {"NCPU": 0}, {"NCPU": True}])
def test_a_docker_that_does_not_say_its_cpus_stops_the_start(info: dict[str, Any]) -> None:
    with pytest.raises(SandboxError, match="Docker did not say how many CPUs its host has"):
        check_cpus_of(info, 1.0)


@pytest.mark.parametrize(
    "models",
    [
        {"Labels": {}, "Internal": True},
        {"Labels": None, "Internal": True},
        {"Labels": {MODELS_LABEL: "false"}, "Internal": True},
        {"Internal": True},
    ],
)
def test_a_models_network_without_its_label_has_no_path(models: dict[str, Any]) -> None:
    """Unlabelled, a worker of another kind would not deny it to its scoped calls."""
    with pytest.raises(SandboxError, match=f"no label {MODELS_LABEL}=true"):
        path_of(Networks({"models": "172.22.0.3"}, models))


@pytest.mark.parametrize("internal", [False, None, "true"])
def test_a_models_network_that_is_not_internal_has_no_path(internal: object) -> None:
    models = {"Labels": {MODELS_LABEL: "true"}, "Internal": internal}
    with pytest.raises(SandboxError, match="is not internal"):
        path_of(Networks({"models": "172.22.0.3"}, models))


def test_a_worker_whose_container_is_not_found_has_no_path() -> None:
    with pytest.raises(SandboxError, match="cannot be inspected"):
        path_of(Networks({"models": "172.22.0.3"}), hostname="not-a-container")


# The session


def session_file(run: Run, session: uuid.UUID = SESSION) -> Path:
    path = run.root / str(JOB) / ".home/.claude/projects/-workspace" / f"{session}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("{}\n")
    return path


def test_a_later_start_resumes_the_recorded_session_when_its_file_is_there(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events)
    (run.root / str(JOB)).mkdir(parents=True)
    session_file(run)

    run.go(steps=[started()])

    assert run.docker.body["Cmd"][-2:] == ["--resume", str(SESSION)]
    assert run.writer.payload(StepKind.CONTAINER_STARTED)["resume"] is True
    assert run.prompt == CONTINUE
    # What the session cannot know: its new container holds only the workspace.
    assert "/tmp is empty and no process is left running" in CONTINUE  # noqa: S108


def test_a_later_start_without_the_session_file_starts_it_again_with_the_task(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events)

    run.go({"prompt": "Build it."}, steps=[started()])

    assert run.docker.body["Cmd"][-2:] == ["--session-id", str(SESSION)]
    payload = run.writer.payload(StepKind.CONTAINER_STARTED)
    assert (payload["session_id"], payload["resume"]) == (str(SESSION), False)
    assert run.prompt == "Build it."


def test_a_file_for_another_session_does_not_count(tmp_path: Path, events: list[str]) -> None:
    run = a_run(tmp_path, events)
    (run.root / str(JOB)).mkdir(parents=True)
    session_file(run, uuid.uuid4())

    run.go(steps=[started()])

    assert run.docker.body["Cmd"][-2:] == ["--session-id", str(SESSION)]


# A run that ended before its claim did

# How an earlier claim's run ended with the coding agent's success.
SUCCEEDED_END = {
    "container": "c",
    "ended": "finished",
    "exit_code": 0,
    "oom_killed": False,
    "is_error": False,
    "result": "done",
    "lines_skipped": 0,
}


def ended(seq: int = 2, **changed: Any) -> Step:
    """The `container_ended` step of the claim of epoch 2, with `changed` in its payload."""
    return Step(JOB, seq, StepKind.CONTAINER_ENDED, {**SUCCEEDED_END, **changed}, 2, NOW)


def test_a_takeover_after_a_run_that_succeeded_finishes_the_job_and_starts_nothing(
    tmp_path: Path, events: list[str]
) -> None:
    """The worker stopped between the run's end step and the job's status: nothing is left to do."""
    run = a_run(tmp_path, events)
    (run.root / str(JOB)).mkdir(parents=True)
    session_file(run)

    outcome = run.go(steps=[started(), ended()])

    assert outcome == Outcome(JobStatus.SUCCEEDED)
    # Older claims' containers go first; then nothing is written or started.
    assert events == ["list"]
    assert run.writer.steps == []


def test_a_takeover_after_a_run_that_succeeded_finishes_the_job_though_it_is_cancelled(
    tmp_path: Path, events: list[str]
) -> None:
    """Read before the halt: the run ended, so a cancel has nothing left to end."""
    run = a_run(tmp_path, events)
    run.halt.set(HaltReason.CANCELLED)

    outcome = run.go(steps=[started(), ended()])

    assert outcome == Outcome(JobStatus.SUCCEEDED)
    assert events == ["list"]


@pytest.mark.parametrize(
    "changed",
    [
        {"exit_code": 1},
        {"is_error": True},
        {"is_error": None, "result": None},
        {"ended": "stopped", "exit_code": None, "oom_killed": None},
        {"ended": "deadline"},
    ],
)
def test_a_takeover_after_a_run_that_did_not_succeed_starts_the_container_again(
    tmp_path: Path, events: list[str], changed: dict[str, Any]
) -> None:
    run = a_run(tmp_path, events)

    outcome = run.go(steps=[started(), ended(**changed)])

    assert outcome == Outcome(JobStatus.SUCCEEDED)
    assert "create" in events


def test_a_later_start_after_a_run_that_succeeded_is_what_counts(
    tmp_path: Path, events: list[str]
) -> None:
    """Only the last start's end decides: a start after it was not finished."""
    run = a_run(tmp_path, events)
    later = dataclasses.replace(started(), seq=3)

    run.go(steps=[started(), ended(), later])

    assert "create" in events


# What ends a start


@pytest.mark.parametrize(
    "spec",
    [
        {"prompt": "x", "scope": [{"host": "lab.example"}]},
        {"prompt": "x", "system": "be brief"},
        {"prompt": "x", "needs_approval": ["run_shell"]},
        {"prompt": "x", "files": {".runtime/prompt": "planted"}},
        {"prompt": "x", "files": {".home/.claude/x": "planted"}},
        {"prompt": "x", "model": "--help"},
    ],
)
def test_a_spec_the_api_refuses_for_the_kind_fails_before_anything_starts(
    tmp_path: Path, events: list[str], spec: dict[str, Any]
) -> None:
    run = a_run(tmp_path, events)
    with pytest.raises(ValidationError) as api:
        JobSubmission.model_validate({**spec, "kind": "claude_code"})
    # The API's text, after pydantic's own prefix.
    reason = api.value.errors()[0]["msg"].removeprefix("Value error, ")

    with pytest.raises(JobFailed) as failed:
        run.go(spec)

    assert str(failed.value) == f"the job's spec does not fit its kind: {reason}"
    assert events == []
    assert not run.root.exists()


def test_a_deadline_already_past_creates_no_container(tmp_path: Path, events: list[str]) -> None:
    run = a_run(tmp_path, events)

    with pytest.raises(Halted) as halted:
        run.go(left=0.0)

    assert halted.value.reason is HaltReason.DEADLINE
    assert "create" not in events


def test_a_claude_code_claim_s_lease_counts_from_the_claim_s_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: list[str]
) -> None:
    """The claim was sent a lease ago: the job's lease is over before anything starts.

    Counted from when the claim came back instead, the worker's deadline would
    be later than the database's, and the container would outlive the lease (ADR 0057).
    """
    from runtime.worker import claude_code, held_job

    runner = ClaudeCode(
        FakeDocker(events),  # type: ignore[arg-type]
        CONFIG,
        volume="workspaces",
        user="10001:10001",
        path=PATH,
        proxy=ModelProxy(PROVIDER),
    )
    left: list[float] = []

    async def idle(*args: Any, **named: Any) -> None:
        await asyncio.Event().wait()

    async def run_held(
        engine: Any, job: Job, lease: Lease, stop: Any, halt: Halt, body: Any, **named: Any
    ) -> JobStatus:
        left.append(lease.remaining())
        lease.check()
        return JobStatus.SUCCEEDED

    monkeypatch.setattr(held_job, "keep_renewing", idle)
    monkeypatch.setattr(held_job, "watch_cancel", idle)
    monkeypatch.setattr(claude_code, "run_held", run_held)
    settings = AgentSettings(default_model="m", max_tokens=1, workspace_root=tmp_path)
    sent_at = time.monotonic() - settings.lease.total_seconds()

    status = asyncio.run(
        run_claude_code_job(None, runner, job(), settings, claimed_at=sent_at)  # type: ignore[arg-type]
    )

    assert left == [0.0]
    # The worker dropped the job: nothing was written, no container made.
    assert status is None
    assert "create" not in events


def test_a_job_halted_at_its_claim_loses_older_containers_before_its_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: list[str]
) -> None:
    """A claim that ends the job at once has removed an earlier claim's container first.

    Else the workspace would go, walked by path, beside a container that may still run.
    """
    from runtime.worker import claude_code

    labels = {LABEL: "1", JOB_LABEL: str(JOB), EPOCH_LABEL: "2", KIND_LABEL: "claude_code"}
    docker = FakeDocker(events, found=[{"Id": "older", "Labels": labels}])
    runner = ClaudeCode(
        docker,  # type: ignore[arg-type]
        CONFIG,
        volume="workspaces",
        user="10001:10001",
        path=PATH,
        proxy=ModelProxy(PROVIDER),
    )

    async def held(engine: Any, job: Job, run: Any, **named: Any) -> JobStatus | None:
        halt = Halt(JOB)
        halt.set(HaltReason.CANCELLED)
        lease = Lease(JOB, 3, timedelta(hours=1), claimed_at=0.0, clock=lambda: 1.0)
        status: JobStatus | None = await run(lease, halt)
        return status

    async def run_held(
        engine: Any, job: Job, lease: Lease, stop: Any, halt: Halt, body: Any, **named: Any
    ) -> JobStatus:
        with pytest.raises(Halted):
            await body(HeldJob(job, lease, halt, stop, Writer(events), []))  # type: ignore[arg-type]
        return JobStatus.CANCELLED

    def remove_workspace(root: Path, job_id: uuid.UUID) -> None:
        events.append("remove workspace")

    monkeypatch.setattr(claude_code, "hold", held)
    monkeypatch.setattr(claude_code, "run_held", run_held)
    monkeypatch.setattr(claude_code, "remove_workspace", remove_workspace)
    settings = AgentSettings(default_model="m", max_tokens=1, workspace_root=tmp_path)

    status = asyncio.run(run_claude_code_job(None, runner, job(), settings))  # type: ignore[arg-type]

    assert status is JobStatus.CANCELLED
    assert events == ["list", "remove older", "remove workspace"]


@pytest.mark.parametrize("takeovers", [0, 1])
def test_the_claim_failpoint_fires_before_the_held_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: list[str], takeovers: int
) -> None:
    """Only on a job never taken over: the worker that takes it over gets past it."""
    from runtime.worker import claude_code

    runner = ClaudeCode(
        FakeDocker(events),  # type: ignore[arg-type]
        CONFIG,
        volume="workspaces",
        user="10001:10001",
        path=PATH,
        proxy=ModelProxy(PROVIDER),
    )

    async def held(engine: Any, job: Job, run: Any, **named: Any) -> JobStatus | None:
        lease = Lease(JOB, 3, timedelta(hours=1), claimed_at=0.0, clock=lambda: 1.0)
        status: JobStatus | None = await run(lease, Halt(JOB))
        return status

    async def run_held(
        engine: Any, job: Job, lease: Lease, stop: Any, halt: Halt, body: Any, **named: Any
    ) -> JobStatus:
        events.append("run")
        return JobStatus.QUEUED

    monkeypatch.setattr(claude_code, "hold", held)
    monkeypatch.setattr(claude_code, "run_held", run_held)
    points = Failpoints("after_claim", crash=lambda: events.append("failpoint"))
    settings = AgentSettings(
        default_model="m", max_tokens=1, workspace_root=tmp_path, failpoints=points
    )
    taken = dataclasses.replace(job(), takeovers=takeovers)

    asyncio.run(run_claude_code_job(None, runner, taken, settings))  # type: ignore[arg-type]

    assert events == (["failpoint", "run"] if takeovers == 0 else ["run"])


@pytest.mark.parametrize("keep", [False, True])
def test_the_keep_setting_leaves_an_older_claims_container_and_still_removes_its_own(
    tmp_path: Path, events: list[str], keep: bool
) -> None:
    labels = {LABEL: "1", JOB_LABEL: str(JOB), EPOCH_LABEL: "2", KIND_LABEL: "claude_code"}
    config = dataclasses.replace(CONFIG, keep_older=keep)
    run = a_run(tmp_path, events, config=config, found=[{"Id": "older", "Labels": labels}])

    assert run.go() == Outcome(JobStatus.SUCCEEDED)

    older = ["list", "remove older"]
    assert events[:2] == (["step container_started", "time"] if keep else older)
    # Its own container and guard go at its end either way.
    assert events[-3:] == [f"remove {NAME}", f"remove {GUARD}", "step container_ended"]


def test_a_failed_removal_of_earlier_containers_drops_the_job_and_writes_nothing(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, refuse={"list": SandboxError("Docker could not be reached")})

    with pytest.raises(Dropped, match="earlier containers were not removed"):
        run.go()

    assert run.writer.steps == []
    assert "create" not in events


@pytest.mark.parametrize("call", ["created", "attach", "start", "wait", "inspect"])
def test_a_request_docker_refuses_fails_the_job_after_the_removal(
    tmp_path: Path, events: list[str], call: str, caplog: pytest.LogCaptureFixture
) -> None:
    run = a_run(tmp_path, events, refuse={call: DockerError(404, "No such image: secret-x")})

    with pytest.raises(JobFailed) as failed:
        run.go()

    # Docker's own words name images, volumes and paths: they go to the log only.
    assert str(failed.value) == "Docker refused the job's container (status 404)"
    assert "secret-x" not in json.dumps([payload for _, payload in run.writer.steps])
    (logged,) = [
        r for r in caplog.records if r.getMessage() == "Docker refused the job's container"
    ]
    assert logged.levelno == logging.WARNING and "secret-x" in logged.__dict__["error"]
    assert events[-3:] == [f"remove {NAME}", f"remove {GUARD}", "step container_ended"]
    assert run.writer.payload(StepKind.CONTAINER_ENDED)["ended"] == "docker"


@pytest.mark.parametrize(
    ("call", "error"),
    [
        ("created", DockerError(500, "server error")),
        ("start", SandboxError("Docker did not answer the start in 10 s")),
        ("wait", SandboxError("Docker could not be reached")),
        ("inspect", DockerError(503, "busy")),
    ],
)
def test_a_docker_failure_that_may_pass_drops_the_job_after_the_removal(
    tmp_path: Path, events: list[str], call: str, error: SandboxError
) -> None:
    run = a_run(tmp_path, events, refuse={call: error})

    with pytest.raises(Dropped, match="Docker failed during the job's container"):
        run.go()

    assert events[-2:] == [f"remove {NAME}", f"remove {GUARD}"]
    assert [kind for kind, _ in run.writer.steps] == [StepKind.CONTAINER_STARTED]


def test_a_frame_docker_did_not_send_drops_the_job(tmp_path: Path, events: list[str]) -> None:
    run = a_run(tmp_path, events)
    run.docker.stdout = b""
    run.docker.stderr = b""
    real_start = run.docker.start

    async def start(name: str) -> None:
        await real_start(name)
        if name == NAME:
            run.docker._attached[0].put_nowait(b"\x07\x00\x00\x00\x00\x00\x00\x01x")

    run.docker.start = start  # type: ignore[method-assign]
    run.docker.runs = True
    with pytest.raises(Dropped, match="not a frame header"):
        run.go()


def test_a_removal_that_fails_at_the_end_still_leaves_the_outcome(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, refuse={"remove": DockerError(500, "busy")})

    assert run.go() == Outcome(JobStatus.SUCCEEDED)
    assert run.writer.payload(StepKind.CONTAINER_ENDED)["ended"] == "finished"
    # The workspace is left for the sweep, which removes the container first.
    assert run.runner.left_behind(JOB, 3)
    assert not run.runner.left_behind(JOB, 3)


def test_a_removal_that_succeeds_leaves_nothing_behind(tmp_path: Path, events: list[str]) -> None:
    run = a_run(tmp_path, events)

    assert run.go() == Outcome(JobStatus.SUCCEEDED)
    assert not run.runner.left_behind(JOB, 3)


# The worker's own kill


async def when_running(run: Run) -> None:
    async with asyncio.timeout(5):
        while "start" not in run.events:  # noqa: ASYNC110 - the fake has no event for it
            await asyncio.sleep(0.01)


def test_a_stop_removes_the_container_then_releases_the_job(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, runs=True)

    async def stop(run: Run) -> None:
        await when_running(run)
        run.stop.set()

    assert run.go(during=stop) == Outcome(JobStatus.QUEUED)
    assert events[-3:] == [f"remove {NAME}", f"remove {GUARD}", "step container_ended"]
    assert run.writer.payload(StepKind.CONTAINER_ENDED)["ended"] == "stopped"


@pytest.mark.parametrize("reason", list(HaltReason))
def test_a_halt_removes_the_container_then_says_why_it_ended(
    tmp_path: Path, events: list[str], reason: HaltReason
) -> None:
    run = a_run(tmp_path, events, runs=True)

    async def halt(run: Run) -> None:
        await when_running(run)
        run.halt.set(reason)

    with pytest.raises(Halted):
        run.go(during=halt)

    assert events[-3:] == [f"remove {NAME}", f"remove {GUARD}", "step container_ended"]
    assert run.writer.payload(StepKind.CONTAINER_ENDED)["ended"] == reason.value


def test_a_lost_lease_removes_the_container_and_writes_no_end(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, runs=True)

    async def lose(run: Run) -> None:
        await when_running(run)
        run.lease.mark_lost()

    with pytest.raises(LeaseLost):
        run.go(during=lose)

    assert events[-2:] == [f"remove {NAME}", f"remove {GUARD}"]
    assert [kind for kind, _ in run.writer.steps] == [StepKind.CONTAINER_STARTED]


# The claim's model calls (ADR 0048)


def claim_of(run: Run) -> Any:
    (state,) = run.proxy.claims.values()
    return state


@pytest.mark.parametrize(
    "error",
    [JobFailed("the coding agent's calls were refused 100 times"), Dropped("gone")],
)
def test_a_model_call_that_ends_the_claim_removes_the_container_and_says_why(
    tmp_path: Path, events: list[str], error: Exception
) -> None:
    run = a_run(tmp_path, events, runs=True)

    async def refused(run: Run) -> None:
        await when_running(run)
        claim_of(run).fail(error)

    with pytest.raises(type(error), match=str(error)):
        run.go(during=refused)

    assert events[-3:] == [f"remove {NAME}", f"remove {GUARD}", "step container_ended"]
    assert run.writer.payload(StepKind.CONTAINER_ENDED)["ended"] == "proxy"
    assert run.proxy.claims == {}


def test_a_watch_of_the_run_that_fails_ends_the_claim_in_that_step(
    tmp_path: Path, events: list[str]
) -> None:
    """The container's removal takes a while. No call of its starts in it."""
    run = a_run(tmp_path, events, runs=True)
    next_turn: list[Refused | None] = []
    fails = asyncio.Event()

    async def wait_lost() -> None:
        await fails.wait()
        asyncio.get_running_loop().call_soon(lambda: next_turn.append(claim_of(run).ended()))
        raise RuntimeError("no timer")

    async def fail(run: Run) -> None:
        await when_running(run)
        fails.set()

    run.lease.wait_lost = wait_lost  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="no timer"):
        run.go(during=fail)

    assert [ended and ended.status for ended in next_turn] == [503]
    assert events[-2:] == [f"remove {NAME}", f"remove {GUARD}"]


def test_no_call_of_the_claim_starts_once_the_coding_agent_has_ended(
    tmp_path: Path, events: list[str]
) -> None:
    """Asked at the first step after its exit: the container's removal comes later."""
    run = a_run(tmp_path, events)
    inspect, seen = run.docker.inspect, []

    async def inspected(name: str) -> dict[str, Any]:
        seen.append(claim_of(run).ended())
        return await inspect(name)

    run.docker.inspect = inspected  # type: ignore[method-assign]
    assert run.go() == Outcome(JobStatus.SUCCEEDED)
    assert [ended and ended.status for ended in seen] == [503]


@pytest.mark.parametrize("fails", [False, True])
def test_no_call_of_the_claim_starts_once_its_container_is_removed(
    fails: bool, tmp_path: Path, events: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker removes it for the workspace's size: no other end comes first. Asked as each
    removal starts: its guard's comes after the container's, and can take a while. A container
    whose removal fails can go on calling."""
    monkeypatch.setattr(sandboxed, "workspace_size", hangs_after(1, []))
    config = limits(measure_within=0.2, watch_interval=0.05)
    run = a_run(tmp_path, events, runs=True, config=config)
    remove, seen = run.docker.remove, []

    async def removed(name: str) -> None:
        ended = claim_of(run).ended()
        seen.append((name, ended and ended.status))
        if fails and name == NAME:
            raise SandboxError("no answer")
        await remove(name)

    run.docker.remove = removed  # type: ignore[method-assign]
    with pytest.raises(JobFailed, match="cannot be measured"):
        run.go()

    assert seen == [(NAME, None), (GUARD, 503)]


def test_a_model_call_that_fails_the_job_hands_its_tokens_to_the_failure(
    tmp_path: Path, events: list[str]
) -> None:
    """A response whose step was refused: its tokens reach the write that fails the job."""
    run = a_run(tmp_path, events, runs=True)
    error = JobFailed("the database refused a write", tokens=37)

    async def refused(run: Run) -> None:
        await when_running(run)
        claim_of(run).fail(error)

    with pytest.raises(JobFailed) as failed:
        run.go(during=refused)

    assert failed.value.tokens == 37


def test_a_failure_whose_end_step_is_refused_too_keeps_the_calls_tokens(
    tmp_path: Path, events: list[str]
) -> None:
    """The database refuses the `container_ended` step as well: the failure that takes the
    call's place still carries the call's tokens."""
    run = a_run(tmp_path, events, runs=True)
    write = run.writer.append

    async def refusing(kind: StepKind, payload: dict[str, Any], *, tokens: int = 0) -> None:
        if kind is StepKind.CONTAINER_ENDED:
            raise JobFailed("the database refused a write")
        await write(kind, payload, tokens=tokens)

    run.writer.append = refusing  # type: ignore[method-assign]

    async def refused(run: Run) -> None:
        await when_running(run)
        claim_of(run).fail(JobFailed("the database refused a write", tokens=37))

    with pytest.raises(JobFailed) as failed:
        run.go(during=refused)

    assert failed.value.tokens == 37
    assert [kind for kind, _ in run.writer.steps] == [StepKind.CONTAINER_STARTED]


@pytest.mark.parametrize("error", [LeaseLost(JOB, 3), StoreUnreachable("the store")])
def test_a_model_call_that_lost_the_lease_or_the_store_writes_no_end(
    tmp_path: Path, events: list[str], error: Exception
) -> None:
    run = a_run(tmp_path, events, runs=True)

    async def lost(run: Run) -> None:
        await when_running(run)
        claim_of(run).fail(error)

    with pytest.raises(type(error)):
        run.go(during=lost)

    assert events[-2:] == [f"remove {NAME}", f"remove {GUARD}"]
    assert [kind for kind, _ in run.writer.steps] == [StepKind.CONTAINER_STARTED]


def test_a_halt_first_seen_by_a_runtime_tool_call_removes_the_container_and_says_why(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, runs=True)

    async def halted(run: Run) -> None:
        await when_running(run)
        claim_of(run).fail(Halted(HaltReason.CANCELLED))

    with pytest.raises(Halted) as raised:
        run.go(during=halted)

    assert raised.value.reason is HaltReason.CANCELLED
    assert events[-3:] == [f"remove {NAME}", f"remove {GUARD}", "step container_ended"]
    assert run.writer.payload(StepKind.CONTAINER_ENDED)["ended"] == "cancelled"
    assert run.proxy.claims == {}


# A budget refusal ends the claim, whatever else ends it at the same moment

OVER = "the token budget does not cover the next model call: 990 of 1000 tokens used"
# What the coding agent prints after the refusal's 400.
REFUSED = INIT + b"\n" + result_line(is_error=True, text="API Error: 400") + b"\n"


def refuse_for_the_budget(run: Run) -> None:
    claim_of(run).out_of_budget(OVER)


def failed_for_the_budget(run: Run, during: Any = None, **go: Any) -> None:
    with pytest.raises(JobFailed) as failed:
        run.go(during=during, **go)
    assert str(failed.value) == OVER
    assert run.writer.payload(StepKind.CONTAINER_ENDED)["ended"] == "budget"
    assert run.proxy.claims == {}


def test_a_budget_refusal_while_the_container_runs_removes_it_and_fails_the_job(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, runs=True)

    async def refused(run: Run) -> None:
        await when_running(run)
        refuse_for_the_budget(run)

    failed_for_the_budget(run, refused)
    assert events[-3:] == [f"remove {NAME}", f"remove {GUARD}", "step container_ended"]


class EndsAsItIsRefused(ClaudeCode):
    """The coding agent exits on the refusal: its run ends in the step that refuses."""

    async def _watched(self, workspace: Path, run: Any) -> Any:
        ran = await super()._watched(workspace, run)
        (state,) = self.proxy.claims.values()
        state.out_of_budget(OVER)
        return ran


@pytest.mark.parametrize("stdout", [GOOD, REFUSED])
def test_a_container_that_ends_as_its_call_is_refused_fails_the_job_for_the_budget(
    tmp_path: Path, events: list[str], stdout: bytes
) -> None:
    """Its own result, a success or the coding agent's error, does not decide."""
    run = a_run(tmp_path, events, kind=EndsAsItIsRefused, stdout=stdout)
    failed_for_the_budget(run)


def test_a_stop_at_the_moment_of_a_budget_refusal_fails_the_job(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, runs=True)

    async def both(run: Run) -> None:
        await when_running(run)
        refuse_for_the_budget(run)
        run.stop.set()

    failed_for_the_budget(run, both)


@pytest.mark.parametrize("reason", list(HaltReason))
def test_a_halt_at_the_moment_of_a_budget_refusal_fails_the_job_for_the_budget(
    tmp_path: Path, events: list[str], reason: HaltReason
) -> None:
    """A halted claim refuses every later call: the budget's refusal came first."""
    run = a_run(tmp_path, events, runs=True)

    async def both(run: Run) -> None:
        await when_running(run)
        refuse_for_the_budget(run)
        run.halt.set(reason)

    failed_for_the_budget(run, both)


def test_a_call_failure_at_the_moment_of_a_budget_refusal_fails_the_job_for_the_budget(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, runs=True)

    async def both(run: Run) -> None:
        await when_running(run)
        refuse_for_the_budget(run)
        claim_of(run).fail(JobFailed("the coding agent's calls were refused 100 times"))

    failed_for_the_budget(run, both)


class FailsAsItIsRefused(ClaudeCode):
    """Docker fails the run in the step that refuses its call."""

    async def _watched(self, workspace: Path, run: Any) -> Any:
        await super()._watched(workspace, run)
        (state,) = self.proxy.claims.values()
        state.out_of_budget(OVER)
        raise DockerError(409, "conflict")


def test_a_docker_refusal_at_the_moment_of_a_budget_refusal_fails_the_job_for_the_budget(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, kind=FailsAsItIsRefused)
    failed_for_the_budget(run)


@pytest.mark.parametrize("error", [LeaseLost(JOB, 3), StoreUnreachable("the store")])
def test_a_lost_lease_or_store_beside_a_budget_refusal_writes_no_end(
    tmp_path: Path, events: list[str], error: Exception
) -> None:
    run = a_run(tmp_path, events, runs=True)

    async def both(run: Run) -> None:
        await when_running(run)
        refuse_for_the_budget(run)
        claim_of(run).fail(error)

    with pytest.raises(type(error)):
        run.go(during=both)
    assert [kind for kind, _ in run.writer.steps] == [StepKind.CONTAINER_STARTED]


def test_a_lease_lost_after_a_budget_refusal_writes_no_end(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, runs=True)

    async def both(run: Run) -> None:
        await when_running(run)
        refuse_for_the_budget(run)
        run.lease.mark_lost()

    with pytest.raises(LeaseLost):
        run.go(during=both)
    assert [kind for kind, _ in run.writer.steps] == [StepKind.CONTAINER_STARTED]


def test_a_lease_lost_while_the_calls_end_after_a_budget_refusal_writes_no_end(
    tmp_path: Path, events: list[str]
) -> None:
    """The refusal ended the race; the lease is lost after it: the loss is raised."""
    run = a_run(tmp_path, events, runs=True)

    async def lost_in_the_close(run: Run) -> None:
        await when_running(run)
        state = claim_of(run)
        close = state.close

        async def closing() -> None:
            run.lease.mark_lost()
            await close()

        state.close = closing
        refuse_for_the_budget(run)

    with pytest.raises(LeaseLost):
        run.go(during=lost_in_the_close)
    assert [kind for kind, _ in run.writer.steps] == [StepKind.CONTAINER_STARTED]


def test_the_claims_model_calls_end_before_its_end_is_written(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, runs=True)

    async def a_call() -> None:
        await asyncio.sleep(0.2)
        events.append("call ended")

    async def halted(run: Run) -> None:
        await when_running(run)
        claim_of(run).spawn(a_call())
        run.halt.set(HaltReason.CANCELLED)

    with pytest.raises(Halted):
        run.go(during=halted)

    assert events[-4:] == [
        f"remove {NAME}",
        f"remove {GUARD}",
        "call ended",
        "step container_ended",
    ]


def test_a_finished_claims_model_calls_end_before_its_end_is_written(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events)

    async def a_call() -> None:
        await asyncio.sleep(0.2)
        events.append("call ended")

    register = run.proxy.register

    def calling(running: HeldJob, model: str, **more: Any) -> ClaimState:
        # A call starts as soon as the claim is known to the proxy.
        state = register(running, model, **more)
        state.spawn(a_call())
        return state

    run.proxy.register = calling  # type: ignore[method-assign]
    outcome = run.go()

    assert outcome == Outcome(JobStatus.SUCCEEDED)
    assert events.index("call ended") < events.index("step container_ended")


def test_a_lease_lost_just_before_the_container_leaves_no_run_behind(
    tmp_path: Path, events: list[str]
) -> None:
    """Nothing is started, and no run is made that is never awaited."""
    run = a_run(tmp_path, events)

    def lose(run: Run) -> None:
        run.lease.mark_lost()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(LeaseLost):
            run.go(at_time_left=lose)
        # An unawaited coroutine is reported when it is collected.
        gc.collect()

    assert not [w for w in caught if "never awaited" in str(w.message)]
    # Lost at the read of the time for the guard: no guard either.
    assert events == ["list", "step container_started", "time"]


def test_a_create_in_flight_is_answered_before_the_removal(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, runs=True, create_takes=0.3)

    async def stop(run: Run) -> None:
        async with asyncio.timeout(5):
            while "create" not in run.events:  # noqa: ASYNC110 - the fake has no event for it
                await asyncio.sleep(0.01)
        run.stop.set()

    assert run.go(during=stop) == Outcome(JobStatus.QUEUED)
    assert events[-5:] == [
        "create",
        "created",
        f"remove {NAME}",
        f"remove {GUARD}",
        "step container_ended",
    ]


def test_a_create_that_fails_after_a_stop_is_read_and_logged(
    tmp_path: Path, events: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    refused = DockerError(500, "server error")
    run = a_run(tmp_path, events, runs=True, create_takes=0.3, refuse={"created": refused})

    async def stop(run: Run) -> None:
        async with asyncio.timeout(5):
            while "create" not in run.events:  # noqa: ASYNC110 - the fake has no event for it
                await asyncio.sleep(0.01)
        run.stop.set()

    with caplog.at_level(logging.WARNING):
        assert run.go(during=stop) == Outcome(JobStatus.QUEUED)
        # A future whose error nobody read is reported when it is collected.
        gc.collect()

    assert not [r for r in caplog.records if "never retrieved" in r.getMessage()]
    (logged,) = [r for r in caplog.records if r.getMessage() == "job container create failed"]
    assert logged.levelno == logging.WARNING


def test_a_stop_before_the_container_starts_none(tmp_path: Path, events: list[str]) -> None:
    run = a_run(tmp_path, events)
    run.stop.set()

    assert run.go() == Outcome(JobStatus.QUEUED)
    assert events == []


def test_a_stop_at_the_claim_hands_the_job_back_though_docker_cannot_be_reached(
    tmp_path: Path, events: list[str]
) -> None:
    """A stopping worker does not drop the job over a Docker call it did not need."""
    run = a_run(tmp_path, events, refuse={"list": SandboxError("Docker could not be reached")})
    run.stop.set()

    assert run.go() == Outcome(JobStatus.QUEUED)
    assert events == []
    assert not run.root.exists()


# The outcome


def ran_with(tmp_path: Path, events: list[str], **docker: Any) -> tuple[Run, str | None]:
    run = a_run(tmp_path, events, **docker)
    try:
        run.go()
    except JobFailed as failed:
        return run, str(failed)
    return run, None


@pytest.mark.parametrize(
    ("docker", "reason"),
    [
        ({"exit_code": 1, "stderr": b"boom"}, "the coding agent ended with exit status 1: boom"),
        ({"stdout": result_line(is_error=True, text="it broke") + b"\n"}, "it broke"),
        (
            {"stdout": result_line(is_error="false") + b"\n"},
            "the coding agent's result does not say is_error is false",
        ),
        (
            {"stdout": json.dumps({"type": "result", "result": "done"}).encode() + b"\n"},
            "the coding agent's result does not say is_error is false",
        ),
        ({"stdout": INIT + b"\n"}, "the coding agent ended without a result (exit status 0)"),
        ({"exit_code": 137, "oom": True, "stdout": b""}, "ran out of memory"),
    ],
)
def test_only_exit_0_with_a_result_that_is_not_an_error_succeeds(
    tmp_path: Path, events: list[str], docker: dict[str, Any], reason: str
) -> None:
    _, failed = ran_with(tmp_path, events, **docker)
    assert failed is not None and reason in failed


def test_a_result_text_that_cannot_be_stored_does_not_fail_the_job(
    tmp_path: Path, events: list[str]
) -> None:
    run, failed = ran_with(tmp_path, events, stdout=result_line(text="nul \x00 here") + b"\n")

    assert failed is None
    assert run.writer.payload(StepKind.CONTAINER_ENDED)["result"] == (
        "the result cannot be stored as text"
    )


def test_an_oom_kill_is_in_the_end_step(tmp_path: Path, events: list[str]) -> None:
    run, failed = ran_with(tmp_path, events, exit_code=137, oom=True, stdout=b"")
    assert failed == "the coding agent's container ran out of memory"
    assert run.writer.payload(StepKind.CONTAINER_ENDED)["oom_killed"] is True


# The workspace limits


def limits(**changes: Any) -> ClaudeCodeConfig:
    return dataclasses.replace(CONFIG, **changes)


def test_a_workspace_over_its_limit_before_the_start_fails_with_no_container(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events, config=limits(workspace_limit=MIB))
    (run.root / str(JOB)).mkdir(parents=True)
    (run.root / str(JOB) / "big").write_bytes(b"b" * (2 * MIB))

    with pytest.raises(JobFailed) as failed:
        run.go()

    assert str(failed.value) == "the job's workspace holds more than its limit of 1.0 MiB"
    assert events == ["list"]
    assert run.writer.steps == []


def hangs_after(calls: int, seen: list[float]) -> Any:
    """A walk that measures 0 bytes `calls` times, then hangs until it is told to stop."""

    def walk(root: Path, bounds: Bounds) -> int:
        seen.append(bounds.deadline - time.monotonic())
        if len(seen) > calls:
            bounds.stop.wait(5)
        return 0

    return walk


def test_a_workspace_not_measurable_in_time_while_the_agent_runs_fails_the_job(
    tmp_path: Path, events: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[float] = []
    monkeypatch.setattr(sandboxed, "workspace_size", hangs_after(1, seen))
    run = a_run(tmp_path, events, runs=True, config=limits(measure_within=0.2, watch_interval=0.05))

    with pytest.raises(JobFailed) as failed:
        run.go()

    assert str(failed.value) == (
        "the job's workspace cannot be measured (the walk took more than 0.2 s)"
    )
    # Measured before the start, then once while it ran, each within this kind's time.
    assert len(seen) == 2 and all(0 < left <= 0.2 for left in seen)
    assert events[-3:] == [f"remove {NAME}", f"remove {GUARD}", "step container_ended"]
    assert run.writer.payload(StepKind.CONTAINER_ENDED)["ended"] == "workspace"


def test_a_stop_during_the_measurement_before_the_start_starts_nothing(
    tmp_path: Path, events: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[float] = []
    monkeypatch.setattr(sandboxed, "workspace_size", hangs_after(0, seen))
    run = a_run(tmp_path, events, config=limits(measure_within=5.0))

    async def stop(run: Run) -> None:
        async with asyncio.timeout(5):
            while not seen:  # noqa: ASYNC110 - the walk runs in a thread
                await asyncio.sleep(0.01)
        run.stop.set()

    started = time.monotonic()
    assert run.go(during=stop) == Outcome(JobStatus.QUEUED)
    assert time.monotonic() - started < 2
    assert "create" not in events and run.writer.steps == []


class SlowRemoval(FakeDocker):
    """A removal that takes a while, and says when it is done."""

    async def remove(self, name: str) -> None:
        await super().remove(name)
        await asyncio.sleep(0.3)
        self.events.append("removed")


class OverOnTheSecondLook(ClaudeCode):
    async def measure(self, workspace: Path) -> str | None:
        self.looks = getattr(self, "looks", 0) + 1
        return None if self.looks == 1 else "the job's workspace holds too much"


def test_a_measurement_that_fails_as_the_run_ends_is_not_reported_as_unread(
    tmp_path: Path, events: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    gate = asyncio.Event()

    class BreaksAsTheRunEnds(ClaudeCode):
        async def measure(self, workspace: Path) -> str | None:
            # The run and this measurement end in one turn of the loop.
            gate.set()
            raise RuntimeError("the walk broke")

    async def container() -> tuple[int, bool]:
        await gate.wait()
        return 0, False

    runner = BreaksAsTheRunEnds(
        FakeDocker(events),  # type: ignore[arg-type]
        limits(watch_interval=0.01),
        volume="workspaces",
        user="10001:10001",
        path=PATH,
        proxy=ModelProxy(PROVIDER),
    )

    with caplog.at_level(logging.ERROR):
        assert asyncio.run(runner._watched(tmp_path, container)) == (0, False)
        gc.collect()

    assert not [r for r in caplog.records if "never retrieved" in r.getMessage()]


def test_a_run_that_ends_during_a_measurement_is_returned_at_once(
    tmp_path: Path, events: list[str]
) -> None:
    """The measurement does not hold up the end: it is told to stop."""
    measuring = asyncio.Event()
    cancelled: list[bool] = []

    class NeverDone(ClaudeCode):
        async def measure(self, workspace: Path) -> str | None:
            measuring.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
            return None

    async def container() -> tuple[int, bool]:
        await measuring.wait()
        return 0, False

    runner = NeverDone(
        FakeDocker(events),  # type: ignore[arg-type]
        limits(watch_interval=0.01),
        volume="workspaces",
        user="10001:10001",
        path=PATH,
        proxy=ModelProxy(PROVIDER),
    )

    async def scenario() -> tuple[tuple[int, bool] | str, list[bool]]:
        async with asyncio.timeout(2):
            ran = await runner._watched(tmp_path, container)
        # One turn of the loop for the cancel to reach the measurement.
        await asyncio.sleep(0)
        return ran, list(cancelled)

    assert asyncio.run(scenario()) == ((0, False), [True])


def test_a_cancel_while_the_watcher_removes_the_container_waits_for_the_removal(
    tmp_path: Path, events: list[str]
) -> None:
    """Else the job could end, and its workspace go, beside a container still there."""
    docker = SlowRemoval(events, runs=True)
    run = Run(tmp_path, docker, events, limits(watch_interval=0.05), OverOnTheSecondLook)

    async def cancel(run: Run) -> None:
        await docker.removed.wait()
        run.halt.set(HaltReason.CANCELLED)

    with pytest.raises(Halted):
        run.go(during=cancel)

    assert events[-5:] == [
        f"remove {NAME}",
        "removed",
        f"remove {GUARD}",
        "removed",
        "step container_ended",
    ]


@pytest.mark.parametrize("cancel", ["stop", "halt"])
def test_a_cancel_while_a_run_that_ended_removes_its_container_waits_for_the_removal(
    tmp_path: Path, events: list[str], cancel: str
) -> None:
    """The run is in its own removal when the cancel lands: it still ends after it."""
    docker = SlowRemoval(events)

    async def meanwhile(run: Run) -> None:
        await docker.removed.wait()
        if cancel == "stop":
            run.stop.set()
        else:
            run.halt.set(HaltReason.CANCELLED)

    run = Run(tmp_path, docker, events)
    if cancel == "stop":
        assert run.go(during=meanwhile) == Outcome(JobStatus.QUEUED)
    else:
        with pytest.raises(Halted):
            run.go(during=meanwhile)

    assert events[-6:] == [
        "inspect",
        f"remove {NAME}",
        "removed",
        f"remove {GUARD}",
        "removed",
        "step container_ended",
    ]
    assert not run.runner.left_behind(JOB, 3)


# Reading the output


def transcript(*chunks: bytes) -> Transcript:
    read = Transcript(line_limit=64, tail_limit=8)
    for chunk in chunks:
        read.feed(chunk)
    read.close()
    return read


def test_the_last_result_line_is_kept() -> None:
    first = result_line(text="first") + b"\n"
    last = result_line(text="last")
    read = transcript(frame(1, b"not json\n" + first), frame(1, last))
    assert read.result is not None and read.result["result"] == "last"


def test_a_line_split_across_frames_is_read_whole() -> None:
    line = result_line(text="split")
    read = transcript(frame(1, line[:10]), frame(2, b"err"), frame(1, line[10:] + b"\n"))
    assert read.result is not None and read.result["result"] == "split"


def test_a_line_over_the_limit_is_skipped_and_counted() -> None:
    big = result_line(text="x" * 64) + b"\n"
    small = result_line(text="ok") + b"\n"
    assert len(small) - 1 <= 64 < len(big) - 1
    read = transcript(frame(1, big[:30]), frame(1, big[30:] + small))
    assert read.skipped == 1
    assert read.result is not None and read.result["result"] == "ok"


def test_a_line_of_exactly_the_limit_is_read() -> None:
    line = result_line(text="")
    line = result_line(text="y" * (64 - len(line)))
    assert len(line) == 64
    read = transcript(frame(1, line + b"\n"))
    assert read.skipped == 0 and read.result is not None


def test_the_end_of_stderr_is_kept_and_decoded() -> None:
    read = transcript(frame(2, b"start..."), frame(2, b"the end\xff"))
    assert read.stderr == "the end\ufffd"


def test_deep_nesting_is_not_a_result() -> None:
    read = Transcript()
    read.feed(frame(1, b"[" * 100_000 + b"\n"))
    read.close()
    assert read.result is None


def test_the_real_limit_is_one_mib() -> None:
    assert LINE_LIMIT == 1024 * 1024
    read = Transcript()
    read.feed(frame(1, result_line(text="z" * (100 * 1024)) + b"\n"))
    assert read.result is not None and read.skipped == 0


def test_a_result_after_skipped_lines_still_counts_them_in_a_failure() -> None:
    read = Transcript(line_limit=16)
    read.feed(frame(1, b"x" * 40 + b"\n"))
    read.close()
    reason = failure(0, False, read)
    assert reason == (
        "the coding agent ended without a result (exit status 0); 1 lines over 1 MiB skipped"
    )


def test_an_end_without_a_result_names_its_exit_status() -> None:
    # Docker can miss an out-of-memory kill: the exit status still shows it.
    assert failure(137, False, transcript()) == (
        "the coding agent ended without a result (exit status 137)"
    )
    skipped = transcript(frame(1, b"x" * 80 + b"\n"))
    assert failure(137, False, skipped) == (
        "the coding agent ended without a result (exit status 137); 1 lines over 1 MiB skipped"
    )


def test_an_oom_kill_docker_reports_comes_before_the_missing_result() -> None:
    assert failure(137, True, transcript()) == "the coding agent's container ran out of memory"


# A job the worker drops


class Unused:
    """An engine nothing may use: a dropped job writes nothing."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the engine was used: {name}")


def test_a_dropped_job_is_left_as_it_is() -> None:
    async def read(engine: Any, job_id: uuid.UUID) -> list[Step]:
        return []

    async def left(engine: Any, deadline: datetime) -> float:
        return 600.0

    async def body(running: HeldJob) -> Outcome:
        raise Dropped("Docker could not be reached")

    async def scenario() -> JobStatus | None:
        engine: Any = Unused()

        async def run(lease: Lease, halt: Halt) -> JobStatus:
            return await run_held(
                engine, job(), lease, asyncio.Event(), halt, body, read=read, time_left=left
            )

        return await hold(engine, job(), run, lease=timedelta(seconds=30), heartbeat=10.0)

    assert asyncio.run(scenario()) is None


class Ended:
    """The runner after a claim: whether that claim's container may still be there."""

    def __init__(self, left: bool = False) -> None:
        self.left = left

    def left_behind(self, job_id: uuid.UUID, lease_epoch: int) -> bool:
        assert (job_id, lease_epoch) == (JOB, 3)
        return self.left


def after_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: JobStatus | None, runner: Ended
) -> tuple[JobStatus | None, Path]:
    """Run the job with a hold that leaves it in `status`. Returns that and its workspace."""
    from runtime.worker import claude_code

    workspace = tmp_path / str(JOB)
    workspace.mkdir()

    async def held(*args: Any, **named: Any) -> JobStatus | None:
        return status

    monkeypatch.setattr(claude_code, "hold", held)
    settings = AgentSettings(default_model="m", max_tokens=1, workspace_root=tmp_path)
    return asyncio.run(run_claude_code_job(None, runner, job(), settings)), workspace  # type: ignore[arg-type]


def test_a_dropped_job_keeps_its_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    status, workspace = after_hold(tmp_path, monkeypatch, None, Ended())

    assert status is None
    assert workspace.is_dir()


def test_a_final_job_loses_its_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    status, workspace = after_hold(tmp_path, monkeypatch, JobStatus.FAILED, Ended())

    assert status is JobStatus.FAILED
    assert not workspace.exists()


class Asked(Ended):
    """An `Ended` that records whether it was asked."""

    def __init__(self) -> None:
        super().__init__()
        self.asked = False

    def left_behind(self, job_id: uuid.UUID, lease_epoch: int) -> bool:
        self.asked = True
        return super().left_behind(job_id, lease_epoch)


def test_a_hold_that_raises_still_asks_whether_the_container_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else the runner keeps the claim's container name for the worker's life."""
    from runtime.worker import claude_code

    workspace = tmp_path / str(JOB)
    workspace.mkdir()

    async def held(*args: Any, **named: Any) -> JobStatus | None:
        raise RuntimeError("the hold broke")

    monkeypatch.setattr(claude_code, "hold", held)
    settings = AgentSettings(default_model="m", max_tokens=1, workspace_root=tmp_path)
    runner = Asked()
    with pytest.raises(RuntimeError, match="the hold broke"):
        asyncio.run(run_claude_code_job(None, runner, job(), settings))  # type: ignore[arg-type]

    assert runner.asked
    assert workspace.is_dir()


def test_a_final_job_whose_container_may_still_be_there_keeps_its_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    status, workspace = after_hold(tmp_path, monkeypatch, JobStatus.SUCCEEDED, Ended(left=True))

    assert status is JobStatus.SUCCEEDED
    assert workspace.is_dir()
    assert any("left for the sweep" in r.getMessage() for r in caplog.records)


# Skills (ADR 0050)

SKILLS_VOLUME = "skills-volume"
WORKSPACE_MOUNT = {
    "Type": "volume",
    "Source": "workspaces",
    "Target": "/workspace",
    "ReadOnly": False,
    "VolumeOptions": {"NoCopy": True, "Subpath": str(JOB)},
}


def skill_mount(name: str) -> dict[str, Any]:
    return {
        "Type": "volume",
        "Source": SKILLS_VOLUME,
        "Target": f"/etc/claude-code/.claude/skills/{name}",
        "ReadOnly": True,
        "VolumeOptions": {"NoCopy": True, "Subpath": name},
    }


def with_skills(
    tmp_path: Path, events: list[str], *names: str, config: ClaudeCodeConfig = CONFIG
) -> Run:
    """A run on a worker with a skills volume that holds `names`, each with a SKILL.md."""
    root = tmp_path / "skills"
    root.mkdir()
    for name in names:
        (root / name).mkdir()
        (root / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {name}.\n---\n")
    config = dataclasses.replace(config, skills_volume=SKILLS_VOLUME, skills_root=root)
    return a_run(tmp_path, events, config=config)


def tools(body: dict[str, Any]) -> str:
    cmd: list[str] = body["Cmd"]
    return cmd[cmd.index("--tools") + 1]


def test_each_named_skill_is_mounted_read_only_beside_the_workspace_and_nothing_else(
    tmp_path: Path, events: list[str]
) -> None:
    run = with_skills(tmp_path, events, "hello", "other", "unnamed")

    run.go({"prompt": "x", "skills": ["other", "hello"]})

    body = run.docker.body
    assert body["HostConfig"]["Mounts"] == [
        WORKSPACE_MOUNT,
        skill_mount("other"),
        skill_mount("hello"),
    ]
    assert body["HostConfig"]["ReadonlyRootfs"] is True
    assert tools(body) == "Bash,Edit,Read,Write,Glob,Grep,Skill"


def test_a_job_without_skills_mounts_only_its_workspace_and_has_no_skill_tool(
    tmp_path: Path, events: list[str]
) -> None:
    """Its command is the one of a worker without skills."""
    run = with_skills(tmp_path, events, "hello")

    run.go()

    assert run.docker.body["HostConfig"]["Mounts"] == [WORKSPACE_MOUNT]
    assert tools(run.docker.body) == "Bash,Edit,Read,Write,Glob,Grep"
    assert run.writer.payload(StepKind.CONTAINER_STARTED)["skills"] == {}


def test_container_started_holds_each_skills_hash_on_a_first_and_a_resumed_start(
    tmp_path: Path, events: list[str]
) -> None:
    run = with_skills(tmp_path, events, "hello", "other")
    root = tmp_path / "skills"
    (root / "hello" / "run.sh").write_text("echo hello\n")
    spec = {"prompt": "x", "skills": ["hello", "other"]}
    hashes = {"hello": skill_hash(root / "hello"), "other": skill_hash(root / "other")}

    run.go(spec)
    first = run.writer.payload(StepKind.CONTAINER_STARTED)
    session = uuid.UUID(first["session_id"])
    session_file(run, session)
    again = Run(tmp_path, FakeDocker(events), events, run.runner.config)
    again.go(spec, steps=[started(session)])
    resumed = again.writer.payload(StepKind.CONTAINER_STARTED)

    assert (first["resume"], resumed["resume"]) == (False, True)
    assert first["skills"] == resumed["skills"] == hashes


def test_a_skill_changed_between_two_starts_has_its_new_hash_and_the_job_goes_on(
    tmp_path: Path, events: list[str]
) -> None:
    run = with_skills(tmp_path, events, "hello")
    spec = {"prompt": "x", "skills": ["hello"]}
    run.go(spec)
    before = run.writer.payload(StepKind.CONTAINER_STARTED)["skills"]["hello"]
    (tmp_path / "skills" / "hello" / "more.md").write_text("more")

    again = Run(tmp_path, FakeDocker(events), events, run.runner.config)
    outcome = again.go(spec, steps=[started()])

    after = again.writer.payload(StepKind.CONTAINER_STARTED)["skills"]["hello"]
    assert outcome == Outcome(JobStatus.SUCCEEDED)
    assert after != before
    assert after == skill_hash(tmp_path / "skills" / "hello")


def no_skill_md(root: Path) -> None:
    (root / "hello" / "SKILL.md").unlink()


def a_link(root: Path) -> None:
    (root / "hello" / "out").symlink_to("/etc/passwd")


def a_link_as_the_skill(root: Path) -> None:
    (root / "linked").symlink_to(root / "hello")


@pytest.mark.parametrize(
    ("names", "change", "reason"),
    [
        (["hello", "gone"], None, "the skill 'gone' is missing"),
        (["hello"], no_skill_md, "the skill 'hello' has no SKILL.md"),
        (["hello"], a_link, "the skill 'hello' holds a link at 'out'"),
        (["linked"], a_link_as_the_skill, "the skill 'linked' is a link"),
    ],
)
def test_a_skill_that_fails_its_check_fails_the_job_after_older_containers_went_and_before_any(
    tmp_path: Path, events: list[str], names: list[str], change: Any, reason: str
) -> None:
    run = with_skills(tmp_path, events, "hello")
    if change is not None:
        change(tmp_path / "skills")

    with pytest.raises(JobFailed) as failed:
        run.go({"prompt": "x", "skills": names})

    assert str(failed.value) == reason
    # The older containers' removal, then nothing: no step, no guard, no container.
    assert events == ["list"]
    assert run.writer.steps == []


def test_a_job_with_skills_fails_on_a_worker_without_a_skills_volume(
    tmp_path: Path, events: list[str]
) -> None:
    run = a_run(tmp_path, events)

    with pytest.raises(JobFailed, match=r"names skills \(hello\), and this worker has no SKILLS_V"):
        run.go({"prompt": "x", "skills": ["hello"]})

    assert events == ["list"]
    assert run.writer.steps == []


@pytest.mark.parametrize("name", ["../x", "a/b", ".."])
def test_a_stored_spec_with_a_skill_name_out_of_form_is_refused_before_anything(
    tmp_path: Path, events: list[str], name: str
) -> None:
    """A row the API did not write is checked again by the worker."""
    run = with_skills(tmp_path, events, "hello")

    with pytest.raises(ValidationError, match="skills"):
        run.go({"prompt": "x", "skills": [name]})

    assert events == []


def test_a_skills_volume_that_cannot_be_read_drops_the_job(
    tmp_path: Path, events: list[str]
) -> None:
    config = dataclasses.replace(
        CONFIG, skills_volume=SKILLS_VOLUME, skills_root=tmp_path / "not-mounted"
    )
    run = a_run(tmp_path, events, config=config)

    with pytest.raises(Dropped, match="the job's skills could not be read"):
        run.go({"prompt": "x", "skills": ["hello"]})

    assert events == ["list"]
    assert run.writer.steps == []


def test_a_skill_that_changes_during_its_check_drops_the_job(
    tmp_path: Path, events: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A load in progress is not the skill's fault: the next claim checks it again."""
    run = with_skills(tmp_path, events, "hello")
    listing = skills._Walk.list

    def list_then_grow(walk: skills._Walk, name: str, fd: int, parts: Any, found: Any) -> None:
        listing(walk, name, fd, parts, found)
        if parts == ():
            with (tmp_path / "skills" / "hello" / "SKILL.md").open("a") as file:
                file.write("more\n")

    monkeypatch.setattr(skills._Walk, "list", list_then_grow)

    with pytest.raises(Dropped, match=r"the job's skills could not be read: .*changed"):
        run.go({"prompt": "x", "skills": ["hello"]})

    assert events == ["list"]
    assert run.writer.steps == []


def blocks_until_stopped(seen: list[float], told: list[bool] | None = None) -> Any:
    """A walk of the skills that waits up to 5 s to be told to stop: inside the run's
    10 s bound, whose cancel would tell it too. `told`, if given, gets whether it was."""

    def walk(root: Path, names: Any, *, deadline: float, stop: threading.Event) -> None:
        seen.append(time.monotonic())
        stopped = stop.wait(5)
        if told is not None:
            told.append(stopped)
        raise OSError("the check was stopped")

    return walk


async def measured_at_once(*args: Any) -> None:
    """The workspace walk, done at once: the bound under test is the skills check's."""


class TimeoutsRecorded:
    """`asyncio` as the skills module sees it, with the delay of each timeout recorded."""

    def __init__(self, delays: list[float | None]) -> None:
        self.delays = delays

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    def timeout(self, delay: float | None) -> asyncio.Timeout:
        self.delays.append(delay)
        return asyncio.timeout(delay)


def test_a_check_of_the_skills_that_takes_too_long_drops_the_job(
    tmp_path: Path, events: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from runtime.worker import claude_code

    seen: list[float] = []
    told: list[bool] = []
    bounds: list[float | None] = []
    monkeypatch.setattr(skills, "skill_hashes", blocks_until_stopped(seen, told))
    monkeypatch.setattr(skills, "asyncio", TimeoutsRecorded(bounds))
    monkeypatch.setattr(claude_code, "over_limits", measured_at_once)
    run = with_skills(tmp_path, events, "hello", config=limits(measure_within=0.2))

    with pytest.raises(Dropped, match="the job's skills could not be read"):
        run.go({"prompt": "x", "skills": ["hello"]})

    # The check was bounded by `measure_within` and no other bound, and it gave up
    # there: the walk was told to stop before its own 5 s.
    assert bounds == [0.2]
    assert len(seen) == 1 and told == [True]
    assert events == ["list"]


def test_a_stop_during_the_check_of_the_skills_starts_nothing(
    tmp_path: Path, events: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[float] = []
    monkeypatch.setattr(skills, "skill_hashes", blocks_until_stopped(seen))
    run = with_skills(tmp_path, events, "hello", config=limits(measure_within=5.0))

    async def stop(run: Run) -> None:
        async with asyncio.timeout(5):
            while not seen:  # noqa: ASYNC110 - the walk runs in a thread
                await asyncio.sleep(0.01)
        run.stop.set()

    assert run.go({"prompt": "x", "skills": ["hello"]}, during=stop) == Outcome(JobStatus.QUEUED)
    assert "create" not in events and run.writer.steps == []
