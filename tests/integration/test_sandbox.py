"""Sandboxed tool calls against the real Docker daemon.

Needs the sandbox image that `make up` builds. The tests run on the host, so
the job workspaces are a directory under the test's temporary directory. A
named volume is bound onto that directory: the sandbox mounts one job's
directory of it by subpath, as it does with the stack's workspace volume.
"""

import asyncio
import dataclasses
import ipaddress
import json
import math
import os
import re
import subprocess
import time
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.provider.base import ModelRequest, ModelResponse
from runtime.provider.messages import AnthropicProvider
from runtime.sandbox.docker import Docker
from runtime.sandbox.output import Frames
from runtime.sandbox.runner import (
    DEFAULT_WORKSPACE_LIMIT_MIB,
    KILL_MARGIN,
    LABEL,
    MIB,
    Run,
    Sandbox,
    SandboxSettings,
    container_config,
    ends_within,
)
from runtime.sandbox.workspace import Bounds, workspace_size
from runtime.scope import FIXED_DENY, Resolved
from runtime.store import held
from runtime.store.jobs import DEADLINE_ERROR, Job, cancel_job, claim_job, create_job, get_job
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind, read_steps
from runtime.tools import default_tools
from runtime.tools.base import ToolCall, ToolResult
from runtime.tools.run_shell import run_shell_tool
from runtime.tools.sandboxed import SandboxTool
from runtime.worker.agent import run_job
from runtime.worker.lease import Lease

from .conftest import Ran, Stack, database_now, expire_lease
from .test_resume import PARKED

SOCKET = os.environ.get("DOCKER_SOCKET", "/var/run/docker.sock")
IMAGE = os.environ.get("SANDBOX_IMAGE", "agent-runtime-sandbox:dev")
# Short, so the timeout cases do not slow the suite down. Only the tests of
# the timeout use it: 100 MB of output can take several seconds on a slow
# machine.
SHORT_TIMEOUT = 2.0
# Far above what any other command here needs. The 100 MB flood took 1.1 s
# to 4.0 s in 30 runs on one arm64 machine (issue 31).
TIMEOUT = 60.0
LIMIT = 64 * 1024


def docker_cli(*args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed command, arguments come from the tests
        ["docker", *args],  # noqa: S607 - the docker CLI from PATH, as in the chaos tests
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout


def our_containers(volume: str) -> list[str]:
    """Sandbox containers that mount this test's volume, running or not."""
    return docker_cli(
        "ps", "--all", "--quiet", "--filter", f"label={LABEL}", "--filter", f"volume={volume}"
    ).split()


@pytest.fixture
def workspace_volume(tmp_path: Path) -> Iterator[tuple[Path, str]]:
    """The workspace root on the host, and a volume bound onto it."""
    root = tmp_path / "workspaces"
    root.mkdir()
    name = f"test-workspaces-{uuid.uuid4().hex}"
    docker_cli(
        "volume", "create", "--driver", "local",
        "--opt", "type=none", "--opt", "o=bind", "--opt", f"device={root}",
        name,
    )  # fmt: skip
    try:
        yield root, name
    finally:
        # A test that failed can leave a container that holds the volume.
        for container in our_containers(name):
            docker_cli("rm", "--force", container)
        docker_cli("volume", "rm", "--force", name)


@pytest.fixture
def settings(workspace_volume: tuple[Path, str]) -> SandboxSettings:
    # The test's own uid, which owns the workspace directories on the host.
    # The stack's worker and sandbox share uid 10001 the same way.
    # The workspace limit is the worker's default: its config always sets one,
    # so every call here goes through the watcher as in the stack.
    return SandboxSettings(
        image=IMAGE,
        volume=workspace_volume[1],
        user=f"{os.getuid()}:{os.getgid()}",
        timeout=TIMEOUT,
        workspace_limit=DEFAULT_WORKSPACE_LIMIT_MIB * MIB,
    )


@pytest.fixture
def short(settings: SandboxSettings) -> SandboxSettings:
    return dataclasses.replace(settings, timeout=SHORT_TIMEOUT)


def new_workspace(root: Path) -> uuid.UUID:
    job_id = uuid.uuid4()
    (root / str(job_id)).mkdir()
    return job_id


class OwnClientSandbox:
    """A sandbox that opens a Docker client for each call.

    The tests run each job in an event loop of its own, and a client
    belongs to the loop it was used in.
    """

    # What the sandbox is: a real one, or one of a worker that dies.
    kind: type[Sandbox] = Sandbox

    def __init__(self, settings: SandboxSettings) -> None:
        self.settings = settings

    async def run(
        self,
        job_id: uuid.UUID,
        lease_epoch: int,
        argv: Sequence[str],
        scope: Resolved | None = None,
        *,
        began: float | None = None,
    ) -> Run:
        docker = Docker(SOCKET)
        try:
            return await self.kind(docker, self.settings).run(
                job_id, lease_epoch, argv, scope, began=began
            )
        finally:
            await docker.aclose()

    async def remove_older(self, job_id: uuid.UUID, lease_epoch: int) -> int:
        docker = Docker(SOCKET)
        try:
            return await self.kind(docker, self.settings).remove_older(job_id, lease_epoch)
        finally:
            await docker.aclose()


def run(settings: SandboxSettings, job_id: uuid.UUID, argv: Sequence[str]) -> Run:
    return asyncio.run(OwnClientSandbox(settings).run(job_id, 1, argv))


def shell(settings: SandboxSettings, job_id: uuid.UUID, script: str) -> Run:
    return run(settings, job_id, ["/bin/sh", "-c", script])


def test_output_and_exit_status_come_back(
    settings: SandboxSettings, workspace_volume: tuple[Path, str]
) -> None:
    job_id = new_workspace(workspace_volume[0])

    done = shell(settings, job_id, "echo out; echo err >&2; exit 3")

    assert done.exit_code == 3
    assert sorted(done.output.splitlines()) == [b"err", b"out"]
    assert done.total == 8
    assert not done.truncated
    assert our_containers(workspace_volume[1]) == []


def test_the_container_has_only_its_jobs_directory_and_no_privileges(
    settings: SandboxSettings, workspace_volume: tuple[Path, str]
) -> None:
    root = workspace_volume[0]
    job_id = new_workspace(root)
    other = new_workspace(root)
    (root / str(other) / "secret-of-another-job.txt").write_text("not for this job")

    done = shell(
        settings,
        job_id,
        "id -u; "
        "touch /written-to-root 2>/dev/null && echo root-writable; "
        "grep -E '^(CapEff|NoNewPrivs):' /proc/self/status; "
        "ls /sys/class/net; "
        "find / -path /proc -prune -o -name 'secret-of-*' -print 2>/dev/null; "
        "echo kept > note.txt",
    )

    assert done.exit_code == 0, done.output
    lines = done.output.decode().split()
    assert lines[0] == str(os.getuid())
    assert "root-writable" not in lines
    assert lines[1:5] == ["CapEff:", "0000000000000000", "NoNewPrivs:", "1"]
    # The loopback interface only: no network.
    assert lines[5:] == ["lo"]
    # The other job's file was not found anywhere, and the note is on the host.
    assert (root / str(job_id) / "note.txt").read_text() == "kept\n"


def test_a_command_past_its_timeout_is_killed_and_its_container_removed(
    short: SandboxSettings, workspace_volume: tuple[Path, str]
) -> None:
    job_id = new_workspace(workspace_volume[0])

    started = time.monotonic()
    done = shell(short, job_id, "echo started; sleep 30")
    took = time.monotonic() - started

    assert done.timed_out
    assert done.output == b"started\n"
    assert took < SHORT_TIMEOUT + 5
    assert our_containers(workspace_volume[1]) == []


def test_output_past_the_limit_is_counted_and_not_kept(
    settings: SandboxSettings, workspace_volume: tuple[Path, str]
) -> None:
    job_id = new_workspace(workspace_volume[0])

    done = shell(settings, job_id, "yes | head -c 100000000")

    assert done.exit_code == 0
    assert done.total == 100_000_000
    assert len(done.output) == LIMIT
    assert done.truncated


@pytest.mark.parametrize("cancels", [1, 2])
def test_a_cancelled_call_still_removes_its_container(
    settings: SandboxSettings, workspace_volume: tuple[Path, str], cancels: int
) -> None:
    """Also when the removal itself is cancelled once more, as a shutdown can do."""
    job_id = new_workspace(workspace_volume[0])

    async def go() -> None:
        docker = Docker(SOCKET)
        call = asyncio.ensure_future(Sandbox(docker, settings).run(job_id, 1, ["sleep", "30"]))
        await asyncio.sleep(1.0)
        for _ in range(cancels):
            call.cancel()
            await asyncio.sleep(0.005)
        with pytest.raises(asyncio.CancelledError):
            await call
        # The shielded removal goes on without the cancelled call.
        for _ in range(100):
            if not our_containers(workspace_volume[1]):
                break
            await asyncio.sleep(0.1)
        await docker.aclose()

    asyncio.run(go())
    assert our_containers(workspace_volume[1]) == []


# The G9 cases through a whole job: each becomes a tool result, and the job goes on.


def sent_results(ran: Ran) -> list[dict[str, object]]:
    """The tool results the model was sent, by the fake provider's own log."""
    messages = ran.requests[-1]["body"]["messages"]
    return [block for message in messages[1:] if message["role"] == "user"
            for block in message["content"]]  # fmt: skip


def test_a_timed_out_command_becomes_a_tool_result_and_the_job_goes_on(
    stack: Stack, workspace_volume: tuple[Path, str], short: SandboxSettings
) -> None:
    assert stack.workspace_root == workspace_volume[0]
    tools = default_tools(sandbox=OwnClientSandbox(short))

    ran = stack.run_one({"prompt": "Run one command.", "model": "sandbox-timeout"}, tools)

    assert ran.job.status == "succeeded", ran.job.error
    results = [step.payload for step in ran.steps if step.kind is StepKind.TOOL_RESULT]
    assert len(results) == 1
    timed_out = results[0]
    assert timed_out["is_error"] is True
    assert timed_out["content"] == (
        f"started\n[stopped after {SHORT_TIMEOUT:g} s: the command did not finish]"
    )
    assert "truncated" not in timed_out
    assert our_containers(workspace_volume[1]) == []

    assert [entry["turn"] for entry in ran.requests] == [0, 1]
    sent = sent_results(ran)
    assert [block["is_error"] for block in sent] == [True]
    assert [block["content"] for block in sent] == [timed_out["content"]]


def test_bad_output_becomes_tool_results_and_the_job_goes_on(
    stack: Stack, workspace_volume: tuple[Path, str], settings: SandboxSettings
) -> None:
    assert stack.workspace_root == workspace_volume[0]
    tools = default_tools(sandbox=OwnClientSandbox(settings))

    ran = stack.run_one({"prompt": "Run three commands.", "model": "sandbox-bad-output"}, tools)

    assert ran.job.status == "succeeded", ran.job.error
    results = [step.payload for step in ran.steps if step.kind is StepKind.TOOL_RESULT]
    assert len(results) == 3
    failed, flood, undecodable = results

    assert failed["is_error"] is True
    assert failed["content"] == "failing\n[exit status 7]"
    assert flood["is_error"] is False
    assert flood["truncated"] is True
    assert len(flood["content"].encode()) <= LIMIT
    assert flood["content"].endswith(
        f"[output cut to fit {LIMIT} bytes; the command wrote 100000000]\n[exit status 0]"
    )
    assert undecodable["is_error"] is False
    assert undecodable["content"] == "bad \ufffd\ufffd bytes \ufffd end\n[exit status 0]"
    assert not any("truncated" in result for result in (failed, undecodable))
    assert our_containers(workspace_volume[1]) == []

    # Every result, in the last request of the job.
    assert [entry["turn"] for entry in ran.requests] == [0, 1, 2, 3]
    sent = sent_results(ran)
    assert [block["is_error"] for block in sent] == [True, False, False]
    assert [block["content"] for block in sent] == [result["content"] for result in results]


def test_a_long_listing_with_a_bad_name_becomes_a_cut_result_and_the_job_goes_on(
    stack: Stack, workspace_volume: tuple[Path, str], settings: SandboxSettings
) -> None:
    """list_dir runs through the same runner as run_shell. Its bad output is cut the same way."""
    assert stack.workspace_root == workspace_volume[0]
    tools = default_tools(sandbox=OwnClientSandbox(settings))

    spec = {"prompt": "List a big directory.", "model": "sandbox-list-dir-bad-output"}
    ran = stack.run_one(spec, tools)

    assert ran.job.status == "succeeded", ran.job.error
    calls = [step.payload for step in ran.steps if step.kind is StepKind.TOOL_INTENT]
    assert [call["name"] for call in calls] == ["run_shell", "list_dir"]
    results = [step.payload for step in ran.steps if step.kind is StepKind.TOOL_RESULT]
    made, listing = results
    assert made["content"] == "made\n[exit status 0]"

    assert listing["is_error"] is False
    assert listing["truncated"] is True
    assert len(listing["content"].encode()) <= LIMIT
    assert re.search(
        rf"\[output cut to fit {LIMIT} bytes; the command wrote \d+\]\n\[exit status 0\]$",
        listing["content"],
    )
    # The bad name sorts first, before the cut. Its two bytes became U+FFFD.
    assert " a��name\n" in listing["content"]
    assert "file-with-a-long-name-to-fill-the-listing-1\n" in listing["content"]
    assert our_containers(workspace_volume[1]) == []

    # The model was sent the cut listing as it was stored.
    assert [entry["turn"] for entry in ran.requests] == [0, 1, 2]
    assert [block["content"] for block in sent_results(ran)] == [
        made["content"],
        listing["content"],
    ]


# A worker that stops during a sandboxed call (ADR 0008): its container goes
# on. The worker that takes the job over removes it, and decides nothing
# about the call before the call's bound has passed.


class NeverRemoves(Sandbox):
    """The sandbox of a worker that is gone: nothing removes its container."""

    async def _remove(self, name: str) -> bool:
        return True


class DyingWorkersSandbox(OwnClientSandbox):
    kind = NeverRemoves


class OneLongCommand:
    """A provider that asks for one command, then ends the turn."""

    def __init__(self, command: str) -> None:
        self.command = command

    async def complete(self, request: ModelRequest) -> ModelResponse:
        turn = sum(1 for message in request.messages if message["role"] == "assistant")
        if turn == 0:
            content = [
                {
                    "type": "tool_use",
                    "id": "toolu_long",
                    "name": "run_shell",
                    "input": {"command": self.command},
                }
            ]
            return ModelResponse("msg_0", "m", content, "tool_use", 10, 5)
        return ModelResponse("msg_1", "m", [{"type": "text", "text": "done"}], "end_turn", 10, 5)

    async def aclose(self) -> None:
        return None


def running(container: str) -> bool:
    return docker_cli("inspect", "--format", "{{.State.Running}}", container).strip() == "true"


@dataclass
class TakenOver:
    status: JobStatus | None
    steps: list[Step]
    # Seconds after the second worker started until the first worker's
    # container was gone, or None if it was still there when the worker ended.
    removed_after: float | None
    # Seconds the second worker took.
    took: float


def kill_during_a_call_then_take_over(
    stack: Stack, workspace_volume: tuple[Path, str], settings: SandboxSettings
) -> TakenOver:
    provider = OneLongCommand("echo started; sleep 300")
    volume = workspace_volume[1]

    async def body(engine: AsyncEngine, _: AnthropicProvider) -> TakenOver:
        async with engine.begin() as conn:
            await stack.create(conn, {"prompt": "run it"})
            first_claim = await claim_job(conn, worker_id="w1")
        assert first_claim is not None
        first = asyncio.create_task(
            run_job(
                engine,
                provider,
                default_tools(sandbox=DyingWorkersSandbox(settings)),
                first_claim,
                stack.settings(),
            )
        )
        async with asyncio.timeout(30):
            while not (found := await asyncio.to_thread(our_containers, volume)):  # noqa: ASYNC110 - Docker has no event to wait on
                await asyncio.sleep(0.1)
            while not await asyncio.to_thread(running, found[0]):  # noqa: ASYNC110 - Docker has no event to wait on
                await asyncio.sleep(0.1)
        # The worker is gone. Its container is not.
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert await asyncio.to_thread(running, found[0])

        async with engine.begin() as conn:
            await expire_lease(conn, first_claim.id)
            second_claim = await claim_job(conn, worker_id="w2")
        assert second_claim is not None
        assert second_claim.lease_epoch == first_claim.lease_epoch + 1
        started = time.monotonic()
        second = asyncio.create_task(
            run_job(
                engine,
                provider,
                default_tools(sandbox=OwnClientSandbox(settings)),
                second_claim,
                stack.settings(),
            )
        )
        removed_after = None
        while not second.done():
            if removed_after is None and not await asyncio.to_thread(our_containers, volume):
                removed_after = time.monotonic() - started
            await asyncio.sleep(0.2)
        status = await second
        took = time.monotonic() - started
        if removed_after is None and not our_containers(volume):
            removed_after = took
        async with engine.connect() as conn:
            steps = await read_steps(conn, first_claim.id)
        return TakenOver(status, steps, removed_after, took)

    return stack.run(body)


def test_the_next_worker_removes_a_dead_workers_container_and_waits_out_the_call(
    stack: Stack, workspace_volume: tuple[Path, str], settings: SandboxSettings
) -> None:
    assert stack.workspace_root == workspace_volume[0]
    # A short bound, so the test waits seconds and not a minute. The command's
    # own timeout (10 s plus the margin) ends it far later than the removal.
    short = dataclasses.replace(settings, timeout=10.0, start_within=2.0)
    bound = ends_within(short)

    taken = kill_during_a_call_then_take_over(stack, workspace_volume, short)

    # Removed at the takeover, long before the command's own timeout ends it.
    assert taken.removed_after is not None
    assert taken.removed_after < 5.0
    assert our_containers(workspace_volume[1]) == []

    kinds = [(step.kind, step.lease_epoch) for step in taken.steps]
    assert kinds == [
        (StepKind.MODEL_REQUEST, 1),
        (StepKind.MODEL_RESPONSE, 1),
        (StepKind.TOOL_INTENT, 1),
        (StepKind.APPROVAL_REQUESTED, 2),
        (StepKind.STATUS_CHANGED, 2),
    ]
    assert taken.steps[4].payload == PARKED
    intent, question = taken.steps[2], taken.steps[3]
    assert intent.payload["ends_within"] == bound
    # run_shell is not idempotent: after the wait, a person decides.
    assert taken.status is JobStatus.NEEDS_APPROVAL
    # Not before the bound had passed since the intent, by the database clock.
    assert (question.created_at - intent.created_at).total_seconds() >= bound


def has_started(container: str) -> bool:
    """Whether Docker has started the container, running or ended since."""
    return docker_cli("inspect", "--format", "{{.State.Status}}", container).strip() != "created"


def docker_spans(container: str) -> dict[str, float | None]:
    """Seconds by Docker's own clock, from create to start and from start to end.

    None for a time Docker has not set.
    """
    found = json.loads(docker_cli("inspect", "--format", "{{json .}}", container))
    created, start, end = (
        datetime.fromisoformat(stamp)
        for stamp in (found["Created"], found["State"]["StartedAt"], found["State"]["FinishedAt"])
    )

    def span(first: datetime, then: datetime) -> float | None:
        # Docker's zero time, year 1, stands for a time not set.
        return None if 1 in (first.year, then.year) else round((then - first).total_seconds(), 3)

    return {"created_to_started": span(created, start), "ran": span(start, end)}


def abandoned_call(
    settings: SandboxSettings, job_id: uuid.UUID, volume: str, script: str
) -> tuple[str, float, float]:
    """A call whose worker dies once its container has started: nothing removes it.

    The container's name, when the test first saw it, and the seconds from
    then until Docker had started it.
    """

    async def abandon() -> tuple[str, float, float]:
        call = asyncio.ensure_future(
            DyingWorkersSandbox(settings).run(job_id, 1, ["/bin/sh", "-c", script])
        )
        async with asyncio.timeout(30):
            while not (found := await asyncio.to_thread(our_containers, volume)):  # noqa: ASYNC110 - Docker has no event to wait on
                await asyncio.sleep(0.1)
            seen = time.monotonic()
            # Listed once it is created. A worker that dies before the start
            # leaves a container that never runs, and nothing would be checked.
            while not await asyncio.to_thread(has_started, found[0]):  # noqa: ASYNC110 - Docker has no event to wait on
                await asyncio.sleep(0.1)
            seen_to_started = time.monotonic() - seen
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        return found[0], seen, seen_to_started

    return asyncio.run(abandon())


@pytest.mark.parametrize(
    "script",
    [
        "sleep 300 & sleep 300",
        # The command tries to stop or kill the timeout that bounds it.
        "kill -STOP $PPID; kill -STOP 1; kill -KILL 1; sleep 300",
    ],
)
def test_a_container_left_by_a_dead_worker_ends_at_its_own_timeout(
    settings: SandboxSettings, workspace_volume: tuple[Path, str], script: str
) -> None:
    """Nobody removes it, and it still does not run on: the timeout is inside the container."""
    job_id = new_workspace(workspace_volume[0])
    short = dataclasses.replace(settings, timeout=2.0)

    container, seen, seen_to_started = abandoned_call(short, job_id, workspace_volume[1], script)
    try:
        polls, slowest = 0, 0.0
        while True:
            asked = time.monotonic()
            still = running(container)
            polls, slowest = polls + 1, max(slowest, time.monotonic() - asked)
            if not still or time.monotonic() - seen >= 30:
                break
            time.sleep(0.2)
        took = time.monotonic() - seen
        spans = docker_spans(container)
        ran = spans["ran"]
        # Where the time went: Docker's own start and end of the container,
        # and the test's polls. Printed on every run, and named on a failure.
        # `took` is `seen_to_started` plus `ran` plus `rest`: the test's lag in
        # seeing the end, less its lag in seeing the start. It can be below 0.
        timing = {
            "script": script,
            "took": round(took, 3),
            "bound": short.timeout + 5,
            **spans,
            "seen_to_started": round(seen_to_started, 3),
            "rest": None if ran is None else round(took - seen_to_started - ran, 3),
            "polls": polls,
            "slowest_poll": round(slowest, 3),
        }
        # A text, not the dict: pytest cuts the repr of a long object short.
        said = json.dumps(timing)
        print(f"\nsandbox timing {said}")

        assert not still, said
        # The worker's timeout plus the margin, from when the container was first seen.
        assert took < short.timeout + 5, said
    finally:
        docker_cli("rm", "--force", container)


# PTRACE_ATTACH (16) through perl's syscall(), which needs the number of
# ptrace on this machine's architecture. Perl tries PID 1, then a child it
# forked itself: Yama at 1 lets a process trace only its own descendants.
PTRACE = {"x86_64": 101, "aarch64": 117}
ATTACH = (
    "perl -e 'sub attach {{ my $r = syscall({nr}, 16, $_[0] + 0, 0, 0);"
    ' print $r == 0 ? "attached\\n" : "refused: $!\\n" }}'
    " attach(1); my $child = fork(); if ($child == 0) {{ sleep 30; exit 0 }}"
    " attach($child); kill 9, $child'"
)


def test_the_command_cannot_trace_its_timeout_but_can_trace_its_own_child(
    settings: SandboxSettings, workspace_volume: tuple[Path, str]
) -> None:
    """An attach stops the traced process, so a traced PID 1 would never end the call.

    The worker refuses a host whose ptrace_scope allows it (`check_host`). The
    control: tracing a child of the command works, so a refusal is not just
    a sandbox without ptrace.
    """
    job_id = new_workspace(workspace_volume[0])
    script = ATTACH.format(nr=PTRACE[os.uname().machine])

    done = shell(settings, job_id, script)

    assert done.output.decode().splitlines() == ["refused: Operation not permitted", "attached"]


# The seccomp profile and limits (ADR 0045): scheduling, priority and I/O
# priority calls work on the caller only, core scheduling is refused, and no
# raised priority or real-time policy. Each line prints its label and "ok",
# or the error it got, so a missing tool or a wrong system call number fails
# as well. Perl reaches sched_setattr (SCHED_IDLE, a 48-byte attr),
# sched_setscheduler, sched_setparam and prctl directly, by this
# architecture's numbers, in that order.
SCHEDULING_CALLS = {"x86_64": (314, 144, 142, 157), "aarch64": (274, 119, 118, 167)}
SCHEDULING = (
    'line() {{ label=$1; shift; if err=$("$@" 2>&1 >/dev/null);'
    ' then echo "$label: ok"; else echo "$label: $err"; fi; }}\n'
    "line pid1-taskset taskset -pc 0 1\n"
    "line pid1-chrt chrt --idle -p 0 1\n"
    "line pid1-renice-p renice -n 19 -p 1\n"
    'line pid1-renice-u renice -n 19 -u "$(id -u)"\n'
    "line pid1-renice-g renice -n 19 -g 0\n"
    "line pid1-ionice-p ionice -c 3 -p 1\n"
    "line pid1-ionice-P ionice -c 3 -P 0\n"
    'line pid1-ionice-u ionice -c 3 -u "$(id -u)"\n'
    'perl -e \'sub try {{ print "$_[0]: ", ($_[1] == 0 ? "ok" : $!), "\\n" }}'
    ' my $attr = pack("LLQlLQQQ", 48, 5, 0, 0, 0, 0, 0, 0); my $param = pack("l", 0);'
    ' try("pid1-sched_setattr", syscall({setattr}, 1, $attr, 0));'
    ' try("self-sched_setattr", syscall({setattr}, 0, $attr, 0));'
    ' try("pid1-sched_setscheduler", syscall({setscheduler}, 1, 5, $param));'
    ' try("self-sched_setscheduler", syscall({setscheduler}, 0, 5, $param));'
    ' try("pid1-sched_setparam", syscall({setparam}, 1, $param));'
    ' try("self-sched_setparam", syscall({setparam}, 0, $param));'
    # prctl(PR_SCHED_CORE = 62, create, pid, PIDTYPE_PID, 0), then PR_SET_NAME.
    ' try("pid1-sched_core", syscall({prctl}, 62, 1, 1, 0, 0));'
    ' try("self-sched_core", syscall({prctl}, 62, 1, 0, 0, 0));'
    ' try("self-sched_core-high-bit", syscall({prctl}, 62 + 2**32, 1, 0, 0, 0));'
    ' my $name = "probe"; try("self-set_name", syscall({prctl}, 15, $name, 0, 0, 0));\'\n'
    # The shell names itself by its pid, not by 0.
    'echo "shell: $$"; line self-by-pid taskset -pc 0 $$\n'
    "line self-taskset taskset -c 0 true\n"
    "line self-chrt chrt --idle 0 true\n"
    "line self-chrt-fifo chrt -f 1 true\n"
    'echo "self-nice: $(nice -n 19 nice 2>&1)"\n'
    "line self-renice-p renice -n 19 -p 0\n"
    "line self-renice-raise renice -n -1 -p 0\n"
    "line self-ionice ionice -c 3 -p 0\n"
)
REFUSED = "Operation not permitted"


def test_the_command_cannot_change_the_scheduling_of_its_timeout_but_can_change_its_own(
    settings: SandboxSettings, workspace_volume: tuple[Path, str]
) -> None:
    """PID 1 pinned to one CPU, idle or at nice 19 would end the call late under load.

    The calls each line reaches: `taskset` sched_setaffinity, `chrt`
    sched_setscheduler, `renice` and `nice` setpriority, `ionice`
    ioprio_set, perl sched_setattr, sched_setscheduler, sched_setparam and
    prctl. The command's own calls are the controls. On itself too, naming
    itself by pid is refused, and so are a raised priority (the nice limit)
    and a real-time policy (the rtprio limit). CPU 0 is assumed; without it
    the `taskset` lines fail here.
    """
    job_id = new_workspace(workspace_volume[0])
    setattr_nr, setscheduler_nr, setparam_nr, prctl_nr = SCHEDULING_CALLS[os.uname().machine]
    script = SCHEDULING.format(
        setattr=setattr_nr, setscheduler=setscheduler_nr, setparam=setparam_nr, prctl=prctl_nr
    )

    done = shell(settings, job_id, script)

    lines = done.output.decode().splitlines()
    pid = next(line for line in lines if line.startswith("shell: ")).removeprefix("shell: ")
    assert pid not in ("0", "1")
    assert lines == [
        f"pid1-taskset: taskset: failed to set pid 1's affinity: {REFUSED}",
        f"pid1-chrt: chrt: failed to set pid 1's policy: {REFUSED}",
        f"pid1-renice-p: renice: failed to set priority for 1 (process ID): {REFUSED}",
        f"pid1-renice-u: renice: failed to set priority for {os.getuid()} (user ID): {REFUSED}",
        f"pid1-renice-g: renice: failed to set priority for 0 (process group ID): {REFUSED}",
        f"pid1-ionice-p: ionice: ioprio_set failed: {REFUSED}",
        f"pid1-ionice-P: ionice: ioprio_set failed: {REFUSED}",
        f"pid1-ionice-u: ionice: ioprio_set failed: {REFUSED}",
        f"pid1-sched_setattr: {REFUSED}",
        "self-sched_setattr: ok",
        f"pid1-sched_setscheduler: {REFUSED}",
        "self-sched_setscheduler: ok",
        f"pid1-sched_setparam: {REFUSED}",
        "self-sched_setparam: ok",
        f"pid1-sched_core: {REFUSED}",
        f"self-sched_core: {REFUSED}",
        f"self-sched_core-high-bit: {REFUSED}",
        "self-set_name: ok",
        f"shell: {pid}",
        f"self-by-pid: taskset: failed to set pid {pid}'s affinity: {REFUSED}",
        "self-taskset: ok",
        "self-chrt: ok",
        f"self-chrt-fifo: chrt: failed to set pid 0's policy: {REFUSED}",
        "self-nice: 19",
        "self-renice-p: ok",
        "self-renice-raise: renice: failed to set priority for 0 (process ID): Permission denied",
        "self-ionice: ok",
    ]


# The command tries to pin PID 1 to CPU 0 and make it idle, then starts busy
# loops pinned to CPU 0, each of which writes a line before it spins. With
# Docker's default profile both calls work, and the loops make the timeout
# fire past its bound.
LOOPS = 50
SLOWED = (
    "for call in 'taskset -pc 0 1' 'chrt --idle -p 0 1'; do $call 2>> calls >/dev/null; done;"
    f" i=0; while [ $i -lt {LOOPS} ]; do"
    " taskset -c 0 sh -c 'echo loop >> marker; while :; do :; done' & i=$((i+1)); done;"
    " sleep 300"
)


def test_a_container_left_by_a_dead_worker_ends_at_its_timeout_while_its_cpu_is_busy(
    settings: SandboxSettings, workspace_volume: tuple[Path, str]
) -> None:
    """The command tries to slow its timeout through scheduling calls, and nobody removes it.

    Both calls are refused. The loops still run, all on CPU 0, the CPU the
    command tried to pin PID 1 to; PID 1 is not held there.
    """
    job_id = new_workspace(workspace_volume[0])
    eight = dataclasses.replace(settings, timeout=8.0)
    # The timeout inside the container, as the call's body gives it after
    # the shell's script, plus 3 s.
    bound = float(container_config(eight, job_id, 1, ["true"])["Cmd"][3]) + 3

    container, seen, _ = abandoned_call(eight, job_id, workspace_volume[1], SLOWED)
    try:
        while running(container) and time.monotonic() - seen < bound + 5:
            time.sleep(0.2)
        still = running(container)
        spans = docker_spans(container)
        exit_code = json.loads(docker_cli("inspect", "--format", "{{json .State}}", container))[
            "ExitCode"
        ]
        directory = workspace_volume[0] / str(job_id)
        loops = (directory / "marker").read_text().splitlines()
        calls = (directory / "calls").read_text().splitlines()
        said = json.dumps(
            {
                **spans,
                "bound": bound,
                "exit_code": exit_code,
                "loops": len(loops),
                "calls": calls,
            }
        )
        print(f"\nsandbox timing {said}")

        assert not still, said
        assert spans["ran"] is not None and spans["ran"] <= bound, said
        assert exit_code == 137, said
        assert loops == ["loop"] * LOOPS, said
        assert len(calls) == 2 and all(REFUSED in line for line in calls), said
    finally:
        docker_cli("rm", "--force", container)


def test_a_live_worker_ends_and_removes_a_call_while_its_cpu_is_busy(
    settings: SandboxSettings, workspace_volume: tuple[Path, str]
) -> None:
    """The worker's own kill and removal at the timeout need PID 1 to run, as its timer does."""
    job_id = new_workspace(workspace_volume[0])
    eight = dataclasses.replace(settings, timeout=8.0)
    # The same bound as for a dead worker's container.
    bound = float(container_config(eight, job_id, 1, ["true"])["Cmd"][3]) + 3

    began = time.monotonic()
    done = shell(eight, job_id, SLOWED)
    took = time.monotonic() - began
    print(f"\nsandbox timing {json.dumps({'took': took, 'bound': bound})}")

    assert done.exit_code is None
    assert took <= bound
    assert our_containers(workspace_volume[1]) == []


# `timeout`'s own stderr is /dev/null and the command keeps the real one
# (ADR 0047). The command's arguments pass through two shells untouched.
ARGUMENTS = ["$(id)", "a;b", "c'd", 'e"f', "g h", "i\nj", "-x", "--", "$0", "*"]
# What the command sees of the container: who PID 1 and its parent are, where
# PID 1's stderr goes, whether its own is the stream PID 1 saved as fd 3, and
# whether its fd 3 is open. Then its arguments, one line on stderr, and exit
# status 3.
SHAPE = (
    "echo pid1 $(cat /proc/1/comm);"
    " echo parent $(cat /proc/$PPID/comm);"
    " echo pid1-stderr $(readlink /proc/1/fd/2);"
    ' [ "$(readlink /proc/$$/fd/2)" = "$(readlink /proc/1/fd/3)" ] && echo own-stderr;'
    " [ -e /proc/$$/fd/3 ] && echo fd3-open;"
    " printf '[%s]' \"$@\"; echo;"
    " echo on-stderr >&2; exit 3"
)


def test_the_command_gets_its_arguments_its_stderr_and_its_exit_status(
    settings: SandboxSettings, workspace_volume: tuple[Path, str]
) -> None:
    job_id = new_workspace(workspace_volume[0])
    workspace = workspace_volume[0] / str(job_id)
    (workspace / "not-executable").write_text("echo ran\n")
    # A command whose own name holds a space and `$(id)`.
    named = workspace / "say $(id)"
    named.write_text('#!/bin/sh\nprintf "[%s]" "$0" "$@"\n')
    named.chmod(0o755)

    done = run(settings, job_id, ["/bin/sh", "-c", SHAPE, "sh", *ARGUMENTS])
    missing = run(settings, job_id, ["-x", "y"])
    refused = run(settings, job_id, ["./not-executable"])
    odd = run(settings, job_id, ["./say $(id)", "a b"])

    # stdout and stderr arrive as one stream; the stderr line is one write.
    assert done.exit_code == 3, done.output
    assert b"on-stderr\n" in done.output
    assert done.output.replace(b"on-stderr\n", b"", 1).decode() == (
        "pid1 timeout\n"
        "parent timeout\n"
        "pid1-stderr /dev/null\n"
        "own-stderr\n"
        "[$(id)][a;b][c'd][e\"f][g h][i\nj][-x][--][$0][*]\n"
    )
    # A first argument that starts with a dash is the command, not an option.
    assert missing.exit_code == 127
    assert b"-x: not found" in missing.output
    assert refused.exit_code == 126
    assert b"not-executable: Permission denied" in refused.output
    assert (odd.exit_code, odd.output) == (0, b"[./say $(id)][a b]")


FILL = 64 * 1024 * 1024
# A heartbeat in the workspace, five times a second, from a process outside
# the command's group: it ends only when PID 1 does.
BEAT = (
    "cut -d' ' -f22 /proc/1/stat > /workspace/pid1-start;"
    " setsid sh -c 'while :; do cut -d\\  -f1 /proc/uptime >> /workspace/beat; sleep 0.2; done'"
    " < /dev/null > /dev/null 2>&1 &"
)
# Fills stdout and stderr, then ends `timeout`'s child with a core dump.
CORE_AFTER_FILL = (
    BEAT
    + f" setsid sh -c 'head -c {FILL} /dev/zero' < /dev/null &"
    + f" setsid sh -c 'head -c {FILL} /dev/zero >&2' < /dev/null &"
    + " sleep 3; ulimit -c unlimited; kill -SEGV $$"
)
# A parent that says whether its child dumped core.
CORE_DUMPED = (
    "my $pid = fork; exec '/bin/sh', '-c', 'ulimit -c unlimited; kill -SEGV $$' unless $pid;"
    " waitpid $pid, 0; print $? & 128 ? 'core' : 'no core'"
)


def lived(path: Path) -> float | None:
    """Seconds from the start of PID 1 to the last heartbeat. Clock ticks of 100 Hz."""
    try:
        start = int((path / "pid1-start").read_text()) / 100
        beats = (path / "beat").read_text().split()
    except FileNotFoundError, ValueError:
        return None
    return float(beats[-1]) - start if beats else None


def test_the_timeout_holds_while_nobody_reads_the_output_and_the_command_dumps_core(
    settings: SandboxSettings, workspace_volume: tuple[Path, str]
) -> None:
    """A worker that holds the stream and stops reading, while the command fills it.

    `timeout` has no write there that could block (ADR 0047).
    """
    job_id = new_workspace(workspace_volume[0])
    path = workspace_volume[0] / str(job_id)
    # Without a core dump here the case below would pass whatever the body.
    dumped = run(settings, job_id, ["perl", "-e", CORE_DUMPED])
    if dumped.output != b"core":
        pattern = run(settings, job_id, ["cat", "/proc/sys/kernel/core_pattern"]).output
        pytest.fail(
            f"no core dump on {os.uname().nodename}: {dumped.output!r}, core_pattern {pattern!r}"
        )
    eight = dataclasses.replace(settings, timeout=8.0)
    body = container_config(eight, job_id, 1, ["/bin/sh", "-c", CORE_AFTER_FILL])
    bound = math.ceil(8.0 + KILL_MARGIN) + 3
    name = f"agent-runtime-sandbox-{uuid.uuid4().hex}"

    async def unread() -> tuple[float | None, bytes]:
        docker = Docker(SOCKET)
        try:
            await docker.create(name, body)
            async with docker.attach(name) as stream:
                await docker.start(name)
                await asyncio.sleep(bound + 5)
                ended = await asyncio.to_thread(lived, path)
                frames, stderr = Frames(), bytearray()
                async with asyncio.timeout(60):
                    async for chunk in stream:
                        for kind, data in frames.split(chunk):
                            if kind == 2:
                                stderr.extend(data)
            return ended, bytes(stderr)
        finally:
            await asyncio.to_thread(docker_cli, "rm", "--force", name)
            await docker.aclose()

    ended, stderr = asyncio.run(unread())
    print(f"\nsandbox timing {json.dumps({'lived': ended, 'bound': bound})}")

    assert ended is not None and ended <= bound
    assert b"dumped core" not in stderr


# A job with a scope (ADR 0009): the worker resolves it before the intent,
# writes the addresses into the log, and stores the guard's count.

GUARD_IMAGE = os.environ.get("GUARD_IMAGE", "agent-runtime-guard:dev")


@pytest.fixture
def guard_network() -> Iterator[tuple[str, str]]:
    """A network for guards, with one listening target on it: (network, target address)."""
    network = f"test-guards-{uuid.uuid4().hex}"
    target = f"test-target-{uuid.uuid4().hex[:8]}"
    docker_cli("network", "create", network)
    try:
        docker_cli(
            "run", "--detach", "--name", target, "--network", network, IMAGE, "perl",
            "-MIO::Socket::INET", "-e",
            '$| = 1; $s = IO::Socket::INET->new(LocalPort => 8080, Listen => 5, ReuseAddr => 1)'
            ' or die; print "listening\\n"; while ($c = $s->accept) { print $c "hi\\n"; close $c }',
        )  # fmt: skip
        deadline = time.monotonic() + 30
        while "listening" not in docker_cli("logs", target):
            assert time.monotonic() < deadline
            time.sleep(0.1)
        address = docker_cli(
            "inspect", "-f", f'{{{{(index .NetworkSettings.Networks "{network}").IPAddress}}}}',
            target,
        ).strip()  # fmt: skip
        yield network, address
    finally:
        for container in docker_cli("ps", "-aq", "--filter", f"network={network}").split():
            docker_cli("rm", "--force", container)
        docker_cli("network", "rm", network)


def scoped_job(
    stack: Stack, settings: SandboxSettings, scope: list[dict[str, Any]], command: str
) -> TakenOver:
    provider = OneLongCommand(command)

    async def body(engine: AsyncEngine, _: AnthropicProvider) -> TakenOver:
        async with engine.begin() as conn:
            await stack.create(conn, {"prompt": "reach it", "scope": scope})
            claimed = await claim_job(conn, worker_id="w1")
        assert claimed is not None
        status = await run_job(
            engine,
            provider,
            default_tools(sandbox=OwnClientSandbox(settings)),
            claimed,
            stack.settings(),
        )
        async with engine.connect() as conn:
            steps = await read_steps(conn, claimed.id)
        return TakenOver(status, steps, None, 0.0)

    return stack.run(body)


def test_a_scoped_call_records_its_addresses_and_the_dropped_packets(
    stack: Stack,
    workspace_volume: tuple[Path, str],
    settings: SandboxSettings,
    guard_network: tuple[str, str],
) -> None:
    assert stack.workspace_root == workspace_volume[0]
    network, target = guard_network
    scoped = dataclasses.replace(settings, guard_image=GUARD_IMAGE, network=network)

    ran = scoped_job(
        stack,
        scoped,
        [{"host": target, "ports": [8080]}],
        f"timeout 3 bash -c 'exec 3<>/dev/tcp/{target}/8080 && head -1 <&3';"
        " timeout 3 bash -c 'exec 3<>/dev/tcp/1.1.1.1/443' || echo blocked",
    )

    assert ran.status is JobStatus.SUCCEEDED
    intent = next(step for step in ran.steps if step.kind is StepKind.TOOL_INTENT)
    result = next(step for step in ran.steps if step.kind is StepKind.TOOL_RESULT)
    assert intent.payload["scope"] == [
        {"host": target, "addresses": [f"{target}/32"], "ports": [8080]}
    ]
    assert result.payload["content"].startswith("hi\nblocked\n[exit status 0]")
    assert result.payload["dropped_packets"] > 0


def test_a_scope_that_touches_the_workers_deny_list_starts_no_call(
    stack: Stack,
    workspace_volume: tuple[Path, str],
    settings: SandboxSettings,
    guard_network: tuple[str, str],
) -> None:
    assert stack.workspace_root == workspace_volume[0]
    network, target = guard_network
    # As in the stack: the guards' own network is in the deny list.
    denied = ipaddress.ip_network(f"{target}/16", strict=False)
    scoped = dataclasses.replace(
        settings, guard_image=GUARD_IMAGE, network=network, deny=(*FIXED_DENY, denied)
    )

    ran = scoped_job(stack, scoped, [{"host": target}], "echo should not run")

    kinds = [step.kind for step in ran.steps]
    assert StepKind.TOOL_INTENT not in kinds
    result = next(step for step in ran.steps if step.kind is StepKind.TOOL_RESULT)
    assert result.payload["is_error"] is True
    assert "is in the deny list" in result.payload["content"]
    assert our_containers(workspace_volume[1]) == []


# G7: a cancel or the deadline in the middle of a sandboxed call kills the
# command and removes its container within 5 s (ADR 0010).


def halted_during_a_call(
    stack: Stack,
    workspace_volume: tuple[Path, str],
    settings: SandboxSettings,
    *,
    cancel: bool,
    deadline_in: timedelta,
) -> tuple[JobStatus | None, Job, list[Step], float, list[str]]:
    """Also returns the containers left when the job's run returned.

    Looked up before the event loop closes: closing it cancels any task left
    behind, and that would remove a container the call itself left.
    """
    provider = OneLongCommand("sleep 300")
    volume = workspace_volume[1]

    async def body(engine: AsyncEngine, _: AnthropicProvider) -> tuple[Any, ...]:
        async with engine.begin() as conn:
            await create_job(
                conn,
                spec={"prompt": "wait"},
                token_budget=100_000,
                deadline=datetime.now(UTC) + deadline_in,
            )
            claimed = await claim_job(conn, worker_id="w1")
        assert claimed is not None
        # The deadline is measured as the worker keeps it: the time left read
        # once from the database clock, then counted on the monotonic clock.
        # The wall clock can be stepped during the wait.
        async with engine.connect() as conn:
            time_left = (claimed.deadline - await database_now(conn)).total_seconds()
        started = time.monotonic()
        run = asyncio.create_task(
            run_job(
                engine,
                provider,
                default_tools(sandbox=OwnClientSandbox(settings)),
                claimed,
                stack.settings(),
            )
        )
        async with asyncio.timeout(30):
            while not (found := await asyncio.to_thread(our_containers, volume)):  # noqa: ASYNC110 - Docker has no event to wait on
                await asyncio.sleep(0.1)
            while not await asyncio.to_thread(running, found[0]):  # noqa: ASYNC110 - Docker has no event to wait on
                await asyncio.sleep(0.1)
        if cancel:
            started = time.monotonic()
            async with engine.begin() as conn:
                await cancel_job(conn, claimed.id)
        # Half the command's timeout: a halt that does not stop the call ends
        # the test on this assert, not in a race with the command's own end.
        try:
            await asyncio.wait({run}, timeout=TIMEOUT / 2)
            assert run.done(), f"the job's run had not ended {TIMEOUT / 2:g} s after the halt"
        finally:
            if not run.done():
                run.cancel()
                await asyncio.wait({run})
        status = run.result()
        took = time.monotonic() - started
        if not cancel:
            took -= time_left
        left = await asyncio.to_thread(our_containers, volume)
        async with engine.connect() as conn:
            job = await get_job(conn, claimed.id)
            steps = await read_steps(conn, claimed.id)
        assert job is not None
        return status, job, steps, took, left

    status, job, steps, took, left = stack.run(body)
    return status, job, steps, took, left


def test_a_cancel_kills_a_running_command_and_its_container(
    stack: Stack, workspace_volume: tuple[Path, str], settings: SandboxSettings
) -> None:
    assert stack.workspace_root == workspace_volume[0]

    status, job, steps, took, left = halted_during_a_call(
        stack, workspace_volume, settings, cancel=True, deadline_in=timedelta(hours=1)
    )

    assert status is JobStatus.CANCELLED
    assert job.status is JobStatus.CANCELLED
    assert took < 5.0
    assert left == []
    # Killed, not finished: the intent has no result, and the job is final.
    kinds = [step.kind for step in steps]
    assert StepKind.TOOL_INTENT in kinds
    assert StepKind.TOOL_RESULT not in kinds
    # The worker's stop is the last step, with its cause.
    assert (steps[-1].kind, steps[-1].payload) == (
        StepKind.STATUS_CHANGED,
        {"from": "running", "to": "cancelled", "cause": "cancel_requested"},
    )


def test_the_deadline_kills_a_running_command_and_fails_the_job(
    stack: Stack, workspace_volume: tuple[Path, str], settings: SandboxSettings
) -> None:
    assert stack.workspace_root == workspace_volume[0]

    status, job, steps, late, left = halted_during_a_call(
        stack, workspace_volume, settings, cancel=False, deadline_in=timedelta(seconds=4)
    )

    assert status is JobStatus.FAILED
    assert (job.status, job.error) == (JobStatus.FAILED, DEADLINE_ERROR)
    assert 0 <= late < 5.0
    assert left == []
    assert steps[-1].kind is StepKind.ERROR


@dataclass
class LostDuringACommand:
    status: JobStatus | None
    # Seconds from the moment the worker could no longer rely on its lease to the
    # end of the run, and from the takeover. That moment is a refused renewal
    # (`mark_lost`), or the lease's deadline when renewals stalled for a whole
    # lease (ADR 0057): whichever came first.
    took: float
    from_takeover: float
    left: list[str]
    # Renewals that hung until the heartbeat gave them up.
    timed_out: int
    # "refused" or "deadline": which of the two came first.
    ended_by: str
    # Times the lease was marked lost: a refused renewal.
    marked_lost: int


def lost_during_a_command(
    stack: Stack,
    workspace_volume: tuple[Path, str],
    settings: SandboxSettings,
    monkeypatch: pytest.MonkeyPatch,
    *,
    slow_renewals: int = 0,
    worker_lease: float = 60.0,
) -> LostDuringACommand:
    """Take the job of a running command over, and time the drop from when the worker
    could no longer rely on its lease: a refused renewal or the lease's deadline.

    With `slow_renewals`, that many renewals hang until the heartbeat gives
    them up, the first of them while the job is taken over. The worker's lease
    is `worker_lease` long: at 60 s only a refused renewal ends the run in time;
    at 2 s, renewals that hang for a whole lease end it at the deadline.
    """
    provider = OneLongCommand("sleep 300")
    volume = workspace_volume[1]
    learned: list[float] = []
    mark_lost = Lease.mark_lost
    leases: list[Lease] = []
    made = Lease.__init__

    def marked(lease: Lease) -> None:
        learned.append(time.monotonic())
        mark_lost(lease)

    def kept(lease: Lease, *args: Any, **kwargs: Any) -> None:
        made(lease, *args, **kwargs)
        leases.append(lease)

    monkeypatch.setattr(Lease, "mark_lost", marked)
    monkeypatch.setattr(Lease, "__init__", kept)
    renew_lease = held.renew_lease
    slow = asyncio.Event()
    hanging = asyncio.Event()
    hung = [0]

    async def renew(*args: Any, **kwargs: Any) -> datetime:
        if slow.is_set() and hung[0] < slow_renewals:
            hung[0] += 1
            hanging.set()
            await asyncio.sleep(60)
        return await renew_lease(*args, **kwargs)

    monkeypatch.setattr(held, "renew_lease", renew)

    async def body(engine: AsyncEngine, _: AnthropicProvider) -> LostDuringACommand:
        async with engine.begin() as conn:
            await stack.create(conn, {"prompt": "wait"})
            claimed = await claim_job(conn, worker_id="w1", lease=timedelta(seconds=2))
        assert claimed is not None
        run = asyncio.create_task(
            run_job(
                engine,
                provider,
                default_tools(sandbox=OwnClientSandbox(settings)),
                claimed,
                stack.settings(lease=worker_lease, heartbeat=0.5),
            )
        )
        async with asyncio.timeout(30):
            while not (found := await asyncio.to_thread(our_containers, volume)):  # noqa: ASYNC110 - Docker has no event to wait on
                await asyncio.sleep(0.1)
            while not await asyncio.to_thread(running, found[0]):  # noqa: ASYNC110 - Docker has no event to wait on
                await asyncio.sleep(0.1)
        if slow_renewals:
            slow.set()
            hung_one = asyncio.ensure_future(hanging.wait())
            await asyncio.wait({hung_one, run}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
            hung_one.cancel()
            assert hanging.is_set() or run.done(), "no renewal hung in 5 s"
        # Another worker takes the job: the first one's next renewal is refused.
        async with engine.begin() as conn:
            await expire_lease(conn, claimed.id)
            assert await claim_job(conn, worker_id="w2") is not None
        taken_at = time.monotonic()
        await asyncio.wait({run}, timeout=30)
        if not run.done():
            run.cancel()
            await asyncio.wait({run})
            raise AssertionError("the run did not end in 30 s of the takeover")
        status = run.result()
        done = time.monotonic()
        assert len(learned) <= 1, f"the lease was marked lost {len(learned)} times"
        (lease,) = [each for each in leases if each.job_id == claimed.id]
        # Final once passed: a renewal answered later does not move it.
        deadline = lease._deadline
        lost_at = min([*learned, deadline])
        assert lost_at <= done, "the run ended before the worker could no longer rely on its lease"
        ended_by = "refused" if learned and learned[0] == lost_at else "deadline"
        # Before the loop closes, as in halted_during_a_call.
        left = await asyncio.to_thread(our_containers, volume)
        return LostDuringACommand(
            status, done - lost_at, done - taken_at, left, hung[0], ended_by, len(learned)
        )

    return stack.run(body)


def test_a_lost_lease_kills_a_running_command(
    stack: Stack,
    workspace_volume: tuple[Path, str],
    settings: SandboxSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its result would be refused by the fenced write: there is nothing to wait for.

    Timed from the refused renewal that tells the worker its lease is gone: its
    own lease is 60 s, so its deadline cannot end the run first. How long the
    refusal takes after the takeover is the heartbeat's part, not the halt's.
    """
    assert stack.workspace_root == workspace_volume[0]

    lost = lost_during_a_command(stack, workspace_volume, settings, monkeypatch)
    left = lost.left

    assert (lost.ended_by, lost.marked_lost) == ("refused", 1)
    # Dropped, not ended: the job is the other worker's now.
    assert lost.status is None
    assert lost.took < 5.0
    assert left == []


def test_a_lost_lease_kills_a_running_command_after_a_renewal_timed_out(
    stack: Stack,
    workspace_volume: tuple[Path, str],
    settings: SandboxSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A renewal that times out is logged and the next one tried: it does not count
    against the time from the refused renewal to the kill."""
    assert stack.workspace_root == workspace_volume[0]

    lost = lost_during_a_command(stack, workspace_volume, settings, monkeypatch, slow_renewals=1)

    assert lost.timed_out == 1
    assert (lost.ended_by, lost.marked_lost) == ("refused", 1)
    assert lost.status is None
    assert lost.took < 5.0, (
        f"{lost.took:.1f} s from the {lost.ended_by} end, "
        f"{lost.from_takeover:.1f} s from the takeover"
    )
    assert lost.left == []


def test_renewals_that_hang_for_a_whole_lease_end_a_running_command_at_its_deadline(
    stack: Stack,
    workspace_volume: tuple[Path, str],
    settings: SandboxSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No renewal reaches the database, so none is refused: the lease's deadline ends
    the run (ADR 0057), and the kill is timed from it."""
    assert stack.workspace_root == workspace_volume[0]

    lost = lost_during_a_command(
        stack, workspace_volume, settings, monkeypatch, slow_renewals=1000, worker_lease=2.0
    )

    assert (lost.ended_by, lost.marked_lost) == ("deadline", 0)
    assert lost.status is None
    assert lost.took < 5.0, f"{lost.took:.1f} s from the deadline"
    assert lost.left == []


# The workspace watcher (ADR 0014)

# Writes 1 MiB every 0.2 s, 60 times: 60 MiB in about 12 s if nothing stops it.
# At 5 MiB/s, the 8 MiB margin of the test below covers 1.6 s of writing past
# the limit: the 0.2 s interval, the walk and the kill, also on a loaded host.
WRITER = (
    "i=0; while [ $i -lt 60 ]; do head -c 1048576 /dev/zero > part-$i;"
    " i=$((i+1)); sleep 0.2; done; echo wrote it all"
)


def measured(path: Path) -> int:
    return workspace_size(path, Bounds(2**40, 10**9, time.monotonic() + 60))


def tool_call(tool: SandboxTool, root: Path, job_id: uuid.UUID, command: str) -> ToolResult:
    call = ToolCall(root / str(job_id), {"command": command}, f"{job_id}:toolu_1", 1)
    return asyncio.run(tool.run(call))


def test_a_command_that_writes_past_the_workspace_limit_is_stopped(
    settings: SandboxSettings, workspace_volume: tuple[Path, str]
) -> None:
    """Soft: the overshoot is what the command writes in one interval plus the kill."""
    root, volume = workspace_volume
    job_id = new_workspace(root)
    limit = dataclasses.replace(settings, workspace_limit=8 * MIB, watch_interval=0.2)
    tool = run_shell_tool(OwnClientSandbox(limit))

    started = time.monotonic()
    result = tool_call(tool, root, job_id, WRITER)
    took = time.monotonic() - started
    size = measured(root / str(job_id))

    assert result.is_error
    assert result.content.startswith("[stopped: the job's workspace holds ")
    assert "holds more than its limit of 8.0 MiB" in result.content
    # Stopped long before the command's 12 s, and close to the limit.
    assert took < 5
    assert 8 * MIB < size < 16 * MIB
    # The container is gone: nothing writes on.
    assert our_containers(volume) == []
    time.sleep(0.5)
    assert measured(root / str(job_id)) == size


def test_a_workspace_over_its_limit_runs_no_command(
    settings: SandboxSettings, workspace_volume: tuple[Path, str]
) -> None:
    root = workspace_volume[0]
    job_id = new_workspace(root)
    (root / str(job_id) / "big").write_bytes(b"b" * (2 * MIB))
    limit = dataclasses.replace(settings, workspace_limit=MIB)

    result = tool_call(run_shell_tool(OwnClientSandbox(limit)), root, job_id, "touch ran")

    assert result.is_error
    assert result.content.endswith("its limit of 1.0 MiB. The command did not start.")
    assert not (root / str(job_id) / "ran").exists()
