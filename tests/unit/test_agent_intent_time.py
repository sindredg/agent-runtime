"""An agent job's tool call carries the time the database wrote its intent.

`create_issue` asks Gitea only for issues updated since shortly before then
(ADR 0054). The check of an interrupted call gets the interrupted intent's
time; a run gets the time of the intent it just wrote, for the lookup it
makes itself after an answer that does not say.
"""

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from runtime.failpoints import Failpoints
from runtime.store.jobs import Job
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind
from runtime.tools.base import CheckAnswer, Tool, ToolCall, ToolRegistry, ToolResult
from runtime.worker import agent
from runtime.worker.halt import Halt
from runtime.worker.lease import Lease
from runtime.worker.replay import replay

JOB = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947906")
NOW = datetime(2026, 12, 14, 19, 17, 21, 620188, tzinfo=UTC)
INPUT = {"line": "the build fails"}


class Writer:
    """Records steps as StepWriter does, each at the next second of the database clock."""

    def __init__(self) -> None:
        self.steps: list[Step] = []

    async def append(self, kind: StepKind, payload: dict[str, Any], *, tokens: int = 0) -> Step:
        at = NOW + timedelta(seconds=len(self.steps) + 1)
        step = Step(JOB, 10 + len(self.steps), kind, payload, 2, at)
        self.steps.append(step)
        return step


class Note:
    """A tool in the worker that records the call of each run and each check."""

    def __init__(self) -> None:
        self.runs: list[ToolCall] = []
        self.checks: list[ToolCall] = []

    def run(self, call: ToolCall) -> ToolResult:
        self.runs.append(call)
        return ToolResult("noted")

    def check(self, call: ToolCall) -> CheckAnswer:
        self.checks.append(call)
        return ToolResult("noted, found")

    def tool(self) -> Tool:
        return Tool("note", "Note a line.", {"type": "object"}, self.run, check=self.check)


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
        takeovers=1,
        cancel_requested=False,
        error=None,
        created_at=NOW,
    )


def log(*more: Step) -> list[Step]:
    """A model response with one call of `note`, and `more` after it."""
    response = {
        "id": "msg_1",
        "content": [{"type": "tool_use", "id": "toolu_1", "name": "note", "input": INPUT}],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    request = {"model": "m", "max_tokens": 9, "messages": 1}
    return [
        Step(JOB, 1, StepKind.MODEL_REQUEST, request, 1, NOW - timedelta(hours=3)),
        Step(JOB, 2, StepKind.MODEL_RESPONSE, response, 1, NOW - timedelta(hours=3)),
        *more,
    ]


def next_call(steps: list[Step]) -> tuple[Writer, Note]:
    """Deal with the open call as a worker does."""
    writer, note = Writer(), Note()

    async def go() -> None:
        await asyncio.wait_for(
            agent._next_tool_call(
                writer,  # type: ignore[arg-type]
                ToolRegistry([note.tool()]),
                held_job(),
                Path("/workspaces") / str(JOB),
                Lease(JOB, 2, timedelta(seconds=30), claimed_at=time.monotonic()),
                replay("go", steps),
                Failpoints(),
                asyncio.Event(),
                None,
                Halt(JOB),
            ),
            timeout=10,
        )

    asyncio.run(go())
    return writer, note


def test_the_check_of_an_interrupted_call_gets_its_intent_s_time() -> None:
    written = NOW - timedelta(hours=2)
    payload = {"tool_use_id": "toolu_1", "name": "note", "input": INPUT}
    writer, note = next_call(log(Step(JOB, 3, StepKind.TOOL_INTENT, payload, 1, written)))
    (checked,) = note.checks
    assert checked.intent_at == written
    assert note.runs == []
    assert [step.payload.get("recovered") for step in writer.steps] == [True]


def test_a_run_gets_the_time_of_the_intent_it_wrote() -> None:
    writer, note = next_call(log())
    intent, _ = writer.steps
    assert intent.kind is StepKind.TOOL_INTENT
    (run,) = note.runs
    assert run.intent_at == intent.created_at
    assert note.checks == []
