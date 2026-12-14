"""A sandboxed call's bounds count from before its intent, where a takeover's wait counts from.

A worker that takes the job over waits until the intent plus `ends_within`
(ADR 0008). The intent's time is the start of its write. A slow write, or a
wait for the call's turn after it, must not move the call's own start bound
later: its container could then still run when the wait is over.
"""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from runtime.failpoints import Failpoints
from runtime.sandbox import runner
from runtime.sandbox.docker import REQUEST_TIMEOUT
from runtime.sandbox.runner import Sandbox, SandboxSettings, ends_within
from runtime.store.jobs import Job
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind
from runtime.tools.base import ToolRegistry
from runtime.tools.run_shell import run_shell_tool
from runtime.worker import agent
from runtime.worker.halt import Halt
from runtime.worker.lease import Lease
from runtime.worker.replay import Replay, replay

JOB = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947906")
NOW = datetime.now(UTC)


class Docker:
    """Answers every request at once. Notes when each start request was sent."""

    def __init__(self) -> None:
        self.starts: list[float] = []

    async def create(self, name: str, config: dict[str, Any]) -> None:
        return None

    @asynccontextmanager
    async def attach(self, name: str) -> AsyncIterator[AsyncIterator[bytes]]:
        async def stream() -> AsyncIterator[bytes]:
            # The command says nothing.
            nothing: tuple[bytes, ...] = ()
            for chunk in nothing:
                yield chunk

        yield stream()

    async def start(self, name: str) -> None:
        self.starts.append(time.monotonic())

    async def wait(self, name: str) -> int:
        return 0

    async def remove(self, name: str) -> None:
        return None


class SlowWriter:
    """Takes `takes` seconds to write the intent. Notes when its write began: its `created_at`."""

    def __init__(self, takes: float) -> None:
        self.takes = takes
        self.intent_at: float | None = None
        self.steps: list[tuple[StepKind, dict[str, Any]]] = []

    async def append(self, kind: StepKind, payload: dict[str, Any], *, tokens: int = 0) -> Step:
        if kind is StepKind.TOOL_INTENT:
            self.intent_at = time.monotonic()
            await asyncio.sleep(self.takes)
        self.steps.append((kind, payload))
        return Step(JOB, 2 + len(self.steps), kind, payload, 2, NOW)


def an_open_shell_call() -> Replay:
    response = {
        "id": "msg_1",
        "content": [
            {"type": "tool_use", "id": "toolu_1", "name": "run_shell", "input": {"command": "true"}}
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    request = {"model": "m", "max_tokens": 9, "messages": 1}
    return replay(
        "go",
        [
            Step(JOB, 1, StepKind.MODEL_REQUEST, request, 2, NOW),
            Step(JOB, 2, StepKind.MODEL_RESPONSE, response, 2, NOW),
        ],
    )


def held_job() -> Job:
    return Job(
        id=JOB,
        status=JobStatus.RUNNING,
        spec={"prompt": "go"},
        token_budget=1000,
        tokens_used=2,
        deadline=NOW + timedelta(hours=1),
        not_before=None,
        lease_owner="w",
        lease_expires_at=None,
        lease_epoch=2,
        takeovers=0,
        cancel_requested=False,
        error=None,
        created_at=NOW,
    )


def run_the_call(settings: SandboxSettings, write_takes: float) -> tuple[SlowWriter, Docker]:
    """Deal with the open call as a worker does, with a write of the intent that takes this long."""
    writer, docker = SlowWriter(write_takes), Docker()
    sandbox = Sandbox(docker, settings)  # type: ignore[arg-type]

    async def go() -> None:
        await asyncio.wait_for(
            agent._next_tool_call(
                writer,  # type: ignore[arg-type]
                ToolRegistry([run_shell_tool(sandbox)]),
                held_job(),
                Path("/workspaces") / str(JOB),
                Lease(JOB, 2, timedelta(seconds=30), claimed_at=time.monotonic()),
                an_open_shell_call(),
                Failpoints(),
                asyncio.Event(),
                None,
                Halt(JOB),
            ),
            timeout=10,
        )

    asyncio.run(go())
    return writer, docker


def latest_end(settings: SandboxSettings, start: float) -> float:
    """The latest a container whose start was asked for at `start` can still run."""
    return start + REQUEST_TIMEOUT + settings.timeout + runner.KILL_MARGIN


def test_a_slow_write_of_the_intent_leaves_no_container_past_the_takeovers_wait() -> None:
    """Counted from after the write, the start bound would still let Docker start the command."""
    settings = SandboxSettings(image="i", volume="v", start_within=0.5)

    writer, docker = run_the_call(settings, write_takes=0.6)

    assert writer.intent_at is not None
    waited_until = writer.intent_at + ends_within(settings)
    assert all(latest_end(settings, start) <= waited_until for start in docker.starts)
    # Here the write took the whole start bound: the command did not start.
    assert docker.starts == []
    kinds = [kind for kind, _ in writer.steps]
    assert kinds == [StepKind.TOOL_INTENT, StepKind.TOOL_RESULT]
    result = writer.steps[-1][1]
    assert result["is_error"] is True
    assert result["content"].startswith("the sandbox could not start the command")


def test_a_call_whose_intent_is_written_at_once_starts_within_the_wait() -> None:
    settings = SandboxSettings(image="i", volume="v", start_within=5.0)

    writer, docker = run_the_call(settings, write_takes=0.0)

    assert writer.intent_at is not None
    assert len(docker.starts) == 1
    assert latest_end(settings, docker.starts[0]) <= writer.intent_at + ends_within(settings)
    assert writer.steps[-1][1]["is_error"] is False
