"""The runtime tools of `claude_code` jobs on the worker's model port, in process.

The app is driven as uvicorn drives it, through ASGI messages. The tools
are stand-ins that run in the worker's threads, and the step log is a
stand-in writer. The database clock is a stand-in too: it starts at NOW and
runs with the worker's own clock. The same route behind the real worker,
container and tracker is in `tests/integration/test_runtime_tools.py`.
"""

import asyncio
import copy
import dataclasses
import gc
import hashlib
import json
import logging
import threading
import time
import uuid
import weakref
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import httpx2
import pytest
from asyncpg import CheckViolationError

from fake_provider.messages import encode_sse, stream_events
from runtime.config import ProviderConfig
from runtime.failpoints import Failpoints
from runtime.store import held
from runtime.store.held import LeaseLost
from runtime.store.jobs import Job
from runtime.store.kinds import JobKind
from runtime.store.payload import check_json
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind
from runtime.tools.base import CheckAnswer, CheckOutcome, Tool, ToolCall, ToolResult
from runtime.tools.create_issue import create_issue_tool
from runtime.tools.registration import ToolsRefused, entry_points, load_tools, worker_tools
from runtime.tools.sandboxed import SandboxTool
from runtime.tools.trackers import FakeTracker
from runtime.worker import model_proxy, runtime_tools, tool_calls
from runtime.worker.halt import Halt, Halted, HaltReason
from runtime.worker.held_job import HeldJob, JobFailed, StepWriter, StoreUnreachable, race
from runtime.worker.lease import Lease
from runtime.worker.model_proxy import (
    DEADLINE_TEXT,
    REFUSAL_CAP,
    REFUSAL_CAP_TEXT,
    UNLOGGED_LINE,
    ModelProxy,
    Refused,
)
from runtime.worker.model_proxy import REFUSED_LINE as MODEL_REFUSED_LINE
from runtime.worker.runtime_tools import (
    ANSWERED_LINE,
    CAP_TEXT,
    CHECKED_LINE,
    FAILED_TEXT,
    MAX_INPUT,
    REFUSED_LINE,
    REPLAY_CAP,
    REPLAY_TEXT,
    UNKNOWN_TEXT,
    WRITE_CAP,
    RuntimeTools,
    call_key,
    operation_id,
)

JOB = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947906")
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
MODEL = "claude-code-test"
PROVIDER = ProviderConfig(
    api_key="sk-the-providers-key", base_url="http://upstream.test/", model=MODEL, max_tokens=1
)
WORKSPACE = Path("/workspaces") / str(JOB)
# Text only a tool's or a check's error holds: it must never reach the container.
PRIVATE = "tracker.internal:8443/a-path-of-the-tracker"
# A bound short enough that a test waits it out.
BOUND = 0.05


# The database clock


class Clock:
    """The database clock: NOW when the test starts, then the worker's own pace."""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.asked: list[datetime] = []
        # The worker's monotonic time at each read of `database_now`.
        self.reads: list[float] = []

    def now(self) -> datetime:
        return NOW + timedelta(seconds=time.monotonic() - self.started)

    async def seconds_until(self, engine: object, when: datetime) -> float:
        self.asked.append(when)
        return (when - self.now()).total_seconds()

    async def database_now(self, engine: object) -> datetime:
        self.reads.append(time.monotonic())
        # The answer takes a moment, as the database's does.
        await asyncio.sleep(0.001)
        return self.now()


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    found = Clock()
    monkeypatch.setattr(runtime_tools, "seconds_until", found.seconds_until)
    monkeypatch.setattr(runtime_tools, "database_now", found.database_now)
    return found


# The tools


@dataclass
class Fake:
    """A tool in the worker that records each run and each check.

    `gate`, when set, holds each run until it is set. `answers` are the run's
    results in turn; the last one repeats.
    """

    name: str = "note"
    answers: list[ToolResult | BaseException] = field(default_factory=lambda: [ToolResult("noted")])
    check_answer: CheckAnswer | Exception = CheckOutcome.NOT_DONE
    ends_within: float | None = BOUND
    gate: threading.Event | None = None
    # Called in the check's thread, before it answers.
    on_check: Callable[[], None] | None = None
    runs: list[ToolCall] = field(default_factory=list)
    checks: list[tuple[float, ToolCall]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def run(self, call: ToolCall) -> ToolResult:
        with self.lock:
            self.runs.append(call)
            answer = self.answers[min(len(self.runs), len(self.answers)) - 1]
        if self.gate is not None:
            self.gate.wait(10)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def check(self, call: ToolCall) -> CheckAnswer:
        with self.lock:
            self.checks.append((time.monotonic(), call))
        if self.on_check is not None:
            self.on_check()
        if isinstance(self.check_answer, Exception):
            raise self.check_answer
        return self.check_answer

    def tool(self) -> Tool:
        return Tool(
            name=self.name,
            description="Note a line.",
            input_schema={"type": "object"},
            run=self.run,
            check=self.check,
            ends_within=self.ends_within,
        )


# The claim


class Writer:
    """Records steps as StepWriter does, at the database clock's time.

    `turn` makes the append of a kind wait until its event, as for the append before
    it; then `admit` is asked. `hold` makes it wait after that, as for the database,
    and `fail` makes it raise. `after` is called once a step of its kind is recorded.
    """

    def __init__(self, clock: Clock, last_seq: int = 0) -> None:
        self.clock = clock
        self.engine = None
        self.last_seq = last_seq
        self.steps: list[Step] = []
        self.tokens_added = 0
        self.turn: dict[StepKind, asyncio.Event] = {}
        self.hold: dict[StepKind, asyncio.Event] = {}
        self.fail: dict[StepKind, BaseException] = {}
        self.after: dict[StepKind, Callable[[], None]] = {}

    async def append(
        self,
        kind: StepKind,
        payload: dict[str, Any],
        *,
        tokens: int = 0,
        admit: Callable[[], None] | None = None,
    ) -> Step:
        check_json(payload)
        if kind in self.turn:
            await self.turn[kind].wait()
        if admit is not None:
            admit()
        if kind in self.hold:
            await self.hold[kind].wait()
        if kind in self.fail:
            raise self.fail[kind]
        self.last_seq += 1
        step = Step(JOB, self.last_seq, kind, payload, 3, self.clock.now())
        self.steps.append(step)
        if kind in self.after:
            self.after[kind]()
        return step

    def of(self, kind: StepKind) -> list[dict[str, Any]]:
        return [step.payload for step in self.steps if step.kind is kind]


def a_job(takeovers: int = 0) -> Job:
    return Job(
        id=JOB,
        status=JobStatus.RUNNING,
        spec={"prompt": "Build it."},
        token_budget=1_000_000,
        tokens_used=0,
        deadline=NOW + timedelta(hours=1),
        not_before=None,
        lease_owner="w",
        lease_expires_at=None,
        lease_epoch=3,
        takeovers=takeovers,
        cancel_requested=False,
        error=None,
        created_at=NOW,
    )


@dataclass
class Claim:
    proxy: ModelProxy
    tools: RuntimeTools
    state: Any
    writer: Writer
    running: HeldJob
    # The claim's close, once `end` began it.
    closing: asyncio.Future[None] | None = None


def sse() -> bytes:
    message = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": [{"type": "text", "text": "Done."}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 2},
    }
    return b"".join(encode_sse(event, data) for event, data in stream_events(message))


async def upstream(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=sse())


def a_claim(
    clock: Clock,
    *tools: Tool,
    steps: Iterable[Step] = (),
    takeovers: int = 0,
    failpoints: Failpoints | None = None,
    proxy: ModelProxy | None = None,
) -> Claim:
    """A registered claim on a proxy that serves `tools`. Called inside the test's event loop."""
    listed = list(steps)
    served = RuntimeTools(tools)
    if proxy is None:
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(upstream))
        proxy = ModelProxy(PROVIDER, client=client, checks=ThreadPoolExecutor(1), tools=served)
    writer = Writer(clock, listed[-1].seq if listed else 0)
    lease = Lease(JOB, 3, timedelta(hours=1), claimed_at=0.0, clock=lambda: 1.0)
    running = HeldJob(
        a_job(takeovers),
        lease,
        Halt(JOB),
        asyncio.Event(),
        writer,  # type: ignore[arg-type]
        listed,
    )
    state = proxy.register(running, MODEL, workspace=WORKSPACE, failpoints=failpoints)
    return Claim(proxy, served, state, writer, running)


@dataclass
class Answered:
    status: int
    headers: dict[str, str]
    body: bytes
    # Whether the app read the request body.
    read: bool = False

    @property
    def json(self) -> Any:
        return json.loads(self.body)


async def ask(
    claim: Claim,
    body: bytes | dict[str, Any] = b"{}",
    *,
    name: str = "note",
    path: str | None = None,
    method: str = "POST",
    token: str | None = None,
    headers: tuple[tuple[bytes, bytes], ...] = (),
    gone: asyncio.Event | None = None,
    held: asyncio.Event | None = None,
) -> Answered:
    """One request through the app, as uvicorn passes it.

    `gone` set: the client closes. `held`: the body arrives once it is set.
    """
    raw = json.dumps(body).encode() if isinstance(body, dict) else body
    sent: list[dict[str, Any]] = []
    answered = Answered(0, {}, b"")
    first = True

    async def receive() -> dict[str, Any]:
        nonlocal first
        if first:
            first = False
            answered.read = True
            if held is not None:
                await held.wait()
            return {"type": "http.request", "body": raw, "more_body": False}
        await (gone or asyncio.Event()).wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    key = claim.state.token if token is None else token
    scope = {
        "type": "http",
        "method": method,
        "path": f"/v1/runtime/tools/{name}" if path is None else path,
        "query_string": b"",
        "headers": [(b"authorization", b"Bearer " + key.encode()), *headers],
    }
    await claim.proxy(scope, receive, send)
    for message in sent:
        if message["type"] == "http.response.start":
            answered.status = message["status"]
            answered.headers = {k.decode(): v.decode() for k, v in message["headers"]}
        else:
            answered.body += message.get("body", b"")
    return answered


# A guard against a hang, not a bound any test asserts: starting the check processes
# took more than 20 s on a loaded host.
SCENARIO_HANG = 120


def in_loop[T](scenario: Callable[[], Awaitable[T]]) -> T:
    async def bounded() -> T:
        async with asyncio.timeout(SCENARIO_HANG):
            return await scenario()

    return asyncio.run(bounded())


async def settle(claim: Claim) -> None:
    """Wait for the claim's calls to end."""
    while claim.state.tasks:
        await asyncio.wait(set(claim.state.tasks))


async def until(check: Callable[[], bool]) -> None:
    while not check():  # noqa: ASYNC110 - the app has no event for each state
        await asyncio.sleep(0.005)


def result_of(answered: Answered) -> tuple[str, bool]:
    assert answered.status == 200, answered.body
    found = answered.json
    assert set(found) == {"content", "is_error"}
    return found["content"], found["is_error"]


INPUT = {"line": "the build fails"}
OPERATION = operation_id(JOB, "note", INPUT)


def earlier(*kinds_and_payloads: tuple[StepKind, dict[str, Any]], age: float = 3600) -> list[Step]:
    """Steps of an earlier claim, written `age` seconds before NOW by the database clock."""
    at = NOW - timedelta(seconds=age)
    return [
        Step(JOB, seq, kind, payload, 2, at)
        for seq, (kind, payload) in enumerate(kinds_and_payloads, start=1)
    ]


def intent(
    value: dict[str, Any] = INPUT, name: str = "note", bound: float = BOUND
) -> tuple[StepKind, dict[str, Any]]:
    return StepKind.TOOL_INTENT, {
        "operation_id": operation_id(JOB, name, value),
        "name": name,
        "input": value,
        "ends_within": bound,
    }


def result(
    content: str, *, is_error: bool, value: dict[str, Any] = INPUT
) -> tuple[StepKind, dict[str, Any]]:
    return StepKind.TOOL_RESULT, {
        "operation_id": operation_id(JOB, "note", value),
        "content": content,
        "is_error": is_error,
    }


# The list and one call


def test_the_list_names_each_tool_by_its_definition(clock: Clock) -> None:
    fake = Fake()

    async def scenario() -> Answered:
        claim = a_claim(clock, fake.tool())
        return await ask(claim, b"", path="/v1/runtime/tools", method="GET")

    answered = in_loop(scenario)
    assert answered.status == 200
    assert answered.headers["content-type"] == "application/json"
    assert answered.json == [fake.tool().definition()]


def test_a_call_writes_its_intent_runs_the_tool_and_answers_once_its_result_is_committed(
    clock: Clock,
) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered, bool]:
        claim = a_claim(clock, fake.tool())
        claim.writer.hold[StepKind.TOOL_RESULT] = asyncio.Event()
        asking = asyncio.ensure_future(ask(claim, INPUT))
        await until(lambda: len(fake.runs) == 1)
        await asyncio.sleep(0.05)
        early = asking.done()
        claim.writer.hold[StepKind.TOOL_RESULT].set()
        return claim, await asking, early

    claim, answered, early = in_loop(scenario)
    assert early is False
    assert result_of(answered) == ("noted", False)
    assert [step.kind for step in claim.writer.steps] == [
        StepKind.TOOL_INTENT,
        StepKind.TOOL_RESULT,
    ]
    assert claim.writer.of(StepKind.TOOL_INTENT) == [
        {"operation_id": OPERATION, "name": "note", "input": INPUT, "ends_within": BOUND}
    ]
    assert claim.writer.of(StepKind.TOOL_RESULT) == [
        {"operation_id": OPERATION, "content": "noted", "is_error": False}
    ]
    (call,) = fake.runs
    assert (call.workspace, call.input, call.operation_id, call.lease_epoch) == (
        WORKSPACE,
        INPUT,
        OPERATION,
        3,
    )
    assert call.started is not None
    assert call.scope is None
    assert fake.checks == []


def test_the_key_is_the_name_and_the_input_as_canonical_json() -> None:
    text = json.dumps(["note", {"b": "é", "a": 1}], sort_keys=True, separators=(",", ":"))
    expected = hashlib.sha256(
        text.encode("ascii").decode("unicode_escape").encode("utf-8")
    ).hexdigest()
    assert call_key("note", {"b": "é", "a": 1}) == expected
    assert call_key("note", {"a": 1, "b": "é"}) == expected
    assert operation_id(JOB, "note", {"a": 1, "b": "é"}) == f"{JOB}:{expected[:32]}"
    # A number is its own content: 1 and 1.0 are two calls.
    assert call_key("note", {"a": 1}) != call_key("note", {"a": 1.0})
    assert call_key("note", {}) != call_key("other", {})


def test_the_same_content_in_another_order_is_one_operation_and_a_float_is_another(
    clock: Clock,
) -> None:
    fake = Fake()

    async def scenario() -> list[Answered]:
        claim = a_claim(clock, fake.tool())
        return [
            await ask(claim, b'{"a": 1, "b": 2}'),
            await ask(claim, b'{"b": 2, "a": 1}'),
            await ask(claim, b'{"b": 2, "a": 1.0}'),
        ]

    answered = in_loop(scenario)
    assert [result_of(each) for each in answered] == [("noted", False)] * 3
    assert [call.input for call in fake.runs] == [{"a": 1, "b": 2}, {"b": 2, "a": 1.0}]


# An ended claim's token


def test_a_call_with_the_token_of_an_ended_claim_gets_401_and_nothing_runs(clock: Clock) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered, Answered]:
        claim = a_claim(clock, fake.tool())
        # As the claim's end does, in `ClaudeCode.run`.
        claim.proxy.unregister(claim.state)
        listed = await ask(claim, b"", path="/v1/runtime/tools", method="GET")
        return claim, await ask(claim, INPUT), listed

    claim, answered, listed = in_loop(scenario)
    assert answered.status == listed.status == 401
    # The 401 of a token no claim holds: not the one of a claim that is ending.
    assert answered.json["error"]["message"] == "unknown key"
    assert answered.read is False
    assert claim.writer.steps == []
    assert fake.runs == []


def test_an_unknown_token_gets_401_before_the_name_or_the_body_is_read(clock: Clock) -> None:
    async def scenario() -> Answered:
        claim = a_claim(clock, Fake().tool())
        return await ask(claim, INPUT, name="Not-A-Name", token="not-a-token")  # noqa: S106 - a made-up token

    answered = in_loop(scenario)
    assert answered.status == 401
    assert answered.read is False


@pytest.mark.parametrize(
    ("end", "status", "message"),
    [
        ("deadline", 400, DEADLINE_TEXT),
        ("budget", 503, "the worker is ending the claim"),
        ("stop", 503, "the worker is ending the claim"),
        ("lease", 401, "the claim is over"),
    ],
)
def test_a_claim_that_is_ending_starts_no_tool_call(
    clock: Clock, end: str, status: int, message: str
) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered, Answered]:
        claim = a_claim(clock, fake.tool())
        running = claim.running
        if end == "deadline":
            running.halt.set(HaltReason.DEADLINE)
        elif end == "budget":
            claim.state.over_budget.set_result("over")
        elif end == "stop":
            running.stop.set()
        else:
            running.lease.mark_lost()
        listed = await ask(claim, b"", path="/v1/runtime/tools", method="GET")
        return claim, listed, await ask(claim, INPUT)

    claim, listed, answered = in_loop(scenario)
    assert answered.status == listed.status == status
    assert answered.json["error"]["message"] == listed.json["error"]["message"] == message
    # Refused at the top of the route: the body is not read.
    assert answered.read is False
    assert claim.writer.steps == []
    assert fake.runs == []


def test_the_refusal_lines_of_a_claim_ending_for_its_budget_share_one_bound_on_both_ports(
    clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """Tool calls answered 503 as the claim ends, then model calls refused for a header."""
    fake = Fake()
    tool_calls, model_calls = 60, 60
    caplog.set_level(logging.INFO, logger="runtime.worker")

    async def scenario() -> list[int]:
        claim = a_claim(clock, fake.tool())
        claim.state.over_budget.set_result("over")
        statuses = [(await ask(claim, INPUT)).status for _ in range(tool_calls)]
        for _ in range(model_calls):
            answered = await ask(claim, b"{}", path="/v1/messages", headers=((b"x-app", b"\x01"),))
            statuses.append(answered.status)
        return statuses

    statuses = in_loop(scenario)
    assert statuses == [503] * tool_calls + [400] * model_calls
    lines = [r.getMessage() for r in caplog.records]
    assert lines.count(REFUSED_LINE) == tool_calls
    assert lines.count(MODEL_REFUSED_LINE) == REFUSAL_CAP - tool_calls
    (unlogged,) = [r for r in caplog.records if r.getMessage() == UNLOGGED_LINE]
    assert (unlogged.job_id, unlogged.cap) == (JOB, REFUSAL_CAP)  # type: ignore[attr-defined]
    assert fake.runs == []


# A check that cannot tell


def test_an_interrupted_call_whose_check_cannot_tell_gets_an_error_and_no_step(
    clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    fake = Fake(check_answer=CheckOutcome.UNKNOWN)
    caplog.set_level(logging.INFO, logger="runtime.worker")

    async def scenario() -> tuple[Claim, list[Answered]]:
        claim = a_claim(clock, fake.tool(), steps=earlier(intent()))
        return claim, [await ask(claim, INPUT), await ask(claim, INPUT)]

    claim, answered = in_loop(scenario)
    assert [result_of(each) for each in answered] == [(UNKNOWN_TEXT, True)] * 2
    assert claim.writer.steps == []
    assert fake.runs == []
    # The same call later asks the check again. Each answer is a refusal, and logs one.
    assert len(fake.checks) == 2
    assert claim.state.refusals == 2
    refused = [r for r in caplog.records if r.getMessage() == REFUSED_LINE]
    logged = [(getattr(r, "status", None), getattr(r, "error_type", None)) for r in refused]
    assert logged == [(200, "check_unknown")] * 2
    # Answered too, after the check's own line.
    lines = [r.getMessage() for r in caplog.records if r.getMessage() != REFUSED_LINE]
    assert lines == [CHECKED_LINE, ANSWERED_LINE] * 2
    sources = [
        getattr(r, "source", None) for r in caplog.records if r.getMessage() == ANSWERED_LINE
    ]
    assert sources == ["check"] * 2


def test_a_check_that_raises_is_unknown_and_its_text_stays_in_the_log(
    clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    fake = Fake(check_answer=RuntimeError(PRIVATE))
    caplog.set_level(logging.INFO, logger="runtime.worker")

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool(), steps=earlier(intent()))
        return claim, await ask(claim, INPUT)

    claim, answered = in_loop(scenario)
    assert result_of(answered) == (UNKNOWN_TEXT, True)
    assert PRIVATE.encode() not in answered.body
    (line,) = [r for r in caplog.records if r.getMessage() == CHECKED_LINE]
    assert getattr(line, "decision", None) == "ask"
    assert PRIVATE in getattr(line, "reason", "")
    assert claim.writer.steps == []


# The same content at once


def test_two_calls_with_the_same_content_at_once_run_the_tool_once(clock: Clock) -> None:
    fake = Fake(gate=threading.Event())

    async def scenario() -> tuple[Claim, list[Answered], dict[str, Any], int]:
        claim = a_claim(clock, fake.tool())
        assert claim.state.tools is not None
        locks = claim.state.tools._locks
        both = [asyncio.ensure_future(ask(claim, INPUT)) for _ in range(2)]
        await until(lambda: OPERATION in locks and locks[OPERATION].users == 2)
        # Time for a second run to start, were the calls not one at a time.
        await asyncio.sleep(0.1)
        runs_while_held = len(fake.runs)
        assert fake.gate is not None
        fake.gate.set()
        answered = list(await asyncio.gather(*both))
        return claim, answered, dict(locks), runs_while_held

    claim, answered, left, runs_while_held = in_loop(scenario)
    assert runs_while_held == 1
    assert [result_of(each) for each in answered] == [("noted", False)] * 2
    assert len(fake.runs) == 1
    assert [step.kind for step in claim.writer.steps] == [
        StepKind.TOOL_INTENT,
        StepKind.TOOL_RESULT,
    ]
    assert fake.checks == []
    # A lock is dropped once no call holds or waits for it.
    assert left == {}


def test_input_that_differs_only_in_a_field_create_issue_does_not_declare_opens_no_second_issue(
    clock: Clock,
) -> None:
    """The extra field gives the call another key. Were it run, the tracker would hold two
    issues with one title and body: the tool refuses it, as its schema does."""
    stored: list[dict[str, Any]] = []

    def tracker(request: httpx2.Request) -> httpx2.Response:
        entry = {"id": len(stored) + 1, **json.loads(request.content)}
        stored.append(entry)
        return httpx2.Response(201, json=entry)

    issue = create_issue_tool(
        FakeTracker("http://tracker.test"), transport=httpx2.MockTransport(tracker)
    )
    plain = {"title": "CI is red", "body": "test_x failed"}

    async def scenario() -> list[Answered]:
        claim = a_claim(clock, issue)
        first = await ask(claim, plain, name="create_issue")
        second = await ask(claim, {**plain, "labels": ["bug"]}, name="create_issue")
        return [first, second]

    first, second = in_loop(scenario)
    assert result_of(first) == ("created issue 1: CI is red", False)
    content, is_error = result_of(second)
    assert is_error, content
    assert len(stored) == 1


# The wait after a takeover


def test_a_repeated_call_after_a_takeover_is_decided_no_earlier_than_its_bound_after_the_intent(
    clock: Clock,
) -> None:
    fake = Fake(ends_within=0.4)
    written = NOW
    steps = [
        Step(
            JOB,
            1,
            StepKind.TOOL_INTENT,
            {"operation_id": OPERATION, "name": "note", "input": INPUT, "ends_within": 0.4},
            2,
            written,
        )
    ]

    async def scenario() -> Answered:
        claim = a_claim(clock, fake.tool(), steps=steps)
        return await ask(claim, INPUT)

    answered = in_loop(scenario)
    assert result_of(answered) == ("noted", False)
    ((checked_at, _),) = fake.checks
    # By the database clock: the intent's own time plus its bound.
    assert clock.asked[0] == written + timedelta(seconds=0.4)
    assert checked_at - clock.started >= 0.4


# What the route refuses


def test_a_body_over_64_kib_by_its_length_gets_413_before_the_body_is_read(clock: Clock) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        length = (b"content-length", str(MAX_INPUT + 1).encode())
        return claim, await ask(claim, b"{}", headers=(length,))

    claim, answered = in_loop(scenario)
    assert answered.status == 413
    assert answered.json["error"]["message"] == "the request body is over 64 KiB"
    assert answered.read is False
    assert (claim.writer.steps, fake.runs, claim.state.refusals) == ([], [], 1)


def padded(size: int) -> bytes:
    """A JSON object of exactly `size` bytes."""
    frame = b'{"line": ""}'
    return frame[:-2] + b"x" * (size - len(frame)) + frame[-2:]


def test_a_body_over_64_kib_gets_413_and_one_of_64_kib_runs(clock: Clock) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered, Answered]:
        claim = a_claim(clock, fake.tool())
        return claim, await ask(claim, padded(MAX_INPUT + 1)), await ask(claim, padded(MAX_INPUT))

    claim, over, within = in_loop(scenario)
    assert over.status == 413
    assert result_of(within) == ("noted", False)
    assert len(fake.runs) == 1
    assert claim.state.refusals == 1


@pytest.mark.parametrize("name", ["nope", "Note", "no-te", "1note", "n" * 65, "note/x", ""])
def test_an_unknown_or_ill_formed_name_gets_404_counted(clock: Clock, name: str) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        return claim, await ask(claim, INPUT, name=name)

    claim, answered = in_loop(scenario)
    assert answered.status == 404
    assert (claim.writer.steps, fake.runs, claim.state.refusals) == ([], [], 1)


def test_the_name_is_matched_before_the_lookup_whatever_the_tools_hold(clock: Clock) -> None:
    """Registration refuses such a name; the route does not rely on it."""
    fake = Fake(name="Note")

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        return claim, await ask(claim, INPUT, name="Note")

    _, answered = in_loop(scenario)
    assert answered.status == 404
    assert fake.runs == []


def test_the_wrong_method_gets_405_counted(clock: Clock) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered, Answered]:
        claim = a_claim(clock, fake.tool())
        on_tool = await ask(claim, b"", method="GET")
        on_list = await ask(claim, INPUT, path="/v1/runtime/tools")
        return claim, on_tool, on_list

    claim, on_tool, on_list = in_loop(scenario)
    assert on_tool.status == on_list.status == 405
    assert (claim.writer.steps, fake.runs, claim.state.refusals) == ([], [], 2)


PARSE = "the input is not JSON the runtime reads"


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"[]", "the input is not a JSON object"),
        (b'"note"', "the input is not a JSON object"),
        (b"1", "the input is not a JSON object"),
        (b"not json", PARSE),
        (b"\xff{}", PARSE),
        (b'{"a": 1, "a": 2}', PARSE),
        (b'{"line": "\\u0000"}', "the input holds a value the runtime cannot store"),
        (b'{"a": NaN}', PARSE),
        (b'{"a": Infinity}', PARSE),
        (b'{"a": 1e999}', PARSE),
        (b'{"a": ' + b"7" * 5000 + b"}", PARSE),
        (b'{"a": ' + b"7" * 200 + b"}", PARSE),
        (b'{"a": "\\ud800"}', "the request body holds text the runtime cannot count"),
        (b'{"a": ' + b"[" * 40 + b"]" * 40 + b"}", "the request body nests more than 32 deep"),
    ],
)
def test_a_body_that_is_not_an_object_a_step_can_hold_gets_400_with_no_step(
    clock: Clock, caplog: pytest.LogCaptureFixture, body: bytes, message: str
) -> None:
    fake = Fake()
    caplog.set_level(logging.INFO, logger="runtime.worker")

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        return claim, await ask(claim, body)

    claim, answered = in_loop(scenario)
    assert answered.status == 400
    assert answered.json["error"]["message"] == message
    assert (claim.writer.steps, fake.runs, claim.state.refusals) == ([], [], 1)
    # One line, with the job, the status and the type: nothing of the body.
    (line,) = [r for r in caplog.records if r.getMessage() == REFUSED_LINE]
    assert (line.job_id, line.status, line.error_type) == (JOB, 400, "invalid_request_error")  # type: ignore[attr-defined]


def test_a_third_tool_call_at_once_gets_429_while_a_model_call_gets_through(clock: Clock) -> None:
    fake = Fake(gate=threading.Event())

    async def scenario() -> tuple[Claim, Answered, Answered, list[Answered]]:
        claim = a_claim(clock, fake.tool())
        two = [asyncio.ensure_future(ask(claim, {"n": n})) for n in range(2)]
        await until(lambda: len(fake.runs) == 2)
        third = await asyncio.wait_for(ask(claim, {"n": 3}), 5)
        model = {
            "model": MODEL,
            "max_tokens": 100,
            "stream": True,
            "messages": [{"role": "user", "content": "Hi."}],
        }
        scope_path = "/v1/messages"
        answered_model = await asyncio.wait_for(ask(claim, model, path=scope_path), 5)
        assert fake.gate is not None
        fake.gate.set()
        return claim, third, answered_model, list(await asyncio.gather(*two))

    claim, third, model, two = in_loop(scenario)
    assert third.status == 429
    assert third.headers["retry-after"] == "1"
    assert model.status == 200
    assert [result_of(each) for each in two] == [("noted", False)] * 2
    assert len(fake.runs) == 2
    assert claim.state.refusals == 1


def test_a_client_that_goes_away_does_not_lose_the_result_step(clock: Clock) -> None:
    fake = Fake(gate=threading.Event())

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        gone = asyncio.Event()
        asking = asyncio.ensure_future(ask(claim, INPUT, gone=gone))
        await until(lambda: len(fake.runs) == 1)
        gone.set()
        answered = await asking
        assert fake.gate is not None
        fake.gate.set()
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert answered.status == 0
    assert claim.writer.of(StepKind.TOOL_RESULT) == [
        {"operation_id": OPERATION, "content": "noted", "is_error": False}
    ]


# The registration point


@dataclass
class Point:
    """An entry point, in memory."""

    name: str
    make: Callable[[Any], Iterable[Any]]
    value: str = "tests:in_memory"
    loaded: int = 0

    def load(self) -> Callable[[Any], Iterable[Any]]:
        self.loaded += 1
        return self.make


def a_tool(name: str = "note", **changes: Any) -> Tool:
    fields: dict[str, Any] = {
        "name": name,
        "description": "Note a line.",
        "input_schema": {"type": "object"},
        "run": lambda call: ToolResult("noted"),
        "ends_within": 1.0,
    }
    fields.update(changes)
    return Tool(**fields)


def test_registration_takes_each_entry_points_tools_with_the_environment_in_order() -> None:
    seen: list[Any] = []

    def make(env: Any) -> list[Tool]:
        seen.append(env)
        return [a_tool("first"), a_tool("second")]

    env = {"SETTING": "1"}
    tools = load_tools(env, [Point("one", make), Point("two", lambda env: [a_tool("third")])])
    assert [tool.name for tool in tools] == ["first", "second", "third"]
    assert seen == [env]


def sandboxed() -> SandboxTool:
    return SandboxTool(
        name="shell",
        description="Run a command.",
        input_schema={"type": "object"},
        command=lambda value: ["true"],
        sandbox=None,  # type: ignore[arg-type]
    )


def raising(env: Any) -> list[Tool]:
    raise RuntimeError("no tracker")


@pytest.mark.parametrize(
    ("points", "says"),
    [
        ([Point("shells", lambda env: [sandboxed()])], "'shell', which runs in a sandbox"),
        ([Point("twice", lambda env: [a_tool(), a_tool()])], "'note', a name another tool has"),
        (
            [Point("one", lambda env: [a_tool()]), Point("two", lambda env: [a_tool()])],
            "'two'",
        ),
        ([Point("badly", lambda env: [a_tool("Bad-Name")])], "'Bad-Name': a name is"),
        ([Point("long", lambda env: [a_tool("n" * 65)])], "a name is"),
        ([Point("listing", lambda env: [a_tool("list")])], "the CLI takes that name for the list"),
        ([Point("free", lambda env: [a_tool(ends_within=None)])], "without ends_within"),
        ([Point("slow", lambda env: [a_tool(ends_within=100.5)])], "ends_within over 100 s"),
        ([Point("gated", lambda env: [a_tool(needs_approval=True)])], "needs approval"),
        ([Point("broken", raising)], "failed: RuntimeError: no tracker"),
        ([Point("odd", lambda env: [{"name": "note"}])], "which is not a Tool"),
    ],
)
def test_registration_refuses_a_tool_that_does_not_fit_naming_its_entry_point(
    points: list[Point], says: str
) -> None:
    with pytest.raises(ToolsRefused) as refused:
        load_tools({}, points)
    assert says in str(refused.value)
    assert f"the tool entry point {points[-1].name!r}" in str(refused.value)


def test_registration_takes_a_bound_of_100_s() -> None:
    (tool,) = load_tools({}, [Point("slowest", lambda env: [a_tool(ends_within=100.0)])])
    assert tool.ends_within == 100.0


def test_a_worker_without_claude_code_reads_no_entry_point() -> None:
    broken = Point("broken", raising)
    assert worker_tools((JobKind.AGENT,), {}, lambda: [broken]) == ()
    assert broken.loaded == 0
    with pytest.raises(ToolsRefused):
        worker_tools((JobKind.AGENT, JobKind.CLAUDE_CODE), {}, lambda: [broken])


def test_the_runtime_declares_create_issue_offered_only_with_a_tracker() -> None:
    (point,) = [point for point in entry_points() if point.name == "create_issue"]
    assert point.value == "runtime.tools.create_issue:runtime_tools"
    assert load_tools({}, [point]) == ()
    (tool,) = load_tools({"TRACKER_URL": "http://fake-tracker:8000"}, [point])
    assert (tool.name, tool.ends_within, tool.needs_approval) == ("create_issue", 12.0, False)


# The cap on intents


def intents(count: int) -> list[Step]:
    return earlier(*(intent({"n": n}) for n in range(count)))


def test_the_call_past_the_cap_of_the_jobs_log_gets_the_fixed_error_and_no_step(
    clock: Clock,
) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool(), steps=intents(WRITE_CAP))
        return claim, await ask(claim, INPUT)

    claim, answered = in_loop(scenario)
    assert result_of(answered) == (CAP_TEXT, True)
    assert (claim.writer.steps, fake.runs, claim.state.refusals) == ([], [], 1)


def test_the_cap_counts_the_log_and_this_claims_intents(clock: Clock) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, list[Answered]]:
        claim = a_claim(clock, fake.tool(), steps=intents(WRITE_CAP - 1))
        return claim, [
            await ask(claim, INPUT),
            await ask(claim, {"other": 1}),
            # A call that succeeded is answered from the log past the cap.
            await ask(claim, INPUT),
        ]

    claim, answered = in_loop(scenario)
    assert [result_of(each) for each in answered] == [
        ("noted", False),
        (CAP_TEXT, True),
        ("noted", False),
    ]
    assert len(fake.runs) == 1
    assert len(claim.writer.of(StepKind.TOOL_INTENT)) == 1
    assert claim.state.refusals == 1


# The intent's time, for a check that asks the tracker for changes since then


def test_the_check_of_an_interrupted_call_gets_its_intent_s_time(clock: Clock) -> None:
    fake = Fake(check_answer=ToolResult("noted, found"))

    async def scenario() -> Answered:
        claim = a_claim(clock, fake.tool(), steps=earlier(intent(), age=7200))
        return await ask(claim, INPUT)

    before = time.monotonic()
    assert result_of(in_loop(scenario)) == ("noted, found", False)
    ((checked_on, checked),) = fake.checks
    assert checked.intent_at == NOW - timedelta(seconds=7200)
    # The database's clock, read before the check, with the monotonic time at or before it.
    assert checked.db_clock is not None
    read_at, read_on = checked.db_clock
    assert before <= read_on <= checked_on
    assert NOW <= read_at <= clock.now()
    # Read before the database is asked: the database's time is then at most
    # read_at plus the monotonic time since.
    (asked_on,) = clock.reads
    assert read_on <= asked_on


def test_the_check_of_a_call_run_twice_gets_the_latest_intent_s_time(clock: Clock) -> None:
    """The first run ended in an error, the second was interrupted: the window is the second's."""
    fake = Fake(check_answer=ToolResult("noted, found"))
    first, second = NOW - timedelta(hours=2), NOW - timedelta(hours=1)
    kinds = [intent(), result("the tracker did not answer", is_error=True), intent()]
    steps = [
        Step(JOB, seq, kind, payload, 2, at)
        for seq, ((kind, payload), at) in enumerate(
            zip(kinds, [first, first, second], strict=True), 1
        )
    ]

    async def scenario() -> Answered:
        claim = a_claim(clock, fake.tool(), steps=steps)
        return await ask(claim, INPUT)

    assert result_of(in_loop(scenario)) == ("noted, found", False)
    ((_, checked),) = fake.checks
    assert checked.intent_at == second


def test_a_run_gets_the_time_of_the_intent_it_wrote(clock: Clock) -> None:
    """The run asks the tracker itself after an answer that does not say."""
    fake = Fake()

    async def scenario() -> Claim:
        claim = a_claim(clock, fake.tool())
        await ask(claim, INPUT)
        return claim

    claim = in_loop(scenario)
    (written, _) = claim.writer.steps
    assert written.kind is StepKind.TOOL_INTENT
    (run,) = fake.runs
    assert run.intent_at == written.created_at
    # The intent's time is a reading of the database clock, after `started`.
    assert run.started is not None
    assert run.db_clock == (written.created_at, run.started)


# A repeat of a call whose result was an error


def test_a_repeat_of_an_error_result_found_by_the_check_gets_the_checks_result(
    clock: Clock,
) -> None:
    fake = Fake(check_answer=ToolResult("noted, found"))

    async def scenario() -> tuple[Claim, Answered]:
        steps = earlier(intent(), result("the tracker did not answer", is_error=True))
        claim = a_claim(clock, fake.tool(), steps=steps)
        return claim, await ask(claim, INPUT)

    claim, answered = in_loop(scenario)
    assert result_of(answered) == ("noted, found", False)
    assert fake.runs == []
    assert len(fake.checks) == 1
    assert claim.writer.of(StepKind.TOOL_RESULT) == [
        {"operation_id": OPERATION, "content": "noted, found", "is_error": False, "recovered": True}
    ]


def test_a_repeat_of_an_error_result_not_found_writes_a_new_intent_and_runs(
    clock: Clock,
) -> None:
    fake = Fake(answers=[ToolResult("the tracker refused it", is_error=True), ToolResult("noted")])

    async def scenario() -> tuple[Claim, list[Answered]]:
        claim = a_claim(clock, fake.tool())
        return claim, [await ask(claim, INPUT), await ask(claim, INPUT), await ask(claim, INPUT)]

    claim, answered = in_loop(scenario)
    assert [result_of(each) for each in answered] == [
        ("the tracker refused it", True),
        ("noted", False),
        ("noted", False),
    ]
    assert len(fake.runs) == 2
    assert len(fake.checks) == 1
    assert [step.kind for step in claim.writer.steps] == [
        StepKind.TOOL_INTENT,
        StepKind.TOOL_RESULT,
        StepKind.TOOL_INTENT,
        StepKind.TOOL_RESULT,
    ]


def test_a_repeat_of_an_error_result_the_check_cannot_tell_gets_the_fixed_text(
    clock: Clock,
) -> None:
    fake = Fake(check_answer=CheckOutcome.UNKNOWN)

    async def scenario() -> tuple[Claim, Answered]:
        steps = earlier(intent(), result("the tracker did not answer", is_error=True))
        claim = a_claim(clock, fake.tool(), steps=steps)
        return claim, await ask(claim, INPUT)

    claim, answered = in_loop(scenario)
    assert result_of(answered) == (UNKNOWN_TEXT, True)
    assert (claim.writer.steps, fake.runs) == ([], [])


def test_a_tool_that_raises_gets_the_fixed_text_and_its_error_stays_in_the_log(
    clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    fake = Fake(answers=[RuntimeError(PRIVATE)])

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        return claim, await ask(claim, INPUT)

    claim, answered = in_loop(scenario)
    assert result_of(answered) == (FAILED_TEXT, True)
    assert PRIVATE.encode() not in answered.body
    (line,) = [r for r in caplog.records if r.getMessage() == "runtime tool raised"]
    assert PRIVATE in getattr(line, "error", "")
    assert claim.writer.of(StepKind.TOOL_RESULT)[0]["content"] == FAILED_TEXT


def test_a_stored_success_is_answered_without_the_check(
    clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    fake = Fake()
    caplog.set_level(logging.INFO, logger="runtime.worker")

    async def scenario() -> tuple[Claim, Answered]:
        steps = earlier(intent(), result("noted before", is_error=False))
        claim = a_claim(clock, fake.tool(), steps=steps)
        return claim, await ask(claim, INPUT)

    claim, answered = in_loop(scenario)
    assert result_of(answered) == ("noted before", False)
    assert (claim.writer.steps, fake.runs, fake.checks) == ([], [], [])
    assert not [r for r in caplog.records if r.getMessage() == CHECKED_LINE]


def test_a_claim_gets_the_replay_cap_of_stored_answers_and_the_next_is_refused_and_counted(
    clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    fake = Fake()
    caplog.set_level(logging.INFO, logger="runtime.worker")

    async def scenario() -> tuple[Claim, list[Answered], Answered, Answered]:
        steps = earlier(intent(), result("noted before", is_error=False))
        claim = a_claim(clock, fake.tool(), steps=steps)
        replays = [await ask(claim, INPUT) for _ in range(REPLAY_CAP + 1)]
        # Only answers from a stored result are capped: a new call still runs.
        other = await ask(claim, {"other": 1})
        # The cap is the claim's, not the key's: the new call's first repeat is past it.
        return claim, replays, other, await ask(claim, {"other": 1})

    claim, replays, other, repeated = in_loop(scenario)
    assert [result_of(each) for each in replays] == [("noted before", False)] * REPLAY_CAP + [
        (REPLAY_TEXT, True)
    ]
    assert claim.state.refusals == 2
    refused = [r for r in caplog.records if r.getMessage() == REFUSED_LINE]
    logged = [(getattr(r, "status", None), getattr(r, "error_type", None)) for r in refused]
    assert logged == [(200, "replay_cap")] * 2
    # A cap's fixed error logs the refusal line only.
    answered = [r for r in caplog.records if r.getMessage() == ANSWERED_LINE]
    assert [getattr(r, "source", None) for r in answered] == ["log"] * REPLAY_CAP + ["run"]
    assert result_of(other) == ("noted", False)
    assert result_of(repeated) == (REPLAY_TEXT, True)
    assert len(fake.runs) == 1
    assert len(claim.writer.of(StepKind.TOOL_INTENT)) == 1


def test_replays_past_the_cap_end_the_claim_at_the_refusal_cap(clock: Clock) -> None:
    fake = Fake()

    async def scenario() -> Claim:
        steps = earlier(intent(), result("noted before", is_error=False))
        claim = a_claim(clock, fake.tool(), steps=steps)
        for _ in range(REPLAY_CAP + REFUSAL_CAP - 1):
            await ask(claim, INPUT)
        assert claim.state.failure() is None
        await ask(claim, INPUT)
        return claim

    claim = in_loop(scenario)
    failure = claim.state.failure()
    assert isinstance(failure, JobFailed)
    assert str(failure) == REFUSAL_CAP_TEXT
    assert (claim.writer.steps, fake.runs) == ([], [])


# What ends the claim from a call's task


@pytest.mark.parametrize(
    ("kind", "error", "status"),
    [
        (StepKind.TOOL_INTENT, StoreUnreachable("down"), 503),
        (StepKind.TOOL_RESULT, LeaseLost(JOB, 3), 401),
    ],
)
def test_a_lost_store_or_lease_in_a_calls_task_ends_the_claim(
    clock: Clock, kind: StepKind, error: Exception, status: int
) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        claim.writer.fail[kind] = error
        answered = await ask(claim, INPUT)
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert answered.status == status
    assert claim.state.failure() is error


def test_a_halt_while_the_tool_runs_ends_the_claim_and_drops_the_result(clock: Clock) -> None:
    fake = Fake(gate=threading.Event())

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        asking = asyncio.ensure_future(ask(claim, INPUT))
        await until(lambda: len(fake.runs) == 1)
        claim.running.halt.set(HaltReason.CANCELLED)
        answered = await asking
        await settle(claim)
        assert fake.gate is not None
        fake.gate.set()
        return claim, answered

    claim, answered = in_loop(scenario)
    assert answered.status == 503
    assert isinstance(claim.state.failure(), Halted)
    assert claim.writer.of(StepKind.TOOL_RESULT) == []


def test_a_watch_that_fails_while_the_tool_runs_gives_it_up_and_ends_the_claim(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At once, without the time that a tool has after another failure: the watch would
    not end it any more. Another call that is ready then is not admitted."""
    fake = Fake(gate=threading.Event())
    next_turn: list[Refused | None] = []

    async def scenario() -> tuple[Claim, Answered]:
        fails = asyncio.Event()

        async def wait_lost(self: Lease) -> None:
            await fails.wait()
            asyncio.get_running_loop().call_soon(lambda: next_turn.append(claim.state.ended()))
            raise RuntimeError("no timer")

        monkeypatch.setattr(Lease, "wait_lost", wait_lost)
        claim = a_claim(clock, fake.tool())
        asking = asyncio.ensure_future(ask(claim, INPUT))
        await until(lambda: len(fake.runs) == 1)
        fails.set()
        async with asyncio.timeout(model_proxy.END_WAIT_SECONDS / 2):
            answered = await asking
        await settle(claim)
        assert fake.gate is not None
        fake.gate.set()
        return claim, answered

    claim, answered = in_loop(scenario)
    assert answered.status == 503
    assert str(claim.state.failure()) == "no timer"
    assert claim.writer.of(StepKind.TOOL_RESULT) == []
    (ended,) = next_turn
    assert ended is not None
    assert ended.status == 503


def test_a_claim_that_ends_while_the_tool_runs_drops_its_result_and_the_next_claim_checks(
    clock: Clock,
) -> None:
    fake = Fake(gate=threading.Event(), check_answer=ToolResult("noted, found"))

    async def scenario() -> tuple[Claim, Claim, Answered, Answered]:
        first = a_claim(clock, fake.tool())
        asking = asyncio.ensure_future(ask(first, INPUT))
        await until(lambda: len(fake.runs) == 1)
        # The claim's end: its calls get a short wait, then a cancel.
        await first.state.close(within=0.05)
        cut = await asking
        assert fake.gate is not None
        fake.gate.set()
        # The next claim reads the log the first one left.
        second = a_claim(clock, fake.tool(), steps=first.writer.steps)
        return first, second, cut, await ask(second, INPUT)

    first, second, cut, answered = in_loop(scenario)
    assert cut.status == 503
    assert first.writer.of(StepKind.TOOL_RESULT) == []
    assert result_of(answered) == ("noted, found", False)
    assert len(fake.runs) == 1
    assert len(fake.checks) == 1
    assert second.writer.of(StepKind.TOOL_RESULT)[0]["recovered"] is True


# The failpoints


@pytest.mark.parametrize("point", ["after_tool_intent", "after_tool_ran", "after_tool_result"])
def test_each_tool_failpoint_is_reached_with_the_tools_name(clock: Clock, point: str) -> None:
    fake = Fake()
    claims: list[Claim] = []
    # At each firing: the runs so far, and the steps of the claim that fired.
    fired: list[tuple[int, int]] = []
    failpoints = Failpoints(
        point,
        tool="note",
        crash=lambda: fired.append((len(fake.runs), len(claims[-1].writer.steps))),
    )

    async def scenario() -> None:
        claims.append(a_claim(clock, fake.tool(), failpoints=failpoints))
        await ask(claims[-1], INPUT)
        # A job that was taken over passes it.
        claims.append(a_claim(clock, fake.tool(), failpoints=failpoints, takeovers=1))
        await ask(claims[-1], {"other": 1})

    in_loop(scenario)
    expected = {
        "after_tool_intent": (0, 1),
        "after_tool_ran": (1, 1),
        "after_tool_result": (1, 2),
    }
    assert fired == [expected[point]]


def test_a_failpoint_for_another_tool_is_passed(clock: Clock) -> None:
    fired: list[str] = []
    failpoints = Failpoints("after_tool_intent", tool="other", crash=lambda: fired.append("x"))

    async def scenario() -> None:
        claim = a_claim(clock, Fake().tool(), failpoints=failpoints)
        await ask(claim, INPUT)

    in_loop(scenario)
    assert fired == []


def test_no_proxy_without_tools_serves_the_route(clock: Clock) -> None:
    async def scenario() -> Answered:
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(upstream))
        proxy = ModelProxy(PROVIDER, client=client, checks=ThreadPoolExecutor(1))
        claim = a_claim(clock, proxy=proxy)
        return await ask(claim, INPUT)

    answered = in_loop(scenario)
    assert answered.status == 404


# A loop of checks that cannot tell


def test_checks_that_cannot_tell_count_as_refusals_and_end_the_claim_at_the_cap(
    clock: Clock,
) -> None:
    fake = Fake(check_answer=CheckOutcome.UNKNOWN)

    async def scenario() -> tuple[Claim, list[Answered]]:
        claim = a_claim(clock, fake.tool(), steps=earlier(intent()))
        answered = []
        for _ in range(REFUSAL_CAP):
            # Not failed before the last one.
            assert claim.state.failure() is None
            answered.append(await ask(claim, INPUT))
        return claim, answered

    claim, answered = in_loop(scenario)
    assert [result_of(each) for each in answered] == [(UNKNOWN_TEXT, True)] * REFUSAL_CAP
    # The claim's run sees the failure and ends the claim, its container with it.
    failure = claim.state.failure()
    assert isinstance(failure, JobFailed)
    assert str(failure) == REFUSAL_CAP_TEXT
    assert claim.writer.steps == []


# The guards before a tool runs


def test_a_claim_that_begins_to_end_during_the_check_writes_no_intent(clock: Clock) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool(), steps=earlier(intent()))
        loop = asyncio.get_running_loop()

        # The check says not done; the worker is told to stop before the run.
        def stop_now() -> None:
            loop.call_soon_threadsafe(claim.running.stop.set)

        fake.on_check = stop_now
        return claim, await ask(claim, INPUT)

    claim, answered = in_loop(scenario)
    assert answered.status == 503
    assert answered.json["error"]["message"] == "the worker is ending the claim"
    assert len(fake.checks) == 1
    assert (claim.writer.steps, fake.runs) == ([], [])


def test_a_lease_that_runs_out_during_the_intent_write_runs_no_tool(clock: Clock) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        lease = claim.running.lease

        def run_out() -> None:
            lease.clock = lambda: 10.0**9

        claim.writer.after[StepKind.TOOL_INTENT] = run_out
        answered = await ask(claim, INPUT)
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert answered.status == 401
    assert isinstance(claim.state.failure(), LeaseLost)
    assert fake.runs == []
    assert [step.kind for step in claim.writer.steps] == [StepKind.TOOL_INTENT]


def test_two_calls_at_once_with_one_write_left_run_once(clock: Clock) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, list[Answered]]:
        claim = a_claim(clock, fake.tool(), steps=intents(WRITE_CAP - 1))
        held = claim.writer.hold[StepKind.TOOL_INTENT] = asyncio.Event()
        first = asyncio.ensure_future(ask(claim, {"first": 1}))
        # The first call's intent write waits: the second comes meanwhile.
        await until(lambda: claim.state.tools is not None and claim.state.tools.in_flight == 1)
        await asyncio.sleep(0.05)
        second = await asyncio.wait_for(ask(claim, {"second": 2}), 5)
        held.set()
        return claim, [await first, second]

    _, answered = in_loop(scenario)
    assert [result_of(each) for each in answered] == [("noted", False), (CAP_TEXT, True)]
    assert len(fake.runs) == 1


def test_one_claim_makes_the_caps_calls_and_the_next_gets_the_cap(clock: Clock) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, list[Answered]]:
        claim = a_claim(clock, fake.tool())
        return claim, [await ask(claim, {"n": n}) for n in range(WRITE_CAP + 1)]

    claim, answered = in_loop(scenario)
    assert [result_of(each) for each in answered] == [("noted", False)] * WRITE_CAP + [
        (CAP_TEXT, True)
    ]
    assert len(fake.runs) == WRITE_CAP
    assert len(claim.writer.of(StepKind.TOOL_INTENT)) == WRITE_CAP


def test_a_result_from_the_check_counts_toward_the_cap(clock: Clock) -> None:
    # The check finds the call done, with an error result: each repeat asks again.
    fake = Fake(check_answer=ToolResult("found, with an error", is_error=True))

    async def scenario() -> tuple[Claim, list[Answered], Answered]:
        steps = earlier(
            *(intent({"n": n}) for n in range(WRITE_CAP - 2)),
            intent(),
            result("the tracker did not answer", is_error=True),
        )
        claim = a_claim(clock, fake.tool(), steps=steps)
        return claim, [await ask(claim, INPUT) for _ in range(2)], await ask(claim, {"other": 1})

    claim, answered, other = in_loop(scenario)
    # The second is found at the cap: answered, with no step.
    assert [result_of(each) for each in answered] == [("found, with an error", True)] * 2
    assert claim.writer.of(StepKind.TOOL_RESULT) == [
        {
            "operation_id": OPERATION,
            "content": "found, with an error",
            "is_error": True,
            "recovered": True,
        }
    ]
    # The write took the last of the cap: a new call gets the cap.
    assert result_of(other) == (CAP_TEXT, True)
    assert fake.runs == []


def test_a_result_the_check_finds_at_the_cap_is_answered_and_the_tool_does_not_run(
    clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """The call happened. Told it failed, the model may make it again under other input."""
    fake = Fake(check_answer=ToolResult("noted, found"))
    caplog.set_level(logging.INFO, logger="runtime.worker")

    async def scenario() -> tuple[Claim, Answered]:
        steps = earlier(
            *(intent({"n": n}) for n in range(WRITE_CAP - 1)),
            intent(),
            result("the tracker did not answer", is_error=True),
        )
        claim = a_claim(clock, fake.tool(), steps=steps)
        return claim, await ask(claim, INPUT)

    claim, answered = in_loop(scenario)
    assert result_of(answered) == ("noted, found", False)
    assert (fake.runs, len(fake.checks)) == ([], 1)
    # No step past the cap, and counted as a refusal: a loop of checks ends the claim.
    assert (claim.writer.steps, claim.state.refusals) == ([], 1)
    (line,) = [r for r in caplog.records if r.getMessage() == ANSWERED_LINE]
    assert getattr(line, "source", None) == "check_at_cap"
    # Each counted refusal logs one line, this one too.
    refused = [r for r in caplog.records if r.getMessage() == REFUSED_LINE]
    logged = [(getattr(r, "status", None), getattr(r, "error_type", None)) for r in refused]
    assert logged == [(200, "check_at_cap")]


# Other guards of the route


def test_a_header_outside_printable_ascii_gets_400_counted_and_nothing_is_read(
    clock: Clock,
) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        return claim, await ask(claim, INPUT, headers=((b"x-note", b"caf\xe9"),))

    claim, answered = in_loop(scenario)
    assert answered.status == 400
    assert answered.read is False
    assert (claim.writer.steps, fake.runs, claim.state.refusals) == ([], [], 1)


def test_a_call_cut_during_its_intent_write_still_writes_the_step(clock: Clock) -> None:
    """Its time at the claim's end is over: no tool follows, and the next claim asks the check."""
    fake = Fake(check_answer=ToolResult("noted, found"))

    async def scenario() -> tuple[Claim, Answered, Answered]:
        claim = a_claim(clock, fake.tool())
        held = claim.writer.hold[StepKind.TOOL_INTENT] = asyncio.Event()
        asking = asyncio.ensure_future(ask(claim, INPUT))
        await until(lambda: bool(claim.state.tasks))
        await asyncio.sleep(0.02)
        # The claim's end cancels the call while the write waits.
        closing = asyncio.ensure_future(claim.state.close(within=0))
        await asyncio.sleep(0.02)
        held.set()
        await closing
        answered = await asking
        for _ in range(10):
            await asyncio.sleep(0)
        after = a_claim(clock, fake.tool(), steps=claim.writer.steps)
        return claim, answered, await ask(after, INPUT)

    claim, answered, repeated = in_loop(scenario)
    assert answered.status == 503
    assert [(step.kind, step.payload) for step in claim.writer.steps] == [intent()]
    assert result_of(repeated) == ("noted, found", False)
    assert (len(fake.checks), fake.runs) == (1, [])


def test_a_tool_that_returns_no_result_gets_an_error_result(clock: Clock) -> None:
    fake = Fake(answers=["noted"])  # type: ignore[list-item]

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        return claim, await ask(claim, INPUT)

    claim, answered = in_loop(scenario)
    assert result_of(answered) == ("the tool returned no text result", True)
    assert claim.writer.of(StepKind.TOOL_RESULT)[0]["is_error"] is True


def test_a_tool_that_calls_exit_gets_the_fixed_text_and_the_worker_goes_on(clock: Clock) -> None:
    fake = Fake(answers=[SystemExit(3), ToolResult("noted")])

    async def scenario() -> tuple[Claim, list[Answered]]:
        claim = a_claim(clock, fake.tool())
        return claim, [await ask(claim, INPUT), await ask(claim, {"other": 1})]

    _, answered = in_loop(scenario)
    assert [result_of(each) for each in answered] == [(FAILED_TEXT, True), ("noted", False)]


def test_a_claim_that_ends_while_the_body_is_read_starts_no_call(clock: Clock) -> None:
    # A repeat of an error result: it would ask the check, which a first run does not.
    fake = Fake(check_answer=ToolResult("noted, found"))

    async def scenario() -> tuple[Claim, Answered, int]:
        steps = earlier(intent(), result("the tracker did not answer", is_error=True))
        claim = a_claim(clock, fake.tool(), steps=steps)
        held = asyncio.Event()
        asking = asyncio.ensure_future(ask(claim, INPUT, held=held))
        await until(lambda: claim.state.tools is not None and claim.state.tools.in_flight == 1)
        await claim.state.close(within=0.05)
        held.set()
        answered = await asking
        await asyncio.sleep(0.1)
        return claim, answered, len(claim.state.tasks)

    claim, answered, tasks = in_loop(scenario)
    assert answered.status == 503
    assert (fake.checks, claim.writer.steps, tasks) == ([], [], 0)


def end(claim: Claim, how: str) -> None:
    """End the claim in one of the six ways a claim ends."""
    if how == "lost":
        claim.running.lease.mark_lost()
    elif how == "stop":
        claim.running.stop.set()
    elif how == "failed":
        claim.state.fail(StoreUnreachable("the store did not answer"))
    elif how == "budget":
        claim.state.out_of_budget("no tokens left")
    elif how == "closed":
        # As the run does once the container is gone. The client's connection stays.
        claim.closing = asyncio.ensure_future(claim.state.close())
    else:
        claim.running.halt.set(HaltReason(how))


CUTS = [("lost", 401), ("deadline", 400), ("stop", 503), ("failed", 503), ("closed", 503)]
# The ends that show in the step that brings them: `end` starts a task for "closed".
AT_ONCE = [("lost", 401), ("deadline", 400), ("stop", 503), ("failed", 503), ("budget", 503)]


@pytest.mark.parametrize(("how", "status"), CUTS)
def test_a_claim_that_ends_cuts_the_wait_for_a_body(how: str, status: int, clock: Clock) -> None:
    """Refused at the claim's end, not at READ_SECONDS, with the slot free."""
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        # The body never arrives.
        asking = asyncio.ensure_future(ask(claim, INPUT, held=asyncio.Event()))
        await until(lambda: claim.state.tools is not None and claim.state.tools.in_flight == 1)
        end(claim, how)
        return claim, await asyncio.wait_for(asking, model_proxy.READ_SECONDS / 3)

    claim, answered = in_loop(scenario)
    assert claim.state.tools is not None
    assert (answered.status, claim.state.tools.in_flight) == (status, 0)
    assert (fake.runs, claim.writer.steps) == ([], [])


@pytest.mark.parametrize(("how", "status"), CUTS)
def test_a_claim_that_ends_cuts_the_wait_for_the_inputs_check(
    how: str, status: int, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    running = threading.Event()

    def slow(raw: bytes) -> tuple[str, Any]:
        running.set()
        release.wait(30)
        return "ok", INPUT

    monkeypatch.setattr(runtime_tools, "checked_input", slow)
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        asking = asyncio.ensure_future(ask(claim, INPUT))
        await until(running.is_set)
        end(claim, how)
        try:
            return claim, await asyncio.wait_for(asking, 5)
        finally:
            release.set()

    claim, answered = in_loop(scenario)
    assert claim.state.tools is not None
    assert (answered.status, claim.state.tools.in_flight) == (status, 0)
    assert (fake.runs, claim.writer.steps) == ([], [])


@pytest.mark.parametrize("then", ["closed", "stop"])
@pytest.mark.parametrize("wait", ["its body", "the first run's end"])
def test_a_call_that_waits_on_a_claim_refused_for_its_budget_gets_503_at_the_next_end(
    wait: str, then: str, clock: Clock
) -> None:
    """503 and not counted, as for a call that comes then. The model call's own refusal is
    a counted 400."""
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        ran = [] if wait == "its body" else earlier(intent(bound=3600), age=0)
        claim = a_claim(clock, fake.tool(), steps=ran)
        body = asyncio.Event() if wait == "its body" else None
        asking = asyncio.ensure_future(ask(claim, INPUT, held=body))
        await until(lambda: claim.state.tools is not None and claim.state.tools.in_flight == 1)
        if ran:
            await until(lambda: len(clock.asked) == 1)
        end(claim, "budget")
        await asyncio.sleep(0.02)
        assert not asking.done()
        end(claim, then)
        answered = await asyncio.wait_for(asking, 5)
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert (answered.status, claim.state.refusals) == (503, 0)
    assert (fake.checks, fake.runs, claim.writer.steps) == ([], [], [])


def test_an_input_that_arrives_as_the_claim_ends_is_not_checked(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, checked = model_proxy._read_body, threading.Event()
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())

        async def read(*args: Any) -> bytes:
            body = await real(*args)
            claim.running.halt.set(HaltReason.DEADLINE)
            return body

        monkeypatch.setattr(runtime_tools, "_read_body", read)
        monkeypatch.setattr(runtime_tools, "checked_input", lambda _: checked.set())
        return claim, await ask(claim, INPUT)

    claim, answered = in_loop(scenario)
    assert claim.state.tools is not None
    assert (answered.status, checked.is_set(), claim.state.tools.in_flight) == (400, False, 0)
    assert (fake.runs, claim.writer.steps) == ([], [])


@pytest.mark.parametrize(("how", "status"), CUTS)
def test_a_claim_that_ends_cuts_a_repeats_wait_for_the_end_of_the_first_call(
    how: str, status: int, clock: Clock
) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        # Recorded with a bound of an hour: only the claim's end can end the wait.
        claim = a_claim(clock, fake.tool(), steps=earlier(intent(bound=3600), age=0))
        asking = asyncio.ensure_future(ask(claim, INPUT))
        await until(lambda: len(clock.asked) == 1)
        end(claim, how)
        answered = await asyncio.wait_for(asking, 5)
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert claim.state.tools is not None
    assert (answered.status, claim.state.tools.in_flight) == (status, 0)
    assert (fake.checks, fake.runs, claim.writer.steps) == ([], [], [])
    # Counted as every 400 is. It is the call's answer, and no error of the claim.
    assert claim.state.refusals == (status == 400)
    assert (claim.state.failure() is None) == (how != "failed")


def test_a_watch_of_a_repeats_wait_that_fails_ends_the_claim_in_that_step(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait's own watch of the lease alone. The claim's other one goes on."""
    fake = Fake()
    next_turn: list[Refused | None] = []

    async def scenario() -> tuple[Claim, Answered]:
        fails = asyncio.Event()

        async def wait_lost() -> None:
            await fails.wait()
            asyncio.get_running_loop().call_soon(lambda: next_turn.append(claim.state.ended()))
            raise RuntimeError("no timer")

        async def raced(work: Awaitable[Any], *, lease: Lease, **others: Any) -> Any:
            watched = copy.copy(lease)
            watched.wait_lost = wait_lost  # type: ignore[method-assign]
            return await race(work, lease=watched, **others)

        monkeypatch.setattr(tool_calls, "race", raced)
        claim = a_claim(clock, fake.tool(), steps=earlier(intent(bound=3600), age=0))
        asking = asyncio.ensure_future(ask(claim, INPUT))
        await until(lambda: len(clock.asked) == 1)
        # Past the ask for the time left: the wait itself.
        await asyncio.sleep(0.02)
        fails.set()
        answered = await asyncio.wait_for(asking, 5)
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert answered.status == 503
    assert str(claim.state.failure()) == "no timer"
    assert (fake.checks, fake.runs, claim.writer.steps) == ([], [], [])
    assert [ended and ended.status for ended in next_turn] == [503]


def test_a_claim_that_ends_cuts_the_wait_for_the_databases_clock(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A repeat of an interrupted call: its check compares the clocks.
    fake = Fake(check_answer=ToolResult("noted, found"))

    async def scenario() -> tuple[Claim, Answered]:
        asked = asyncio.Event()

        async def silent(engine: object) -> datetime:
            asked.set()
            await asyncio.Event().wait()
            raise AssertionError

        monkeypatch.setattr(runtime_tools, "database_now", silent)
        claim = a_claim(clock, fake.tool(), steps=earlier(intent()))
        asking = asyncio.ensure_future(ask(claim, INPUT))
        await asyncio.wait_for(asked.wait(), 10)
        claim.running.halt.set(HaltReason.DEADLINE)
        answered = await asyncio.wait_for(asking, 5)
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert claim.state.tools is not None
    assert (answered.status, claim.state.tools.in_flight) == (400, 0)
    assert (fake.checks, fake.runs, claim.writer.steps) == ([], [], [])


@pytest.mark.parametrize(("how", "status"), AT_ONCE)
def test_a_clock_answer_that_comes_as_the_claim_ends_starts_no_check(
    how: str, status: int, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = Fake(check_answer=ToolResult("noted, found"))

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool(), steps=earlier(intent()))

        async def last(engine: object) -> datetime:
            end(claim, how)
            return clock.now()

        monkeypatch.setattr(runtime_tools, "database_now", last)
        answered = await ask(claim, INPUT)
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert claim.state.tools is not None
    assert (answered.status, claim.state.tools.in_flight) == (status, 0)
    assert (fake.checks, fake.runs, claim.writer.steps) == ([], [], [])
    # The refusal is the call's answer, and no error of the claim.
    assert (claim.state.failure() is None) == (how != "failed")


@pytest.mark.parametrize(("how", "status"), AT_ONCE)
def test_a_claim_that_ends_as_the_check_is_handed_to_its_thread_asks_no_check(
    how: str, status: int, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The end comes after the clock's answer and before the step that starts the thread."""
    fake = Fake(check_answer=ToolResult("noted, found"))

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool(), steps=earlier(intent()))

        async def handed(state: Any, work: Coroutine[Any, Any, Any]) -> Any:
            if getattr(work, "__name__", "") == "to_thread":
                # Before the first step of any task made after this.
                asyncio.get_running_loop().call_soon(end, claim, how)
            return await model_proxy._while_held(state, work)

        monkeypatch.setattr(runtime_tools, "_while_held", handed)
        answered = await ask(claim, INPUT)
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert (answered.status, fake.checks) == (status, [])
    assert (fake.runs, claim.writer.steps) == ([], [])


class Busy(ThreadPoolExecutor):
    """All its threads are taken until `free`: then one takes the first work that waits."""

    def __init__(self) -> None:
        super().__init__(1)
        self.waiting: list[tuple[Future[Any], Callable[[], Any]]] = []

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        future: Future[Any] = Future()
        self.waiting.append((future, partial(fn, *args, **kwargs)))
        return future

    def free(self) -> None:
        future, work = self.waiting.pop(0)
        if future.set_running_or_notify_cancel():
            try:
                future.set_result(work())
            except Exception as error:
                future.set_exception(error)


async def asked_as_its_thread_starts(claim: Claim, how: str) -> Answered:
    """One call whose thread starts just after the claim's end, before the loop's next turn."""
    threads = Busy()
    asyncio.get_running_loop().set_default_executor(threads)
    asking = asyncio.ensure_future(ask(claim, INPUT))
    await until(lambda: bool(threads.waiting))
    end(claim, how)
    if how == "closed":
        # Its first step marks the claim as over.
        await asyncio.sleep(0)
    threads.free()
    answered = await asking
    await settle(claim)
    return answered


@pytest.mark.parametrize(("how", "status"), [*AT_ONCE, ("closed", 503)])
def test_a_check_whose_thread_starts_after_the_claims_end_is_not_asked(
    how: str, status: int, clock: Clock
) -> None:
    """It waited for a free thread."""
    fake = Fake(check_answer=ToolResult("noted, found"))

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool(), steps=earlier(intent()))
        return claim, await asked_as_its_thread_starts(claim, how)

    claim, answered = in_loop(scenario)
    assert (answered.status, fake.checks) == (status, [])
    assert (fake.runs, claim.writer.steps) == ([], [])


@pytest.mark.parametrize("runs", [False, True], ids=["waits", "runs"])
@pytest.mark.parametrize(("how", "status"), CUTS)
def test_a_claim_that_ends_gives_up_a_check(
    how: str, status: int, runs: bool, clock: Clock
) -> None:
    """Refused at the claim's end, while the check waits for a thread or runs in one."""
    fake, asked = Fake(check_answer=ToolResult("noted, found")), threading.Event()

    def hold() -> None:
        asked.wait(10)

    async def scenario() -> tuple[Claim, Answered]:
        claim, threads = a_claim(clock, fake.tool(), steps=earlier(intent())), Busy()
        if runs:
            fake.on_check = hold
        else:
            asyncio.get_running_loop().set_default_executor(threads)
        asking = asyncio.ensure_future(ask(claim, INPUT))
        await until(lambda: bool(fake.checks or threads.waiting))
        end(claim, how)
        try:
            answered = await asyncio.wait_for(asking, 3)
            assert claim.state.tools is not None
            assert claim.state.tools.in_flight == 0
        finally:
            asked.set()
            if not runs:
                threads.free()
            await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert (answered.status, len(fake.checks)) == (status, runs)
    assert (fake.runs, claim.writer.steps) == ([], [])


@pytest.mark.parametrize(
    ("how", "status", "runs"),
    [
        ("lost", 401, 0),
        ("deadline", 503, 0),
        ("stop", 200, 1),
        ("failed", 200, 1),
        ("budget", 200, 1),
        ("closed", 200, 1),
    ],
)
def test_a_tool_whose_thread_starts_after_a_lost_lease_or_a_halt_does_not_run(
    how: str, status: int, runs: int, clock: Clock
) -> None:
    """At the other ends it does: its intent is written, and the next claim finds a result."""
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        return claim, await asked_as_its_thread_starts(claim, how)

    claim, answered = in_loop(scenario)
    assert (answered.status, len(fake.runs)) == (status, runs)
    kinds = [StepKind.TOOL_INTENT] + [StepKind.TOOL_RESULT] * runs
    assert [step.kind for step in claim.writer.steps] == kinds


def test_a_tool_that_waits_for_its_thread_does_not_run_once_a_write_was_refused(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another call's write, under the same lease: no heartbeat has asked for it since."""
    fake = Fake()

    async def append_step(engine: Any, **step: Any) -> Step:
        if step["kind"] is StepKind.MODEL_RESPONSE:
            raise LeaseLost(JOB, 3)
        return Step(JOB, step["seq"], step["kind"], step["payload"], 3, clock.now())

    async def scenario() -> Answered:
        monkeypatch.setattr(held, "append_step", append_step)
        claim, threads = a_claim(clock, fake.tool()), Busy()
        writer = StepWriter(None, claim.running.lease, last_seq=0)  # type: ignore[arg-type]
        claim.state.running = dataclasses.replace(claim.running, writer=writer)
        asyncio.get_running_loop().set_default_executor(threads)
        asking = asyncio.ensure_future(ask(claim, INPUT))
        await until(lambda: bool(threads.waiting))
        with pytest.raises(LeaseLost):
            await claim.state.append(StepKind.MODEL_RESPONSE, {})
        threads.free()
        answered = await asking
        await settle(claim)
        return answered

    answered = in_loop(scenario)
    assert (answered.status, fake.runs) == (401, [])


@pytest.mark.parametrize(
    ("how", "status"),
    [("lost", 401), ("deadline", 400), ("stop", 503), ("failed", 503), ("budget", 503)],
)
def test_an_intent_whose_turn_comes_after_the_claims_end_is_not_written(
    how: str, status: int, clock: Clock
) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        turn = claim.writer.turn[StepKind.TOOL_INTENT] = asyncio.Event()
        asking = asyncio.ensure_future(ask(claim, INPUT))
        await until(lambda: bool(claim.state.tasks))
        await asyncio.sleep(0.02)
        end(claim, how)
        turn.set()
        answered = await asking
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert claim.state.tools is not None
    assert (answered.status, claim.state.tools.in_flight) == (status, 0)
    assert (fake.runs, claim.writer.steps, claim.state.tools.index) == ([], [], {})


@pytest.mark.parametrize("error", [CheckViolationError("refused"), OSError("no route")])
def test_an_intent_behind_the_write_that_fails_the_claim_runs_no_tool(
    error: Exception, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store's writer: the next step has its turn as soon as the failed one gives it up."""
    fake = Fake()
    begun: list[StepKind] = []

    async def scenario() -> tuple[Claim, list[Answered]]:
        answers = asyncio.Event()

        async def append_step(engine: Any, **step: Any) -> Step:
            begun.append(step["kind"])
            if step["kind"] is StepKind.TOOL_RESULT and begun.count(StepKind.TOOL_RESULT) == 1:
                await answers.wait()
                raise error
            return Step(JOB, step["seq"], step["kind"], step["payload"], 3, clock.now())

        monkeypatch.setattr(held, "append_step", append_step)
        claim = a_claim(clock, fake.tool())
        writer: Any = StepWriter(None, claim.running.lease, last_seq=0)  # type: ignore[arg-type]
        claim.state.running = dataclasses.replace(claim.running, writer=writer)
        first = asyncio.ensure_future(ask(claim, INPUT))
        await until(lambda: StepKind.TOOL_RESULT in begun)
        second = asyncio.ensure_future(ask(claim, {"line": "another call"}))
        await until(lambda: bool(writer._lock._waiters))
        answers.set()
        answered = [await first, await second]
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert begun == [StepKind.TOOL_INTENT, StepKind.TOOL_RESULT]
    assert ([each.status for each in answered], len(fake.runs)) == ([503, 503], 1)
    assert isinstance(claim.state.failure(), JobFailed | StoreUnreachable)


@pytest.mark.parametrize(
    ("how", "status", "runs"),
    [
        ("stop", 200, 1),
        ("budget", 200, 1),
        ("failed", 200, 1),
        ("lost", 401, 0),
        ("deadline", 503, 0),
    ],
)
def test_an_intent_on_its_way_at_the_claims_end_is_followed_by_its_tool(
    how: str, status: int, runs: int, clock: Clock
) -> None:
    """So the next claim finds a result. Not for a halted job or a lost lease."""
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        commit = claim.writer.hold[StepKind.TOOL_INTENT] = asyncio.Event()
        asking = asyncio.ensure_future(ask(claim, INPUT))
        await until(lambda: bool(claim.state.tasks))
        await asyncio.sleep(0.02)
        end(claim, how)
        commit.set()
        answered = await asking
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert (answered.status, len(fake.runs)) == (status, runs)
    kinds = [StepKind.TOOL_INTENT] + [StepKind.TOOL_RESULT] * runs
    assert [step.kind for step in claim.writer.steps] == kinds


def test_the_error_of_an_input_check_the_claims_end_gave_up_is_read(clock: Clock) -> None:
    """Its process dies after the call is answered: asyncio has no unread error to report."""

    class DiesLater(ThreadPoolExecutor):
        work: Future[Any] | None = None

        def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
            self.work = Future()
            self.work.set_running_or_notify_cancel()
            return self.work

    unread: list[str] = []

    async def scenario() -> None:
        asyncio.get_running_loop().set_exception_handler(
            lambda _, context: unread.append(context["message"])
        )
        claim = a_claim(clock, Fake().tool())
        pool = claim.proxy.checks = DiesLater(1)
        asking = asyncio.ensure_future(ask(claim, INPUT))
        await until(lambda: pool.work is not None)
        end(claim, "stop")
        assert (await asking).status == 503
        assert pool.work is not None
        pool.work.set_exception(BrokenProcessPool("a process died"))
        pool.work = None
        await asyncio.sleep(0.02)
        gc.collect()

    in_loop(scenario)
    assert unread == []


class Input(dict[str, Any]):
    """An input that a weak reference can follow."""


@pytest.mark.parametrize("fails", [False, True], ids=["refused", "fails"])
def test_the_input_of_an_intent_that_is_not_written_is_freed_without_the_cyclic_collector(
    fails: bool, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write's task keeps its refusal, and the claim its error: neither holds the input."""
    made = runtime_tools._Call
    calls: list[weakref.ref[Any]] = []
    inputs: list[weakref.ref[Any]] = []

    def call_made(name: str, value: dict[str, Any], operation: str) -> Any:
        call = made(name, Input(value), operation)
        calls.append(weakref.ref(call))
        inputs.append(weakref.ref(call.input))
        return call

    monkeypatch.setattr(runtime_tools, "_Call", call_made)

    async def scenario() -> tuple[int, Any]:
        claim = a_claim(clock, Fake().tool())
        turn = claim.writer.turn[StepKind.TOOL_INTENT] = asyncio.Event()
        asking = asyncio.ensure_future(ask(claim, INPUT))
        await until(lambda: bool(calls))
        await asyncio.sleep(0.02)
        if fails:
            claim.writer.fail[StepKind.TOOL_INTENT] = StoreUnreachable("no answer")
        else:
            end(claim, "stop")
        turn.set()
        status = (await asking).status
        del asking
        await settle(claim)
        await asyncio.sleep(0)
        # The stand-in for the store's writer keeps the error it was given.
        assert isinstance(claim.state.failure(), StoreUnreachable) == fails
        (kept,), (value,) = calls, inputs
        return status, kept() or value()

    gc.disable()
    try:
        assert in_loop(scenario) == (503, None)
    finally:
        gc.enable()


@pytest.mark.parametrize(("how", "status"), [("lost", 401), ("deadline", 503)])
def test_a_claim_that_ends_as_the_tool_is_handed_to_its_thread_runs_no_tool(
    how: str, status: int, clock: Clock
) -> None:
    """The end comes after the call's task went on and before the step that starts the thread."""
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        loop = asyncio.get_running_loop()

        def crash() -> None:
            # Before the first step of any task made after this.
            loop.call_soon(end, claim, how)

        claim = a_claim(clock, fake.tool(), failpoints=Failpoints("after_tool_intent", crash=crash))
        answered = await ask(claim, INPUT)
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert (answered.status, fake.runs) == (status, [])
    assert [step.kind for step in claim.writer.steps] == [StepKind.TOOL_INTENT]


def test_a_claim_that_ends_with_the_wait_for_an_interrupted_call_asks_nothing(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = Fake(check_answer=ToolResult("noted, found"))

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool(), steps=earlier(intent()))

        async def none_left(engine: object, when: datetime) -> float:
            claim.running.halt.set(HaltReason.DEADLINE)
            return 0.0

        monkeypatch.setattr(runtime_tools, "seconds_until", none_left)
        answered = await ask(claim, INPUT)
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    # The database is not asked for its time, and the tool's check does not run.
    assert (answered.status, clock.reads) == (400, [])
    assert (fake.checks, fake.runs, claim.writer.steps) == ([], [], [])


# A claim that a call has failed, or its budget has ended, starts nothing


def test_a_failed_claim_starts_no_tool_call(clock: Clock) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        claim.state.fail(StoreUnreachable("the store did not answer"))
        return claim, await ask(claim, INPUT)

    claim, answered = in_loop(scenario)
    assert answered.status == 503
    assert answered.json["error"]["message"] == "the worker is ending the claim"
    assert (answered.read, claim.state.refusals) == (False, 0)
    assert (fake.runs, claim.writer.steps) == ([], [])


def test_a_claim_failed_by_the_refusal_cap_starts_no_tool_call(clock: Clock) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool())
        for _ in range(REFUSAL_CAP):
            await ask(claim, INPUT, name="Unknown")
        return claim, await ask(claim, INPUT)

    claim, answered = in_loop(scenario)
    assert str(claim.state.failure()) == REFUSAL_CAP_TEXT
    assert (answered.status, claim.state.refusals) == (503, REFUSAL_CAP)
    assert (fake.runs, claim.writer.steps) == ([], [])


def test_a_claim_failed_during_the_check_writes_no_recovered_result(clock: Clock) -> None:
    fake = Fake(check_answer=ToolResult("noted, found"))

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool(), steps=earlier(intent()))
        loop = asyncio.get_running_loop()

        def fail_now() -> None:
            error = StoreUnreachable("the store did not answer")
            loop.call_soon_threadsafe(claim.state.fail, error)

        fake.on_check = fail_now
        return claim, await ask(claim, INPUT)

    claim, answered = in_loop(scenario)
    assert answered.status == 503
    assert len(fake.checks) == 1
    assert (claim.writer.steps, fake.runs, claim.state.refusals) == ([], [], 0)


def test_a_claim_failed_during_the_check_does_not_run_the_call_again(clock: Clock) -> None:
    # The check says not done: the call would run again.
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool(), steps=earlier(intent()))
        loop = asyncio.get_running_loop()

        def fail_now() -> None:
            error = StoreUnreachable("the store did not answer")
            loop.call_soon_threadsafe(claim.state.fail, error)

        fake.on_check = fail_now
        return claim, await ask(claim, INPUT)

    claim, answered = in_loop(scenario)
    assert answered.status == 503
    assert len(fake.checks) == 1
    assert (claim.writer.steps, fake.runs) == ([], [])


@pytest.mark.parametrize("how", ["stop", "failed", "budget", "closed"])
@pytest.mark.parametrize(
    "check_answer",
    [ToolResult("noted, found"), None, RuntimeError(PRIVATE)],
    ids=["done", "not-done", "unknown"],
)
def test_nothing_that_a_check_finds_is_used_once_the_claim_has_ended(
    check_answer: Any, how: str, clock: Clock
) -> None:
    """The check has its time then. The call is refused like any other, and not counted."""
    fake = Fake(check_answer=check_answer)

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(clock, fake.tool(), steps=earlier(intent()))
        loop = asyncio.get_running_loop()

        def end_now() -> None:
            loop.call_soon_threadsafe(end, claim, how)

        fake.on_check = end_now
        answered = await ask(claim, INPUT)
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert (answered.status, len(fake.checks)) == (503, 1)
    assert (claim.writer.steps, fake.runs, claim.state.refusals) == ([], [], 0)


def test_a_claim_failed_while_the_body_is_read_starts_no_call(clock: Clock) -> None:
    # A repeat of an error result: it would ask the check, which a first run does not.
    fake = Fake(check_answer=ToolResult("noted, found"))

    async def scenario() -> tuple[Claim, Answered]:
        steps = earlier(intent(), result("the tracker did not answer", is_error=True))
        claim = a_claim(clock, fake.tool(), steps=steps)
        held = asyncio.Event()
        asking = asyncio.ensure_future(ask(claim, INPUT, held=held))
        await until(lambda: claim.state.tools is not None and claim.state.tools.in_flight == 1)
        claim.state.fail(StoreUnreachable("the store did not answer"))
        held.set()
        answered = await asking
        await asyncio.sleep(0.1)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert answered.status == 503
    assert (fake.checks, fake.runs, claim.writer.steps) == ([], [], [])


# The input is parsed off the event loop


class Recording(ThreadPoolExecutor):
    """A check pool that records what it is given."""

    def __init__(self) -> None:
        super().__init__(1)
        self.given: list[Any] = []

    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
        self.given.append(fn)
        return super().submit(fn, *args, **kwargs)


def test_the_input_is_parsed_in_the_check_processes(clock: Clock) -> None:
    fake = Fake()
    pool = Recording()

    async def scenario() -> tuple[Answered, Answered]:
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(upstream))
        proxy = ModelProxy(PROVIDER, client=client, checks=pool, tools=RuntimeTools([fake.tool()]))
        claim = a_claim(clock, fake.tool(), proxy=proxy)
        return await ask(claim, INPUT), await ask(claim, b"[1]")

    ran, refused = in_loop(scenario)
    assert pool.given == [runtime_tools.checked_input, runtime_tools.checked_input]
    assert (ran.status, refused.status) == (200, 400)
    assert len(fake.runs) == 1


class Broken(ThreadPoolExecutor):
    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
        raise BrokenProcessPool("a check process died")


def test_a_broken_check_pool_gets_a_fixed_400_and_no_step(clock: Clock) -> None:
    fake = Fake()

    async def scenario() -> tuple[Claim, Answered]:
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(upstream))
        tools = RuntimeTools([fake.tool()])
        proxy = ModelProxy(PROVIDER, client=client, checks=Broken(1), tools=tools)
        claim = a_claim(clock, fake.tool(), proxy=proxy)
        return claim, await ask(claim, INPUT)

    claim, answered = in_loop(scenario)
    assert answered.status == 400
    assert answered.json["error"]["message"] == "the input could not be checked"
    assert (fake.runs, claim.writer.steps) == ([], [])


def test_a_check_pool_that_broke_while_idle_is_made_anew_for_the_call(clock: Clock) -> None:
    fake = Fake()

    async def scenario() -> tuple[Answered, bool]:
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(upstream))
        proxy = ModelProxy(PROVIDER, client=client, tools=RuntimeTools([fake.tool()]))
        try:
            await proxy.ready()
            first = proxy.checks
            assert isinstance(first, ProcessPoolExecutor)
            for process in list(first._processes.values()):
                process.kill()
            await until(lambda: bool(first._broken))
            claim = a_claim(clock, fake.tool(), proxy=proxy)
            return await ask(claim, INPUT), proxy.checks is not first
        finally:
            await proxy.aclose()

    answered, renewed = in_loop(scenario)
    assert (answered.status, renewed) == (200, True)
    assert len(fake.runs) == 1
