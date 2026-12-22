"""The model proxy of `claude_code` jobs, in process: its checks, its budget, its steps.

The app is driven as uvicorn drives it, through ASGI messages, and its
upstream is a stand-in transport. The same proxy behind a real socket, with
the fake provider and the database, is in
`tests/integration/test_model_proxy.py`.
"""

import asyncio
import gc
import hashlib
import ipaddress
import json
import logging
import multiprocessing
import os
import resource
import threading
import time
import tracemalloc
import uuid
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest
from asyncpg import CheckViolationError
from sqlalchemy.exc import DBAPIError

from fake_provider.messages import encode_sse, stream_events
from runtime.config import ProviderConfig
from runtime.failpoints import Failpoints
from runtime.logs import JsonFormatter
from runtime.provider.messages import MAX_TOKEN_COUNT
from runtime.store import held
from runtime.store.held import LeaseLost
from runtime.store.jobs import Job
from runtime.store.payload import check_json
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind
from runtime.worker import model_proxy
from runtime.worker.budget import ALLOWANCE, BUDGET_FAILURE, over_budget
from runtime.worker.halt import Halt, HaltReason
from runtime.worker.held_job import HeldJob, JobFailed, StepWriter, StoreUnreachable, stored
from runtime.worker.lease import Lease
from runtime.worker.model_proxy import (
    BUDGET_TEXT,
    CANCEL_TEXT,
    CHECK_MEMORY,
    CHECK_PROCESSES,
    DEADLINE_TEXT,
    ENDING_READ,
    IMAGE_BOUND,
    IN_FLIGHT,
    MAX_BODY,
    MAX_COMMAS,
    MIB,
    PING,
    REFUSAL_CAP,
    REFUSAL_CAP_TEXT,
    ClaimState,
    ModelProxy,
    Refused,
    check_body,
    check_processes,
    parse_stream,
    unanswered,
    upstream_body,
)

JOB = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947906")
NOW = datetime.now(UTC)
MODEL = "claude-code-test"
KEY = "sk-the-providers-key"
PROVIDER = ProviderConfig(
    api_key=KEY, base_url="http://upstream.test/base/", model=MODEL, max_tokens=1
)
# Words the coding agent reads as a reason to send the request again with other values.
RETRY_WORDS = ("max_tokens", "context length", "prompt is too long")


# What the coding agent sends


def a_body(**changes: Any) -> dict[str, Any]:
    """A request shaped as the coding agent's (keys from its 2.1.354 requests)."""
    body: dict[str, Any] = {
        "model": MODEL,
        "max_tokens": 32000,
        "stream": True,
        "system": [
            {
                "type": "text",
                "text": "You are a coding agent.",
                "cache_control": {"type": "ephemeral"},
            }
        ],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Fix the build."}]},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "Look first.", "signature": "sig"},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "Bash",
                        "input": {"command": "make"},
                    },
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_1",
                        "content": [{"type": "text", "text": "ok"}],
                    }
                ],
            },
        ],
        "tools": [
            {"name": "Bash", "description": "Run a command.", "input_schema": {"type": "object"}}
        ],
        "metadata": {"user_id": "user"},
        "thinking": {"type": "adaptive"},
        "context_management": {"edits": []},
        "output_config": {"effort": "high"},
    }
    body.update(changes)
    return body


def raw(body: dict[str, Any]) -> bytes:
    return json.dumps(body).encode()


def by_json(body: dict[str, Any]) -> int:
    """The body less `max_tokens` as sent upstream, plus one per `,` and `:` in it."""
    rest = {key: value for key, value in body.items() if key != "max_tokens"}
    text = json.dumps(rest, separators=(",", ":"))
    return len(text) + text.count(",") + text.count(":")


def bound_of(body: dict[str, Any]) -> int:
    return check_body(raw(body), MODEL).bound


# The answers upstream gives


def a_message(
    *,
    input_tokens: int = 100,
    output_tokens: int = 20,
    cache_creation: int = 30,
    cache_read: int = 40,
    text: str = "Done.",
) -> dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_creation_input_tokens": cache_creation,
            "cache_read_input_tokens": cache_read,
        },
    }


def sse(message: dict[str, Any]) -> bytes:
    """The fake provider's event stream for `message`."""
    return b"".join(encode_sse(event, data) for event, data in stream_events(message))


def event(name: str, data: dict[str, Any]) -> bytes:
    return encode_sse(name, data)


Answer = Callable[[httpx2.Request], Awaitable[httpx2.Response]]


def streamed(data: bytes, gate: asyncio.Event | None = None, *, broken: bool = False) -> Answer:
    async def answer(request: httpx2.Request) -> httpx2.Response:
        async def chunks() -> AsyncIterator[bytes]:
            if gate is not None:
                await gate.wait()
            yield data
            if broken:
                raise httpx2.ReadError("connection lost")

        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=chunks())

    return answer


def status(
    code: int, kind: str, message: Any = "upstream says no", details: Any = None, **headers: str
) -> Answer:
    async def answer(request: httpx2.Request) -> httpx2.Response:
        error = {"type": kind, "message": message}
        body = {"type": "error", "error": error | ({"details": details} if details else {})}

        async def chunks() -> AsyncIterator[bytes]:
            yield json.dumps(body).encode()

        return httpx2.Response(
            code, headers={"content-type": "application/json", **headers}, content=chunks()
        )

    return answer


class Upstream:
    """Answers the proxy's upstream calls in order, and keeps each request it was sent."""

    def __init__(self, *answers: Answer) -> None:
        self.answers = list(answers)
        self.sent: list[httpx2.Request] = []

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.sent.append(request)
        answer = self.answers.pop(0) if self.answers else streamed(sse(a_message()))
        return await answer(request)


# The claim


class Writer:
    """Records steps as StepWriter does: `tokens_added` rises before append returns.

    `admit` is asked first, as at the append's turn; then `hold` makes the append of
    a kind wait for its event, and `fail` makes it raise.
    """

    def __init__(self) -> None:
        self.steps: list[Step] = []
        self.tokens_added = 0
        # The kinds whose append has begun.
        self.begun: list[StepKind] = []
        self.hold: dict[StepKind, asyncio.Event] = {}
        self.fail: dict[StepKind, list[Exception]] = {}

    async def append(
        self,
        kind: StepKind,
        payload: dict[str, Any],
        *,
        tokens: int = 0,
        admit: Callable[[], None] | None = None,
    ) -> Step:
        check_json(payload)
        if admit is not None:
            admit()
        self.begun.append(kind)
        if kind in self.hold:
            await self.hold[kind].wait()
        if self.fail.get(kind):
            raise self.fail[kind].pop(0)
        step = Step(JOB, len(self.steps) + 1, kind, payload, 3, NOW)
        self.steps.append(step)
        self.tokens_added += tokens
        return step

    def of(self, kind: StepKind) -> list[dict[str, Any]]:
        return [step.payload for step in self.steps if step.kind is kind]


def a_job(budget: int, tokens_used: int = 0, takeovers: int = 0) -> Job:
    return Job(
        id=JOB,
        status=JobStatus.RUNNING,
        spec={"prompt": "Build it."},
        token_budget=budget,
        tokens_used=tokens_used,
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
    upstream: Upstream
    state: ClaimState
    writer: Writer
    running: HeldJob
    # The claim's close, once `end` began it.
    closing: asyncio.Future[None] | None = None


_checks: list[ProcessPoolExecutor] = []


def checks() -> ProcessPoolExecutor:
    """One pool of check processes for all the tests here, started on first use."""
    if not _checks:
        pool = check_processes()
        # Started here, as the worker starts them before it serves.
        for started in [pool.submit(model_proxy._ready) for _ in range(CHECK_PROCESSES)]:
            started.result()
        _checks.append(pool)
    return _checks[0]


@pytest.fixture(autouse=True, scope="module")
def check_processes_started() -> None:
    """The shared check processes are started before any test's bounded loop.

    Their first start, a fork server and CHECK_PROCESSES processes, is not
    counted in the scenario of the first test that asks for them.
    """
    checks()


def a_claim(
    upstream: Upstream,
    *,
    budget: int = 1_000_000,
    tokens_used: int = 0,
    steps: list[Step] | None = None,
    own_checks: bool = False,
    failpoints: Failpoints | None = None,
    takeovers: int = 0,
    make_writer: Callable[[Lease], StepWriter] | None = None,
) -> Claim:
    """A registered claim. Called inside the test's event loop.

    `make_writer`, if given, makes the store's StepWriter from the claim's lease.
    """
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(upstream))
    proxy = ModelProxy(PROVIDER, client=client, checks=None if own_checks else checks())
    lease = Lease(JOB, 3, timedelta(hours=1), claimed_at=0.0, clock=lambda: 1.0)
    # The fake or the store's: the tests read the fake's steps.
    writer: Any = Writer() if make_writer is None else make_writer(lease)
    running = HeldJob(
        a_job(budget, tokens_used, takeovers),
        lease,
        Halt(JOB),
        asyncio.Event(),
        writer,
        steps or [],
    )
    state = proxy.register(running, MODEL, failpoints=failpoints)
    return Claim(proxy, upstream, state, writer, running)


@dataclass
class Answered:
    status: int
    headers: dict[str, str]
    body: bytes
    # The body as it was sent, piece by piece.
    pieces: list[bytes] = field(default_factory=list)
    # Whether the app read the request body.
    read: bool = False
    completed: bool = False
    closes: int = 0
    disconnected: bool = False

    @property
    def error(self) -> dict[str, Any]:
        found: dict[str, Any] = json.loads(self.body)["error"]
        return found


async def ask(
    claim: Claim,
    body: bytes,
    *,
    token: str | None = None,
    headers: tuple[tuple[bytes, bytes], ...] = (),
    path: str = "/v1/messages",
    method: str = "POST",
    query: bytes = b"beta=true",
    gone: asyncio.Event | None = None,
    sent: list[dict[str, Any]] | None = None,
    more: bool = False,
) -> Answered:
    """One request through the app, as uvicorn passes it. `gone` set: the client closes.

    `sent`, if given, gets each message the app sends as it is sent. `more`: the
    body announces another piece, which never arrives.
    """
    sent = [] if sent is None else sent
    answered = Answered(0, {}, b"")
    first = True
    disconnected = gone or asyncio.Event()

    def close() -> None:
        answered.closes += 1
        disconnected.set()

    async def receive() -> dict[str, Any]:
        nonlocal first
        if first:
            first = False
            answered.read = True
            return {"type": "http.request", "body": body, "more_body": more}
        await disconnected.wait()
        answered.disconnected = True
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    key = claim.state.token if token is None else token
    scope = {
        "type": "http",
        "state": {model_proxy.CLOSE_CONNECTION: close},
        "method": method,
        "path": path,
        "query_string": query,
        "headers": [(b"x-api-key", key.encode()), *headers],
    }
    await claim.proxy(scope, receive, send)
    for message in sent:
        if message["type"] == "http.response.start":
            answered.status = message["status"]
            answered.headers = {k.decode(): v.decode() for k, v in message["headers"]}
        else:
            answered.pieces.append(message.get("body", b""))
            if not message.get("more_body", False):
                answered.completed = True
    answered.body = b"".join(answered.pieces)
    return answered


# A guard against a hang, not a bound any test asserts: a check process forks per
# check, and a scenario that is right took more than 20 s on a loaded host.
SCENARIO_HANG = 120


def in_loop[T](scenario: Callable[[], Awaitable[T]]) -> T:
    async def bounded() -> T:
        guard = asyncio.timeout(SCENARIO_HANG)
        try:
            async with guard:
                return await scenario()
        except TimeoutError:
            if guard.expired():
                pytest.fail(f"the scenario did not end in {SCENARIO_HANG} s: a hang")
            raise

    return asyncio.run(bounded())


async def settle(claim: Claim) -> None:
    """Wait for the claim's calls to end."""
    while claim.state.tasks:
        await asyncio.wait(set(claim.state.tasks))


async def until(check: Callable[[], bool]) -> None:
    while not check():  # noqa: ASYNC110 - the app has no event for each state
        await asyncio.sleep(0.01)


# The body checks (the container is untrusted)


def test_a_body_like_the_coding_agents_goes_upstream_as_checked() -> None:
    body = a_body()
    checked = check_body(raw(body), MODEL)

    assert checked.max_tokens == 32000
    assert checked.bound == by_json(body) + ALLOWANCE
    # The checked value, written again, with the output limit put back.
    assert json.loads(upstream_body(checked, 500)) == {**body, "max_tokens": 500}


def test_text_that_is_not_unicode_is_refused() -> None:
    """A lone surrogate, written as its escape: it has no bytes to count."""
    text = raw(a_body(metadata={"user_id": "X"})).replace(b'"X"', b'"\\ud800"')
    with pytest.raises(Refused, match="cannot count"):
        check_body(text, MODEL)


def test_text_outside_ascii_goes_upstream_as_escapes_and_counts_its_bytes() -> None:
    body = a_body(metadata={"user_id": "\u00e9\u6f22"})
    checked = check_body(raw(body), MODEL)
    sent = upstream_body(checked, 1)
    sent.decode("ascii")
    assert json.loads(sent)["metadata"]["user_id"] == "\u00e9\u6f22"


def without(key: str) -> dict[str, Any]:
    return {name: value for name, value in a_body().items() if name != key}


def with_block(block: Any) -> dict[str, Any]:
    return a_body(messages=[{"role": "user", "content": [block]}])


def in_tool_result(block: Any) -> dict[str, Any]:
    result = {"type": "tool_result", "tool_use_id": "t", "content": [block]}
    return with_block(result)


URL_IMAGE = {"type": "image", "source": {"type": "url", "url": "https://example.test/x.png"}}
FILE_IMAGE = {"type": "image", "source": {"type": "file", "file_id": "file_1"}}
DOCUMENT = {
    "type": "document",
    "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="},
}


@pytest.mark.parametrize(
    "body",
    [
        with_block({"type": ["text"], "text": "x"}),
        with_block({"type": {"text": 1}}),
        in_tool_result({"type": ["image"]}),
        a_body(system=[{"type": {"a": 1}, "text": "x"}]),
    ],
)
def test_a_block_whose_type_is_not_text_gets_400_counted(body: dict[str, Any]) -> None:
    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        return claim, await ask(claim, raw(body))

    claim, answered = in_loop(scenario)
    assert answered.status == 400
    assert "type the runtime does not pass on" in answered.error["message"]
    assert claim.upstream.sent == []
    assert claim.state.refusals == 1


def test_any_other_error_in_the_check_gets_400_counted_and_logs_its_type_only(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(raw: bytes, model: str) -> Any:
        raise KeyError(raw.decode())

    monkeypatch.setattr(model_proxy, "check_body", broken)
    private = "a-text-only-the-body-holds"

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        # In a thread of this process, where the broken check is in place.
        claim.proxy.checks = ThreadPoolExecutor(1)
        return claim, await ask(claim, raw(a_body(metadata={"user_id": private})))

    claim, answered = in_loop(scenario)
    assert answered.status == 400
    assert answered.error["message"] == "the request body could not be checked"
    assert claim.state.refusals == 1
    (record,) = [r for r in caplog.records if r.getMessage() == "model call body check failed"]
    assert getattr(record, "error_type", None) == "KeyError"
    assert private not in caplog.text


@pytest.mark.parametrize(
    ("body", "says"),
    [
        (a_body(stream=False), "stream"),
        (without("stream"), "stream"),
        (a_body(model="claude-other"), "model other than the job's"),
        (a_body(max_tokens=0), "output limit"),
        (a_body(max_tokens=True), "output limit"),
        (a_body(max_tokens=10.0), "output limit"),
        (a_body(max_tokens="10"), "output limit"),
        (a_body(max_tokens=MAX_TOKEN_COUNT + 1), "output limit"),
        (without("max_tokens"), "output limit"),
        (a_body(mcp_servers=[]), "mcp_servers"),
        (a_body(container="c"), "container"),
        (a_body(tools=[{"type": "web_search_20250305", "name": "web_search"}]), "tool"),
        (a_body(tools=[{"type": "web_fetch_20250910", "name": "web_fetch"}]), "tool"),
        (a_body(tools=[{"type": "code_execution_20250825", "name": "code_execution"}]), "tool"),
        (a_body(tools=[{"type": "bash_20250124", "name": "bash"}]), "tool"),
        (a_body(tools=[{"type": "text_editor_20250728", "name": "e"}]), "tool"),
        (a_body(tools=[{"type": "computer_20250124", "name": "c"}]), "tool"),
        (a_body(tools=["Bash"]), "tool"),
        (a_body(tools={"name": "Bash"}), "tools"),
        (with_block(URL_IMAGE), "not in the request itself"),
        (with_block(FILE_IMAGE), "not in the request itself"),
        (with_block({"type": "image", "source": {"type": "base64"}}), "without its data"),
        (with_block(DOCUMENT), "type the runtime does not pass on"),
        (with_block({"type": "search_result", "source": "s", "title": "t", "content": []}), "type"),
        (
            with_block({"type": "server_tool_use", "id": "s", "name": "web_search", "input": {}}),
            "type",
        ),
        (with_block({"text": "no type"}), "type"),
        (with_block("text, not a block"), "type"),
        (in_tool_result(URL_IMAGE), "not in the request itself"),
        (in_tool_result(DOCUMENT), "type"),
        (a_body(system=[URL_IMAGE]), "system"),
        (a_body(system=7), "system"),
        (a_body(messages={"role": "user"}), "messages"),
        (a_body(messages=["hello"]), "message is not an object"),
    ],
)
def test_a_body_the_runtime_does_not_pass_on_is_refused(body: dict[str, Any], says: str) -> None:
    with pytest.raises(Refused) as refused:
        check_body(raw(body), MODEL)
    assert (refused.value.status, refused.value.kind) == (400, "invalid_request_error")
    assert says in refused.value.message


@pytest.mark.parametrize(
    "text",
    [
        # A duplicate key: the provider's parser could take the other value.
        b'{"model": "claude-code-test", "model": "claude-other", "stream": true, "max_tokens": 1}',
        b'{"model": "claude-code-test", "stream": true, "max_tokens": 1, "stream": false}',
        b'{"model": "claude-code-test", "stream": true, "max_tokens": NaN, "messages": []}',
        b'{"model": "claude-code-test", "stream": true, "max_tokens": Infinity, "messages": []}',
        b'{"model": "claude-code-test", "stream": true, "max_tokens": -Infinity, "messages": []}',
        b"[" * 100_000 + b"]" * 100_000,
        b"\xff\xfe not text",
        b"",
        b"[]",
        b'"a string"',
    ],
)
def test_a_body_that_is_not_one_plain_json_object_is_refused(text: bytes) -> None:
    with pytest.raises(Refused) as refused:
        check_body(text, MODEL)
    assert refused.value.status == 400


def test_a_body_over_the_comma_limit_is_refused_before_it_is_parsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_parse(*args: Any, **named: Any) -> Any:
        raise AssertionError("parsed")

    monkeypatch.setattr(json, "loads", no_parse)
    text = b'{"messages": [' + b"1," * (MAX_COMMAS + 1) + b"1]}"
    with pytest.raises(Refused, match="commas"):
        check_body(text, MODEL)


def test_an_image_counts_at_least_the_most_tokens_an_image_costs() -> None:
    def with_image(data: str) -> dict[str, Any]:
        image = {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": data},
        }
        return in_tool_result(image)

    small, large = "A" * 10, "A" * (IMAGE_BOUND * 3)
    # A small one counts as the most an image costs, besides its bytes.
    image = with_image(small)
    assert bound_of(image) == by_json(image) - len(small) + IMAGE_BOUND + ALLOWANCE
    # A large one counts by its bytes, which are more.
    image = with_image(large)
    assert bound_of(image) == by_json(image) + ALLOWANCE


def test_a_thinking_budget_is_read_for_the_budget_check() -> None:
    body = a_body(thinking={"type": "enabled", "budget_tokens": 4000})
    assert check_body(raw(body), MODEL).thinking_budget == 4000
    assert check_body(raw(a_body()), MODEL).thinking_budget is None


# The answer's events


def test_the_fake_providers_stream_reads_with_its_cache_tokens() -> None:
    parsed = parse_stream(
        sse(a_message(input_tokens=100, output_tokens=20, cache_creation=30, cache_read=40))
    )
    assert parsed.complete
    assert parsed.usage == {
        "input_tokens": 100,
        "cache_creation_input_tokens": 30,
        "cache_read_input_tokens": 40,
        "output_tokens": 20,
    }
    assert parsed.tokens == 190
    assert parsed.content == [{"type": "text", "text": "Done."}]
    assert (parsed.message_id, parsed.model, parsed.stop_reason) == ("msg_1", MODEL, "end_turn")


# The shapes of the Messages API's stream (prior-art): message_start carries
# input and cache counts and output 1; each message_delta the running output
# total, and may carry input or cache counts that replace the earlier ones.
API_STREAM = b"".join(
    [
        event(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_api",
                    "type": "message",
                    "role": "assistant",
                    "model": MODEL,
                    "content": [],
                    "stop_reason": None,
                    "usage": {
                        "input_tokens": 10,
                        "cache_creation_input_tokens": 5,
                        "cache_read_input_tokens": 20,
                        "output_tokens": 1,
                    },
                },
            },
        ),
        event("ping", {"type": "ping"}),
        event(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""},
            },
        ),
        event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "Plan: "},
            },
        ),
        event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "run make."},
            },
        ),
        event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "EqQB"},
            },
        ),
        event("content_block_stop", {"type": "content_block_stop", "index": 0}),
        event(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "tool_use", "id": "toolu_9", "name": "Bash", "input": {}},
            },
        ),
        event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": '{"comm'},
            },
        ),
        event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": 'and": "make"}'},
            },
        ),
        event("content_block_stop", {"type": "content_block_stop", "index": 1}),
        event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                "usage": {"output_tokens": 7},
            },
        ),
        event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {},
                "usage": {"output_tokens": 12, "input_tokens": 11, "cache_read_input_tokens": 21},
            },
        ),
        event("message_stop", {"type": "message_stop"}),
    ]
)


def test_the_last_message_delta_gives_the_output_total_and_replaces_input_counts() -> None:
    parsed = parse_stream(API_STREAM)
    assert parsed.usage == {
        "input_tokens": 11,
        "cache_creation_input_tokens": 5,
        "cache_read_input_tokens": 21,
        "output_tokens": 12,
    }
    # Not 7 + 12: the output count is a running total.
    assert parsed.tokens == 11 + 5 + 21 + 12
    assert parsed.content == [
        {"type": "thinking", "thinking": "Plan: run make.", "signature": "EqQB"},
        {"type": "tool_use", "id": "toolu_9", "name": "Bash", "input": {"command": "make"}},
    ]
    assert parsed.stop_reason == "tool_use"


@pytest.mark.parametrize("end", [b"\r\n", b"\r"])
def test_events_with_other_line_ends_read_the_same(end: bytes) -> None:
    assert parse_stream(API_STREAM.replace(b"\n", end)) == parse_stream(API_STREAM)


@pytest.mark.parametrize("end", [b"\n", b"\r\n", b"\r"])
def test_a_held_answer_counts_its_usage_with_any_line_end(end: bytes) -> None:
    parsed = parse_stream(ERROR_THEN_STOP.replace(b"\n", end))
    assert (parsed.whole, parsed.tokens, parsed.error_type) == (False, 190, "api_error")


def test_a_count_in_an_event_the_sdks_skip_is_charged() -> None:
    parsed = parse_stream(PLAIN.replace(b"event: message_delta", b"event: ping"))
    assert (parsed.whole, parsed.tokens) == (True, 190)


def test_a_block_of_another_type_is_counted_not_kept() -> None:
    start, *rest = API_STREAM.split(b"event: ping")
    other = event(
        "content_block_start",
        {
            "type": "content_block_start",
            "index": 5,
            "content_block": {"type": "server_tool_use", "id": "s"},
        },
    )
    parsed = parse_stream(start + other + b"event: ping" + b"".join(rest) + b"data: {not json\n\n")
    assert parsed.unparsed == 2
    assert [block["type"] for block in parsed.content] == ["thinking", "tool_use"]


@pytest.mark.parametrize("kind", [["text"], {"text": 1}])
def test_a_block_whose_type_is_not_text_is_counted_not_kept(kind: Any) -> None:
    other = event(
        "content_block_start",
        {"type": "content_block_start", "index": 5, "content_block": {"type": kind}},
    )
    parsed = parse_stream(API_STREAM + other)
    assert parsed.unparsed == 1


def test_a_cut_stream_has_no_known_tokens() -> None:
    cut = API_STREAM.split(b"event: message_delta")[0]
    parsed = parse_stream(cut)
    assert not parsed.complete
    assert parsed.tokens is None
    # What arrived is kept.
    assert parsed.content[1]["input"] == {"command": "make"}


NOT_COUNTS = [True, False, -1, 1.5, 10.0, "10", MAX_TOKEN_COUNT + 1, [], {}]


# A null cache count reads as 0 (the test after this one).
@pytest.mark.parametrize(
    ("name", "value"),
    [(name, value) for name in ("input_tokens", "output_tokens") for value in [*NOT_COUNTS, None]]
    + [("cache_read_input_tokens", value) for value in NOT_COUNTS],
)
def test_a_usage_count_that_is_not_a_plain_count_makes_the_usage_unknown(
    name: str, value: Any
) -> None:
    message = a_message()
    message["usage"][name] = value
    data = sse(message)
    if name == "output_tokens":
        # The fake sends the output count on message_delta.
        data = data.replace(
            b'"usage": {"output_tokens": 20}',
            b'"usage": {"output_tokens": ' + json.dumps(value).encode() + b"}",
        )
    parsed = parse_stream(data)
    assert parsed.usage is None
    assert parsed.tokens is None


@pytest.mark.parametrize("name", ["cache_read_input_tokens", "input_tokens"])
def test_a_null_input_count_in_the_last_delta_keeps_the_count_read_at_the_start(
    name: str,
) -> None:
    message = a_message(input_tokens=0, output_tokens=30, cache_creation=0, cache_read=0)
    message["usage"][name] = 50000
    delta = b'"usage": {"output_tokens": 30, "' + name.encode() + b'": null}'
    data = sse(message).replace(b'"usage": {"output_tokens": 30}', delta)
    assert delta in data
    assert parse_stream(data).tokens == 50030


def without_final_count(data: bytes, how: str) -> bytes:
    """`data` with its last `message_delta` gone, or holding no output count."""
    events = data.split(b"event: ")
    (index,) = [i for i, part in enumerate(events) if part.startswith(b"message_delta")]
    if how == "no delta":
        del events[index]
    else:
        events[index] = events[index].replace(b'"usage": {"output_tokens": 20}', b'"usage": {}')
    return b"event: ".join(events)


@pytest.mark.parametrize("how", ["no delta", "no output count"])
def test_a_stream_without_its_final_output_count_has_unknown_tokens(how: str) -> None:
    data = without_final_count(sse(a_message()), how)
    assert b"message_stop" in data
    parsed = parse_stream(data)
    assert not parsed.complete
    assert parsed.tokens is None


PLAIN = sse(a_message())
BEFORE_DELTA = PLAIN.split(b"event: message_delta")[0]
AFTER_DELTA = PLAIN.split(b"event: message_stop")[0]
IN_TEXT = PLAIN.split(b"event: content_block_stop")[0]
STREAM_ERROR = event("error", {"type": "error", "error": {"type": "api_error"}})
STOP = {"type": "message_stop"}
ERROR_THEN_STOP = AFTER_DELTA + STREAM_ERROR + event("message_stop", STOP)
# A client skips a ping whatever its data says.
STOP_IN_A_PING = AFTER_DELTA + event("ping", STOP)


@pytest.mark.parametrize(
    ("data", "whole"),
    [
        pytest.param(PLAIN, True, id="plain"),
        pytest.param(without_final_count(PLAIN, "no delta"), True, id="no-count"),
        pytest.param(BEFORE_DELTA, False, id="before-delta"),
        pytest.param(AFTER_DELTA, False, id="after-delta"),
        pytest.param(IN_TEXT + STREAM_ERROR, False, id="in-text"),
        pytest.param(PLAIN + event("error", {"type": "error", "error": {}}), False, id="untyped"),
        pytest.param(ERROR_THEN_STOP, False, id="error-then-stop"),
        pytest.param(PLAIN.replace(b"\n", b"\r\n"), True, id="crlf"),
        pytest.param(PLAIN[:-1], False, id="cut-in-the-stops-end"),
        pytest.param(PLAIN[:-2], False, id="cut-before-the-stops-end"),
        pytest.param(PLAIN + event("error", {}), False, id="error-by-name-only"),
        pytest.param(PLAIN + b"event: error\ndata: not json\n\n", False, id="error-not-json"),
        pytest.param(PLAIN + b"event: error\n\n", False, id="error-without-data"),
        pytest.param(PLAIN + b"event: error\ndata: {}\n", True, id="error-without-its-end"),
        pytest.param(STOP_IN_A_PING, False, id="stop-in-a-ping"),
        pytest.param(PLAIN.replace(b"\n", b"\r"), True, id="cr"),
        pytest.param(PLAIN.replace(b"\n", b"\r\n")[:-2], False, id="crlf-cut-in-the-stops-end"),
        pytest.param(
            BEFORE_DELTA
            + b"event: content_block_delta\ndata: {not\n\n"
            + PLAIN[len(BEFORE_DELTA) :],
            False,
            id="undecodable-delta",
        ),
        # The official SDKs skip an event without data, and any ping.
        pytest.param(PLAIN + b"event: later\n\n", True, id="no-data"),
        pytest.param(PLAIN + b"event: message_delta\ndata:\n\n", True, id="empty-data"),
        pytest.param(PLAIN + event("later", {"type": "later"}), True, id="unknown-event"),
        pytest.param(PLAIN + b"event: later\ndata: not json\n\n", False, id="unknown-not-json"),
        pytest.param(PLAIN + b"event: ping\ndata: not json\n\n", True, id="ping-not-json"),
        pytest.param(PLAIN + b"data: not json\n\n", True, id="no-name-not-json"),
        # A field without its colon is empty. An empty name can stay for the next event.
        pytest.param(PLAIN + b"event\ndata: not json\n\n", False, id="empty-name-not-json"),
        pytest.param(PLAIN + b"event\n\ndata: not json\n\n", False, id="empty-name-carried"),
        pytest.param(PLAIN + b"event:\n\ndata: not json\n\n", False, id="empty-value-carried"),
        pytest.param(PLAIN + b"event: error\nevent: later\n\n", True, id="error-renamed"),
        pytest.param(PLAIN + event("later", {"type": "error"}), False, id="error-by-type-only"),
        pytest.param(AFTER_DELTA + event("later", STOP), False, id="stop-under-another-name"),
        pytest.param(AFTER_DELTA + b"event: message_stop\ndata: 1\n\n", False, id="no-object"),
        pytest.param(PLAIN.replace(b'_stop"}\n\n', b'_stop", "x": NaN}\n\n'), False, id="nan"),
        pytest.param(PLAIN + b": \xff\n\n", False, id="comment-not-utf-8"),
        pytest.param(PLAIN + b"\xef\xbb\xbfevent: error\n\n", False, id="line-with-a-mark"),
        pytest.param(PLAIN.replace(b"data: ", b"data: \xef\xbb\xbf"), False, id="data-with-a-mark"),
    ],
)
def test_a_whole_answer_has_a_stop_and_no_error(data: bytes, whole: bool) -> None:
    assert parse_stream(data).whole is whole


def test_a_call_whose_stream_has_no_final_output_count_counts_its_reservation() -> None:
    data = without_final_count(sse(a_message()), "no delta")

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(streamed(data)))
        return claim, await ask(claim, raw(a_body(max_tokens=100)))

    claim, answered = in_loop(scenario)
    assert answered.body == data
    assert answered.completed and not answered.closes
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert "withheld" not in recorded
    assert (recorded["cut"], recorded["tokens"]) == (True, bound_of(a_body()) + 100)


def test_a_missing_or_null_cache_count_is_0() -> None:
    message = a_message()
    del message["usage"]["cache_read_input_tokens"]
    message["usage"]["cache_creation_input_tokens"] = None
    parsed = parse_stream(sse(message))
    assert parsed.usage is not None
    assert parsed.tokens == 100 + 20


def test_a_tool_call_whose_input_is_not_json_keeps_its_text() -> None:
    broken = API_STREAM.replace(b'and\\": \\"make\\"}', b"and")
    parsed = parse_stream(broken)
    assert parsed.content[1]["input"] is None
    assert parsed.content[1]["partial_json"] == '{"command'


def test_an_error_event_is_named_and_the_stream_is_not_complete() -> None:
    start = API_STREAM.split(b"event: content_block_start")[0]
    error = event("error", {"type": "error", "error": {"type": "overloaded_error", "message": "x"}})
    parsed = parse_stream(start + error)
    assert parsed.error_type == "overloaded_error"
    assert parsed.tokens is None


# Calls without an answer, from earlier claims


def step(seq: int, kind: StepKind, payload: dict[str, Any]) -> Step:
    return Step(JOB, seq, kind, payload, 2, NOW)


def request(seq: int, bound: int, sent: int) -> Step:
    return step(
        seq, StepKind.MODEL_REQUEST, {"request": 1, "input_bound": bound, "max_tokens": sent}
    )


def response(seq: int, of: int) -> Step:
    return step(seq, StepKind.MODEL_RESPONSE, {"request": of, "status": 200, "tokens": 5})


def test_an_earlier_claims_call_without_a_response_counts_its_reservation() -> None:
    steps = [
        request(1, 100, 50),
        response(2, 1),
        request(3, 200, 70),
        # Answered by the request number alone, which repeats across claims: not a pair.
        step(4, StepKind.MODEL_RESPONSE, {"request": 1}),
        request(5, 300, 90),
        # An agent kind's request has no bound: not one of these.
        step(6, StepKind.MODEL_REQUEST, {"model": "m", "max_tokens": 10, "messages": 1}),
    ]
    assert unanswered(steps) == 200 + 70 + 300 + 90


# The routes and the token


def test_only_post_to_messages_is_served() -> None:
    async def scenario() -> list[int]:
        claim = a_claim(Upstream())
        found = []
        for method, path in [
            ("GET", "/v1/messages"),
            ("POST", "/v1/messages/count_tokens"),
            ("GET", "/v1/models"),
            ("POST", "/v1/complete"),
            ("POST", "/"),
        ]:
            found.append((await ask(claim, raw(a_body()), method=method, path=path)).status)
        assert claim.upstream.sent == []
        assert claim.writer.steps == []
        return found

    assert in_loop(scenario) == [404] * 5


@pytest.mark.parametrize(
    "headers",
    [
        (),
        ((b"x-api-key", b"not-the-token"),),
        ((b"authorization", b"Bearer not-the-token"),),
        ((b"authorization", b"Basic xyz"),),
    ],
)
def test_an_unknown_token_gets_401_before_its_body_is_read(
    headers: tuple[tuple[bytes, bytes], ...],
) -> None:
    async def scenario() -> Answered:
        claim = a_claim(Upstream())
        found = await ask(claim, raw(a_body()), token="", headers=headers)
        assert claim.upstream.sent == []
        return found

    answered = in_loop(scenario)
    assert answered.status == 401
    assert answered.error["type"] == "authentication_error"
    assert not answered.read


def test_the_token_is_taken_from_a_bearer_header_too() -> None:
    async def scenario() -> Answered:
        claim = a_claim(Upstream())
        bearer = (b"authorization", f"Bearer {claim.state.token}".encode())
        return await ask(claim, raw(a_body()), token="", headers=(bearer,))

    assert in_loop(scenario).status == 200


def test_the_headers_upstream_carry_the_providers_key_and_not_the_claims() -> None:
    sent: dict[str, Any] = {}

    async def scenario() -> None:
        claim = a_claim(Upstream())
        headers = (
            (b"anthropic-version", b"2023-06-01"),
            (b"anthropic-beta", b"claude-code-20250219,interleaved-thinking-2025-05-14"),
            (b"x-claude-code-session-id", b"11111111-2222-4333-8444-555555555555"),
            (b"x-stainless-retry-count", b"0"),
            (b"authorization", f"Bearer {claim.state.token}".encode()),
            (b"host", b"10.9.0.2:8081"),
            (b"content-type", b"text/plain"),
            (b"content-encoding", b"gzip"),
            (b"accept-encoding", b"gzip, br"),
            (b"expect", b"100-continue"),
            (b"connection", b"keep-alive"),
            (b"proxy-authorization", b"Basic x"),
            (b"content-length", b"999"),
            (b"x-forwarded-for", b"10.0.0.1"),
            (b"cookie", b"a=b"),
            (b"anthropic-dangerous-direct-browser-access", b"true"),
            (b"x-other", b"1"),
            (b"accept", b"application/json"),
            (b"user-agent", b"claude-cli/2.1.354"),
            (b"x-app", b"cli"),
        )
        await ask(claim, raw(a_body()), headers=headers, query=b"beta=true&other=1")
        (request,) = claim.upstream.sent
        sent["url"] = str(request.url)
        sent["headers"] = dict(request.headers)
        sent["token"] = claim.state.token

    in_loop(scenario)
    headers = sent["headers"]
    assert sent["url"] == "http://upstream.test/base/v1/messages?beta=true"
    assert headers["x-api-key"] == KEY
    assert "authorization" not in headers
    assert sent["token"] not in json.dumps(headers)
    assert headers["anthropic-version"] == "2023-06-01"
    assert headers["anthropic-beta"] == "claude-code-20250219,interleaved-thinking-2025-05-14"
    assert headers["x-claude-code-session-id"] == "11111111-2222-4333-8444-555555555555"
    assert headers["x-stainless-retry-count"] == "0"
    assert headers["content-type"] == "application/json"
    assert headers["accept-encoding"] == "identity"
    assert headers["host"] == "upstream.test"
    for name, value in [
        ("accept", "application/json"),
        ("user-agent", "claude-cli/2.1.354"),
        ("x-app", "cli"),
    ]:
        assert headers[name] == value
    # Only the allowlist and what the client library writes for itself.
    assert set(headers) == {
        "anthropic-version",
        "anthropic-beta",
        "x-claude-code-session-id",
        "x-stainless-retry-count",
        "accept",
        "user-agent",
        "x-app",
        "x-api-key",
        "content-type",
        "accept-encoding",
        "host",
        "content-length",
        "connection",
    }
    assert headers["content-length"] != "999"


# Sent by the pinned CLI for the real models' names
# (test_the_cli_names_only_features_the_proxy_passes_on).
CLI_BETAS = (
    "claude-code-20250219",
    "interleaved-thinking-2025-05-14",
    "context-management-2025-06-27",
    "per-turn-control-2026-07-01",
    "mid-conversation-tool-changes-2026-07-01",
    "thinking-token-count-2026-05-13",
    "effort-2025-11-24",
    "thinking-display-updates-2026-08-18",
)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([",".join(CLI_BETAS)], ",".join(CLI_BETAS)),
        ([", ".join(reversed(CLI_BETAS))], ",".join(reversed(CLI_BETAS))),
        (
            [" , effort-2025-11-24,unknown, effort-2025-11-24 , "],
            "effort-2025-11-24,effort-2025-11-24",
        ),
        (["Effort-2025-11-24,effort-2025,effort-2025-11-24-extra,\teffort-2025-11-24"], None),
        (["claude-code-20250219", "future"], None),
        ([" , , "], None),
    ],
    ids=["all", "reverse-spaced", "mixed", "lookalikes", "last-field", "empty"],
)
def test_only_known_beta_names_reach_upstream(values: list[str], expected: str | None) -> None:
    async def scenario() -> None:
        claim = a_claim(Upstream())
        headers = tuple((b"anthropic-beta", value.encode()) for value in values)
        answer = await ask(claim, raw(a_body()), headers=headers, query=b"other=1&beta=true")
        assert answer.status == 200
        (request,) = claim.upstream.sent
        assert request.headers.get("anthropic-beta") == expected
        assert request.url.query == b"beta=true"

    in_loop(scenario)


def test_a_dropped_beta_name_is_logged_once_per_claim_without_the_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def dropped() -> list[tuple[str, Any]]:
        lines = [r for r in caplog.records if r.getMessage() == model_proxy.DROPPED_BETA_LINE]
        return [(line.levelname, line.__dict__["job_id"]) for line in lines]

    async def scenario() -> None:
        # Two claims of one proxy.
        claim = a_claim(Upstream())
        second = claim.proxy.register(claim.running, MODEL)
        for logged, state in ((1, claim.state), (2, second)):
            for value in (b"effort-2025-11-24", b"effort-2025-11-24, marker-1", b"marker-2,"):
                header = (b"anthropic-beta", value)
                answer = await ask(claim, raw(a_body()), token=state.token, headers=(header,))
                assert answer.status == 200
            assert dropped() == [("WARNING", JOB)] * logged

    with caplog.at_level(logging.INFO, logger="runtime.worker"):
        in_loop(scenario)
    assert len(dropped()) == 2
    # The container writes the names: none reaches the worker's log.
    assert not any("marker" in JsonFormatter().format(record) for record in caplog.records)


def test_known_beta_names_and_empty_ones_log_nothing(caplog: pytest.LogCaptureFixture) -> None:
    async def scenario() -> None:
        claim = a_claim(Upstream())
        for value in (",".join(CLI_BETAS), "", " , "):
            header = (b"anthropic-beta", value.encode())
            assert (await ask(claim, raw(a_body()), headers=(header,))).status == 200

    with caplog.at_level(logging.INFO, logger="runtime.worker"):
        in_loop(scenario)
    assert model_proxy.DROPPED_BETA_LINE not in [r.getMessage() for r in caplog.records]


@pytest.mark.parametrize("name", [b"x-stainless-os", b"anthropic-beta"])
@pytest.mark.parametrize("value", [b"caf\xc3\xa9", b"a\x7fb", b"a\x00b", b"\xff"])
def test_a_header_value_outside_printable_ascii_gets_400_counted(name: bytes, value: bytes) -> None:
    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        return claim, await ask(claim, raw(a_body()), headers=((name, value),))

    claim, answered = in_loop(scenario)
    assert answered.status == 400
    assert answered.error["message"] == "a request header holds a byte outside printable ASCII"
    assert claim.upstream.sent == []
    assert not answered.read
    assert claim.state.refusals == 1


def test_the_upstream_client_follows_no_redirect_and_reads_no_environment() -> None:
    proxy = ModelProxy(PROVIDER, checks=checks())
    assert proxy.client.follow_redirects is False
    assert proxy.client.trust_env is False


# One call, its steps and its answer


def test_a_call_is_a_request_step_then_a_response_step_then_the_answer_unchanged() -> None:
    data = sse(a_message(input_tokens=100, output_tokens=20, cache_creation=30, cache_read=40))

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(streamed(data)), tokens_used=7)
        session = (b"x-claude-code-session-id", b"session-1")
        return claim, await ask(claim, raw(a_body()), headers=(session,))

    claim, answered = in_loop(scenario)
    assert answered.status == 200
    assert answered.headers["content-type"] == "text/event-stream"
    assert answered.body == data
    bound = bound_of(a_body())
    (asked,) = claim.writer.of(StepKind.MODEL_REQUEST)
    (sent,) = claim.upstream.sent
    assert asked == {
        "request": 1,
        "model": MODEL,
        "max_tokens_asked": 32000,
        "max_tokens": 32000,
        "input_bound": bound,
        "tokens_used": 7,
        "reserved": 0,
        "body_bytes": len(sent.content),
        "body_sha256": __import__("hashlib").sha256(sent.content).hexdigest(),
        "session_id": "session-1",
    }
    (answer,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert answer["request"] == claim.writer.steps[0].seq
    assert answer["tokens"] == 190
    assert answer["cut"] is False
    assert answer["content"] == [{"type": "text", "text": "Done."}]
    assert claim.writer.tokens_added == 190
    assert (claim.state.reserved, claim.state.in_flight, claim.state.unrecorded) == (0, 0, 0)


@pytest.mark.parametrize("takeovers", [0, 1])
def test_the_request_failpoint_fires_after_the_request_step_and_before_upstream(
    takeovers: int,
) -> None:
    """Only on a job never taken over: the worker that takes it over gets past it."""
    upstream = Upstream()
    # At each firing: the steps written and the calls sent upstream.
    fired: list[tuple[list[StepKind], int]] = []
    claims: list[Claim] = []

    def crash() -> None:
        fired.append(([step.kind for step in claims[0].writer.steps], len(upstream.sent)))

    async def scenario() -> Answered:
        failpoints = Failpoints("after_model_request", crash=crash)
        claims.append(a_claim(upstream, failpoints=failpoints, takeovers=takeovers))
        return await ask(claims[0], raw(a_body()))

    answered = in_loop(scenario)
    assert answered.status == 200
    assert fired == ([([StepKind.MODEL_REQUEST], 0)] if takeovers == 0 else [])
    assert len(upstream.sent) == 1


TOO_LONG = "prompt is too long: 210000 tokens > 200000 maximum"
# Not at the start of the text: what stands before it may name the account.
LATER = f"acct_private: {TOO_LONG}"
# This text wins over that of a refused thinking block.
BOTH = f"{TOO_LONG}. The block is bound to a different conversation."
CREDIT = "Your credit balance is too low to access the Anthropic API."


@pytest.mark.parametrize(
    ("code", "kind", "sent", "message"),
    [
        (400, "invalid_request_error", TOO_LONG, TOO_LONG),
        (400, "invalid_request_error", "Prompt Is Too Long", "Prompt Is Too Long"),
        (413, "request_too_large", TOO_LONG, TOO_LONG),
        (400, "invalid_request_error", BOTH, BOTH),
        (400, "invalid_request_error", CREDIT, "the provider refused the call (status 400)"),
        (400, "invalid_request_error", LATER, "the provider refused the call (status 400)"),
        (413, "request_too_large", "too big", "the provider refused the call (status 413)"),
        (429, "rate_limit_error", TOO_LONG, "the provider refused the call (status 429)"),
        (529, "overloaded_error", "busy", "the provider refused the call (status 529)"),
        (500, "api_error", TOO_LONG, "the provider refused the call (status 500)"),
    ],
)
def test_only_a_prompt_too_long_error_keeps_the_providers_message(
    code: int, kind: str, sent: str, message: str
) -> None:
    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(status(code, kind, sent)))
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert answered.status == code
    assert answered.error == {"type": kind, "message": message}
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert recorded == {"request": 1, "status": code, "error_type": kind, "tokens": 0}


SIGNATURE = "messages.1.content.0: Invalid `signature` in `thinking` block"
BOUND = "The block is bound to a different conversation. acct_private changed `system`."


@pytest.mark.parametrize(
    "sent",
    [
        f"{SIGNATURE}. {BOUND}",
        f"messages.3.content.0: {BOUND}",
        SIGNATURE,
        BOUND.upper(),
        SIGNATURE.upper(),
        "messages.1.content.0.thinking.signature: Field required",
        "messages.1.content.0: Invalid `data` in `redacted_thinking` block",
        "messages.1.content.0: `thinking` or `redacted_thinking` blocks in the latest assistant"
        " message cannot be modified. These blocks must remain as they were in the original"
        " response.",
        # Looked for anywhere in the message: the words around it can change.
        f"messages.1: a block was refused ({BOUND})",
    ],
    ids=[
        "both",
        "bound",
        "signature",
        "bound-upper",
        "signature-upper",
        "no-signature",
        "redacted",
        "modified",
        "in-other-words",
    ],
)
def test_a_refused_thinking_block_is_named_by_the_proxys_own_text(sent: str) -> None:
    """The token the coding agent's documentation gives a gateway for this refusal."""
    answer = status(
        400, "invalid_request_error", sent, **{"x-should-retry": "false", "request-id": "req_1"}
    )

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(answer))
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert answered.status == 400
    # The whole body: nothing of the provider's text is in it.
    assert json.loads(answered.body) == {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": "capability_rejected: thinking_signature",
        },
    }
    assert answered.headers["x-should-retry"] == "false"
    assert answered.headers["request-id"] == "req_1"
    # Counted and recorded as any other 400.
    assert claim.state.refusals == 1
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert recorded == {
        "request": 1,
        "status": 400,
        "error_type": "invalid_request_error",
        "tokens": 0,
    }


@pytest.mark.parametrize(
    ("code", "sent"),
    [
        *((code, f"{SIGNATURE}. {BOUND}") for code in (403, 413, 422, 429, 500, 529)),
        # Another 400 about a thinking block, and messages that are no text.
        (400, "messages.1.content: thinking blocks may only be in `assistant` messages"),
        (400, None),
        (400, [SIGNATURE, BOUND]),
        (400, {"text": BOUND}),
    ],
    ids=["403", "413", "422", "429", "500", "529", "another-400", "none", "list", "object"],
)
def test_any_other_refusal_keeps_the_fixed_text(code: int, sent: Any) -> None:
    async def scenario() -> Answered:
        return await ask(a_claim(Upstream(status(code, "an_error", sent))), raw(a_body()))

    answered = in_loop(scenario)
    assert answered.status == code
    assert answered.error == {
        "type": "an_error",
        "message": f"the provider refused the call (status {code})",
    }


@pytest.mark.parametrize(
    ("details", "sent", "got"),
    [
        ({"error_code": "enforced_spend_limit_reached"}, {}, "false"),
        ({"error_code": "enforced_spend_limit_reached"}, {"X-Should-Retry": "true"}, "false"),
        ({"error_code": "another"}, {"X-Should-Retry": "true"}, "true"),
        ({"error_code": "another"}, {}, None),
        ("enforced_spend_limit_reached", {}, None),
        (None, {}, None),
    ],
)
def test_a_spend_cap_tells_the_agent_not_to_retry(
    details: Any, sent: dict[str, str], got: str | None
) -> None:
    """The agent would wait out any other 429 until the job's deadline."""
    answer = status(429, "rate_limit_error", "private", details, **sent)

    async def scenario() -> Answered:
        return await ask(a_claim(Upstream(answer)), raw(a_body()))

    answered = in_loop(scenario)
    assert answered.status == 429
    assert answered.headers.get("x-should-retry") == got
    assert b"private" not in answered.body and b"spend" not in answered.body


def test_an_upstream_error_passes_through_with_its_status_and_retry_headers() -> None:
    answer = status(
        529,
        "overloaded_error",
        **{
            "retry-after": "7",
            "x-should-retry": "true",
            "anthropic-ratelimit-unified-status": "allowed",
            "request-id": "req_1",
            "set-cookie": "no",
        },
    )

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(answer))
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert answered.status == 529
    # The provider's text stays in the worker.
    assert json.loads(answered.body) == {
        "type": "error",
        "error": {
            "type": "overloaded_error",
            "message": "the provider refused the call (status 529)",
        },
    }
    assert answered.headers["content-type"] == "application/json"
    for name, value in [
        ("retry-after", "7"),
        ("x-should-retry", "true"),
        ("request-id", "req_1"),
    ]:
        assert answered.headers[name] == value
    # The account's rate-limit state stays in the worker.
    assert "anthropic-ratelimit-unified-status" not in answered.headers
    assert "set-cookie" not in answered.headers
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert recorded == {
        "request": 1,
        "status": 529,
        "error_type": "overloaded_error",
        "tokens": 0,
    }
    assert claim.state.refusals == 0


def test_an_upstream_that_cannot_be_reached_gets_502_and_a_response_of_0_tokens() -> None:
    async def unreachable(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(unreachable))
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert answered.status == 502
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert (recorded["status"], recorded["tokens"], recorded["error_type"]) == (
        None,
        0,
        "ConnectError",
    )


def test_an_upstream_200_that_is_not_an_event_stream_gets_502() -> None:
    async def page(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, headers={"content-type": "text/html"}, content=b"<html>")

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(page))
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert answered.status == 502
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    # The provider may have spent tokens on it: the reservation counts.
    assert recorded["status"] == 200
    assert recorded["error_type"] == "not_an_event_stream"
    assert (recorded["cut"], recorded["tokens"]) == (True, bound_of(a_body()) + 32000)


def iterated(top: dict[str, Any], iterations: Any) -> bytes:
    """A stream whose last usage holds `iterations`, as a call that ran more than one pass."""
    return b"".join(
        [
            event(
                "message_start",
                {"type": "message_start", "message": {**a_message(), "content": []}},
            ),
            event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": "Done."},
                },
            ),
            event("content_block_stop", {"type": "content_block_stop", "index": 0}),
            event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {**top, "iterations": iterations},
                },
            ),
            event("message_stop", {"type": "message_stop"}),
        ]
    )


ITERATIONS = [
    {"input_tokens": 5000, "output_tokens": 800},
    {
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_creation_input_tokens": 30,
        "cache_read_input_tokens": 40,
    },
]
TOP = {
    "input_tokens": 100,
    "output_tokens": 20,
    "cache_creation_input_tokens": 30,
    "cache_read_input_tokens": 40,
}


def test_a_call_is_recorded_at_its_iterations_when_they_sum_above_the_top_level() -> None:
    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(streamed(iterated(TOP, ITERATIONS))))
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert answered.status == 200
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert recorded["tokens"] == 5800 + 190
    assert recorded["usage"]["iterations"] == 5990
    assert claim.writer.tokens_added == 5990


def test_iterations_below_the_top_level_leave_the_top_level() -> None:
    parsed = parse_stream(iterated(TOP, [{"input_tokens": 10, "output_tokens": 1}]))
    assert parsed.tokens == 190


@pytest.mark.parametrize(
    "iterations",
    [
        "many",
        [{"input_tokens": -1, "output_tokens": 1}],
        [{"input_tokens": 10}],
        [{"input_tokens": 10, "output_tokens": True}],
        ["pass"],
    ],
)
def test_iterations_that_cannot_be_read_make_the_usage_unknown(iterations: Any) -> None:
    parsed = parse_stream(iterated(TOP, iterations))
    assert parsed.usage is None
    assert parsed.tokens is None


def test_iterations_in_message_start_are_read_too() -> None:
    message = {**a_message(), "usage": {**TOP, "iterations": ITERATIONS}}
    assert parse_stream(sse(message)).tokens == 5990


@pytest.mark.parametrize(
    ("error", "tokens", "cut"),
    [
        (httpx2.ConnectTimeout, 0, None),
        (httpx2.PoolTimeout, 0, None),
        (httpx2.ReadError, "reservation", True),
        (httpx2.RemoteProtocolError, "reservation", True),
        (httpx2.WriteError, "reservation", True),
        (httpx2.ReadTimeout, "reservation", True),
    ],
)
def test_a_transport_error_counts_the_reservation_unless_nothing_was_sent(
    error: type[httpx2.TransportError], tokens: Any, cut: bool | None
) -> None:
    async def failing(request: httpx2.Request) -> httpx2.Response:
        raise error("failed", request=request)

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(failing))
        answered = await ask(claim, raw(a_body(max_tokens=500)))
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert answered.status == 502
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    expected = bound_of(a_body()) + 500 if tokens == "reservation" else tokens
    assert recorded["tokens"] == expected
    assert recorded.get("cut") is cut
    assert recorded["error_type"] == error.__name__
    assert claim.writer.tokens_added == expected
    assert (claim.state.reserved, claim.state.unrecorded) == (0, 0)


class GoesOn(httpx2.AsyncByteStream):
    """A body without an end, whose connection takes a moment to close."""

    closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            yield b"x" * 200

    async def aclose(self) -> None:
        await asyncio.sleep(0.05)
        self.closed = True


@pytest.mark.parametrize("status", [200, 529])
def test_an_answer_cut_at_its_limit_is_closed_before_its_slot_is_free(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While its claim goes on. An end of the claim can cut the close too."""
    monkeypatch.setattr(model_proxy, "MAX_ANSWER", 100)
    monkeypatch.setattr(model_proxy, "MAX_ERROR_BODY", 100)
    body, closed = GoesOn(), []

    async def goes_on(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, headers={"content-type": "text/event-stream"}, stream=body)

    async def scenario() -> Answered:
        claim = a_claim(Upstream(goes_on))
        finish = claim.state.finish

        def finished(call: Any) -> None:
            closed.append(body.closed)
            finish(call)

        monkeypatch.setattr(claim.state, "finish", finished)
        answered = await ask(claim, raw(a_body()))
        await settle(claim)
        return answered

    assert (in_loop(scenario).status, closed) == (status, [True])


@pytest.mark.parametrize("how", ["lost", "cancelled", "stop"])
def test_an_error_answer_whose_close_is_cut_keeps_its_record_and_goes_out(
    how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The claim ends while the connection of an error answer over the limit is being closed."""
    monkeypatch.setattr(model_proxy, "MAX_ERROR_BODY", 100)
    closing = asyncio.Event()

    class NeverClosed(GoesOn):
        async def aclose(self) -> None:
            closing.set()
            await asyncio.Event().wait()

    async def busy(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(529, stream=NeverClosed())

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(busy))
        asking = asyncio.ensure_future(ask(claim, raw(a_body())))
        await closing.wait()
        end(claim, how)
        answered = await asking
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert (recorded["status"], recorded["tokens"], answered.status) == (529, 0, 529)
    assert (claim.state.unrecorded, claim.state.in_flight) == (0, 0)


def test_an_answer_over_its_limit_is_not_released_and_counts_its_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Such an answer has no step and ends no claim: the next call counts it as used."""
    monkeypatch.setattr(model_proxy, "MAX_ANSWER", 100)
    body = raw(a_body(max_tokens=500))

    async def scenario() -> tuple[Claim, Answered, int]:
        claim = a_claim(Upstream())
        answered = await ask(claim, body)
        await settle(claim)
        unrecorded = claim.state.unrecorded
        await ask(claim, body)
        await settle(claim)
        return claim, answered, unrecorded

    claim, answered, unrecorded = in_loop(scenario)
    assert answered.status == 200
    assert b"event: error" in answered.body
    assert b"Done." not in answered.body
    assert (claim.writer.of(StepKind.MODEL_RESPONSE), claim.state.failure()) == ([], None)
    assert unrecorded == bound_of(a_body()) + 500
    requests = claim.writer.of(StepKind.MODEL_REQUEST)
    assert [request["tokens_used"] for request in requests] == [0, unrecorded]


def test_the_server_has_its_stated_limits() -> None:
    config = ModelProxy(PROVIDER, checks=checks()).server().config
    # The connection cap bounds the requests at once: uvicorn's own limit is off.
    assert config.http is model_proxy.Connection
    assert (model_proxy.PEER_CONNECTIONS, model_proxy.CONNECTIONS) == (8, 32)
    assert model_proxy.HEADER_SECONDS == 10.0
    assert model_proxy.READ_SIZE == 16 * 1024
    assert (config.limit_concurrency, config.timeout_keep_alive) == (None, 75)
    assert config.timeout_graceful_shutdown == 5
    assert (config.access_log, config.proxy_headers, config.lifespan) == (False, False, "off")


def test_the_check_processes_start_by_forkserver() -> None:
    pool = check_processes()
    try:
        context = pool._mp_context
        assert context is not None
        assert context.get_start_method() == "forkserver"
    finally:
        pool.shutdown()


def test_a_tokenless_malformed_request_logs_no_warning(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    async def scenario() -> list[bytes]:
        proxy = ModelProxy(PROVIDER, checks=checks())
        server = proxy.server()
        sock = model_proxy.bind(ipaddress.IPv4Address("127.0.0.1"), 0)
        serving = await model_proxy.start(server, sock)
        answers = []
        try:
            for request in [
                b"NOT HTTP AT ALL\r\n\r\n",
                b"GET / HTTP/1.1\r\nhost: x\r\nconnection: upgrade\r\nupgrade: h2c\r\n\r\n",
            ]:
                reader, writer = await asyncio.open_connection(*sock.getsockname())
                writer.write(request)
                answers.append(await reader.read(1000))
                writer.close()
                await writer.wait_closed()
        finally:
            await model_proxy.shut(server, serving)
            sock.close()
        return answers

    answers = in_loop(scenario)
    assert answers[0].startswith(b"HTTP/1.1 400")
    assert answers[1].startswith(b"HTTP/1.1 404")
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_one_turn_of_the_loop_takes_a_small_piece_of_a_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A piece is parsed in the turn that reads it: chunks of one byte make that slow, and
    the calls and lease renewals of every other job wait for it."""
    taken: list[int] = []
    received = model_proxy.Connection.data_received

    def data_received(self: model_proxy.Connection, data: bytes) -> None:
        taken.append(len(data))
        received(self, data)

    monkeypatch.setattr(model_proxy.Connection, "data_received", data_received)

    async def scenario() -> bytes:
        claim = a_claim(Upstream())
        server = claim.proxy.server()
        sock = model_proxy.bind(ipaddress.IPv4Address("127.0.0.1"), 0)
        serving = await model_proxy.start(server, sock)
        try:
            reader, writer = await asyncio.open_connection(*sock.getsockname())
            head = f"POST /v1/messages HTTP/1.1\r\nhost: x\r\nx-api-key: {claim.state.token}\r\n"
            body = b"1\r\n{\r\n" * 100_000 + b"0\r\n\r\n"
            writer.write(f"{head}transfer-encoding: chunked\r\n\r\n".encode() + body)
            answer = await reader.read(1000)
            writer.close()
            await writer.wait_closed()
            return answer
        finally:
            await model_proxy.shut(server, serving)
            sock.close()

    assert in_loop(scenario).startswith(b"HTTP/1.1 400")
    assert sum(taken) > 600_000
    assert max(taken) == model_proxy.READ_SIZE


class Kept(logging.Handler):
    """Keeps each record, and whether `serving` had ended when it was made."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.records: list[tuple[logging.LogRecord, bool | None]] = []
        self.serving: asyncio.Task[None] | None = None

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((record, None if self.serving is None else self.serving.done()))


def test_the_proxy_logs_one_line_when_it_listens_and_one_once_it_has_stopped() -> None:
    """On the root logger, as the worker's JSON log reads them: the server's own lines are
    errors only. The stopped line comes once the server has ended."""
    kept = Kept()
    root = logging.getLogger()
    level = root.level

    def lines() -> list[tuple[str, Any, Any, bool | None]]:
        return [
            (r.getMessage(), getattr(r, "address", None), getattr(r, "port", None), ended)
            for r, ended in kept.records
            if r.getMessage().startswith("model proxy")
        ]

    async def scenario() -> int:
        server = ModelProxy(PROVIDER, checks=checks()).server()
        sock = model_proxy.bind(ipaddress.IPv4Address("127.0.0.1"), 0)
        port: int = sock.getsockname()[1]
        try:
            serving = await model_proxy.start(server, sock)
            kept.serving = serving
            await model_proxy.shut(server, serving)
            return port
        finally:
            sock.close()

    root.addHandler(kept)
    root.setLevel(logging.INFO)
    try:
        port = in_loop(scenario)
    finally:
        root.removeHandler(kept)
        root.setLevel(level)
    # The listening line is made before its task is known here: None.
    assert lines() == [
        ("model proxy listening", "127.0.0.1", port, None),
        ("model proxy stopped", None, None, True),
    ]


def test_the_claims_token_is_in_no_log_record_of_a_call(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert answered.status == 200
    assert caplog.records
    for record in caplog.records:
        assert claim.state.token not in repr(record.__dict__)
        assert claim.state.token not in record.getMessage()


@pytest.mark.parametrize(
    ("data", "broken"),
    [
        pytest.param(BEFORE_DELTA, False, id="before-delta"),
        pytest.param(AFTER_DELTA, False, id="after-delta"),
        pytest.param(IN_TEXT + STREAM_ERROR, False, id="error"),
        pytest.param(ERROR_THEN_STOP, False, id="error-then-stop"),
        pytest.param(IN_TEXT, True, id="transport"),
        pytest.param(PLAIN[:-1], True, id="stop-without-its-end"),
        pytest.param(STOP_IN_A_PING, False, id="stop-in-a-ping"),
    ],
)
def test_a_broken_answer_is_recorded_and_held_back(
    data: bytes, broken: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=model_proxy.log.name)

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(streamed(data, broken=broken)))
        return claim, await ask(claim, raw(a_body(max_tokens=100)))

    claim, answered = in_loop(scenario)
    assert answered.status == 200
    assert answered.body == b""
    assert not answered.completed
    assert answered.closes == 1 and answered.disconnected
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert recorded["withheld"] is True
    assert recorded["content"] == a_message()["content"]
    if STREAM_ERROR in data:
        assert recorded["error_type"] == "api_error"
    cut = data not in (ERROR_THEN_STOP, PLAIN[:-1], STOP_IN_A_PING)
    tokens = bound_of(a_body()) + 100 if cut else 190
    assert recorded["cut"] is cut
    assert recorded["tokens"] == claim.writer.tokens_added == tokens
    (line,) = [r for r in caplog.records if r.name == model_proxy.log.name]
    logged = json.loads(JsonFormatter().format(line))
    del logged["time"]
    assert logged == {
        "logger": model_proxy.log.name,
        "level": "warning",
        "message": "model answer held back",
        "job_id": str(JOB),
        "request": 1,
        "tokens": tokens,
    }


def test_a_transport_error_after_message_stop_leaves_the_answer_whole() -> None:
    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(streamed(PLAIN, broken=True)))
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert answered.body == PLAIN
    assert answered.completed and not answered.closes
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert "withheld" not in recorded
    assert recorded["tokens"] == 190


def test_the_next_call_counts_the_held_answer_once() -> None:
    async def scenario() -> Claim:
        claim = a_claim(Upstream(streamed(BEFORE_DELTA)))
        body = raw(a_body(max_tokens=100))
        first = await ask(claim, body)
        assert first.closes == 1
        second = await ask(claim, body)
        assert second.body == PLAIN
        await settle(claim)
        return claim

    claim = in_loop(scenario)
    _, retry = claim.writer.of(StepKind.MODEL_REQUEST)
    assert (retry["tokens_used"], retry["reserved"]) == (bound_of(a_body()) + 100, 0)
    assert (claim.state.reserved, claim.state.unrecorded, claim.state.in_flight) == (0, 0, 0)


def test_a_broken_answer_is_recorded_after_the_client_leaves(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> Claim:
        gate, gone = asyncio.Event(), asyncio.Event()
        claim = a_claim(Upstream(streamed(BEFORE_DELTA, gate)))
        sent: list[dict[str, Any]] = []
        asking = asyncio.create_task(ask(claim, raw(a_body()), gone=gone, sent=sent))
        await until(lambda: bool(sent))
        gone.set()
        answered = await asking
        gate.set()
        await settle(claim)
        assert answered.closes == 0
        return claim

    claim = in_loop(scenario)
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert recorded["withheld"] is True
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_the_wait_for_a_silent_provider_is_the_official_sdks() -> None:
    client = ModelProxy(PROVIDER, checks=checks()).client
    assert client.timeout.read == anthropic.DEFAULT_TIMEOUT.read


def test_agent_env_sets_how_the_coding_agent_retries() -> None:
    env = model_proxy.agent_env("token", ipaddress.IPv4Address("127.0.0.1"), 8081, MODEL)
    assert [item for item in env if item.startswith("CLAUDE_CODE_")] == [
        "CLAUDE_CODE_RETRY_WATCHDOG=1",
        "CLAUDE_CODE_MAX_RETRIES=10",
        "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK=1",
    ]


def test_an_answer_whose_content_cannot_be_stored_keeps_its_tokens() -> None:
    data = sse(a_message(text="nul \x00 inside"))

    async def scenario() -> Claim:
        claim = a_claim(Upstream(streamed(data)))
        await ask(claim, raw(a_body()))
        return claim

    (recorded,) = in_loop(scenario).writer.of(StepKind.MODEL_RESPONSE)
    assert recorded["content_dropped"] is True
    assert "content" not in recorded
    assert recorded["tokens"] == 190


@pytest.mark.parametrize("arrays", [96, 97], ids=["depth-100", "depth-101"])
def test_tool_answer_at_the_stored_depth_limit_keeps_its_charge(arrays: int) -> None:
    # The payload, content list, block and input object add four more levels.
    value: Any = 1
    for _ in range(arrays):
        value = [value]
    block = {"type": "tool_use", "name": "read", "id": "tool_1", "input": {"value": value}}
    message = {**a_message(), "stop_reason": "tool_use", "content": [block]}
    data = sse(message)

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(streamed(data)), tokens_used=7)
        answered = await ask(claim, raw(a_body()))
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert answered.status == 200
    assert answered.body == data
    request, response = claim.writer.steps
    assert (request.kind, response.kind) == (StepKind.MODEL_REQUEST, StepKind.MODEL_RESPONSE)
    payload = response.payload
    assert payload["request"] == request.seq
    assert payload["usage"] == message["usage"]
    assert payload["stop_reason"] == "tool_use"
    assert payload["cut"] is False
    assert payload["tokens"] == claim.writer.tokens_added == 190
    assert claim.state.used() == 197
    assert claim.state.failure() is None
    assert (claim.state.reserved, claim.state.in_flight, claim.state.unrecorded) == (0, 0, 0)
    if arrays == 96:
        assert payload["content"] == [block]
        assert "content_dropped" not in payload
    else:
        assert "content" not in payload
        assert payload["content_dropped"] is True


# The budget


def test_a_call_that_does_not_fit_with_nothing_in_flight_is_refused_and_ends_the_claim() -> None:
    body = a_body()
    bound = bound_of(body)

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(), budget=bound + 50, tokens_used=50)
        return claim, await ask(claim, raw(body))

    claim, answered = in_loop(scenario)
    assert answered.status == 400
    assert answered.error == {"type": "invalid_request_error", "message": BUDGET_TEXT}
    assert not any(word in answered.error["message"] for word in RETRY_WORDS)
    assert claim.upstream.sent == []
    assert claim.writer.steps == []
    # The job's error, as the agent kind words it. Not a failed call.
    assert claim.state.budget_failure() == over_budget(50, bound + 50, bound)
    assert claim.state.failure() is None


def test_each_budget_refusal_is_logged_with_its_job_its_digest_and_its_max_tokens(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A call sent again shows by its digest, and a changed `max_tokens` by the number:
    the first is the budget's, the next the end's."""
    body = a_body(max_tokens=32000)
    sent, lower = raw(body), raw({**body, "max_tokens": 1000})

    async def scenario() -> None:
        claim = a_claim(Upstream(), budget=bound_of(body))
        await ask(claim, sent)
        await ask(claim, lower)

    with caplog.at_level(logging.INFO, logger="runtime.worker"):
        in_loop(scenario)
    line = "model call refused for the token budget"
    refused = [
        (record.job_id, record.refusal, record.body_sha256, record.max_tokens)  # type: ignore[attr-defined]
        for record in caplog.records
        if record.getMessage() == line
    ]
    # Of the body without `max_tokens`: a call sent again with a lower one has the same.
    digest = hashlib.sha256(check_body(sent, MODEL).rest).hexdigest()
    assert refused == [(JOB, "budget", digest, 32000), (JOB, "claim_ending", digest, 1000)]


# The refusal line: one per call the proxy refuses itself


def refusal_lines(caplog: pytest.LogCaptureFixture) -> list[tuple[Any, int, str]]:
    return [
        (record.job_id, record.status, record.error_type)  # type: ignore[attr-defined]
        for record in caplog.records
        if record.getMessage() == model_proxy.REFUSED_LINE
    ]


def unlogged_lines(caplog: pytest.LogCaptureFixture) -> list[tuple[Any, int]]:
    return [
        (record.job_id, record.cap)  # type: ignore[attr-defined]
        for record in caplog.records
        if record.getMessage() == model_proxy.UNLOGGED_LINE
    ]


async def refused_by_check(claim: Claim) -> list[Answered]:
    return [await ask(claim, raw(a_body(model="claude-other")))]


async def refused_for_the_budget(claim: Claim) -> list[Answered]:
    # Its input bound alone is over the claim's budget of 100,000.
    large = [{"role": "user", "content": [{"type": "text", "text": "x" * 120_000}]}]
    return [await ask(claim, raw(a_body(messages=large)))]


async def refused_as_halted(claim: Claim) -> list[Answered]:
    claim.running.halt.set(HaltReason.DEADLINE)
    return [await ask(claim, raw(a_body()))]


async def refused_as_lost(claim: Claim) -> list[Answered]:
    claim.running.lease.mark_lost()
    return [await ask(claim, raw(a_body()))]


async def refused_as_over(claim: Claim) -> list[Answered]:
    # No renewal was refused: the lease's deadline alone has passed (ADR 0057).
    claim.running.lease.clock = lambda: 1.0 + 3600
    return [await ask(claim, raw(a_body()))]


async def refused_in_flight(claim: Claim) -> list[Answered]:
    gate = asyncio.Event()
    claim.upstream.answers = [streamed(sse(a_message()), gate), streamed(sse(a_message()), gate)]
    held = [asyncio.ensure_future(ask(claim, raw(a_body(max_tokens=10)))) for _ in range(2)]
    await until(lambda: len(claim.upstream.sent) == 2)
    third = await ask(claim, raw(a_body()))
    gate.set()
    return [*(await asyncio.gather(*held)), third]


async def refused_as_unreachable(claim: Claim) -> list[Answered]:
    async def unreachable(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route", request=request)

    claim.upstream.answers = [unreachable]
    return [await ask(claim, raw(a_body()))]


@pytest.mark.parametrize(
    ("refuse", "line"),
    [
        (refused_by_check, (400, "invalid_request_error")),
        (refused_for_the_budget, (400, "invalid_request_error")),
        (refused_as_halted, (400, "invalid_request_error")),
        (refused_as_lost, (401, "authentication_error")),
        (refused_as_over, (401, "authentication_error")),
        (refused_in_flight, (429, "rate_limit_error")),
        (refused_as_unreachable, (502, "api_error")),
    ],
    ids=["check", "budget", "halted", "lease-lost", "lease-over", "in-flight", "unreachable"],
)
def test_each_call_the_proxy_refuses_logs_one_line_with_its_job_status_and_error_type(
    refuse: Callable[[Claim], Awaitable[list[Answered]]],
    line: tuple[int, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> tuple[Claim, list[Answered]]:
        claim = a_claim(Upstream(), budget=100_000)
        answered = await refuse(claim)
        await settle(claim)
        return claim, answered

    with caplog.at_level(logging.INFO, logger="runtime.worker"):
        claim, answered = in_loop(scenario)
    refused = [each for each in answered if each.status != 200]
    assert [(each.status, each.error["type"]) for each in refused] == [line]
    assert refusal_lines(caplog) == [(JOB, *line)]
    # Nothing of the request: no body, no header, no token.
    (record,) = [r for r in caplog.records if r.getMessage() == model_proxy.REFUSED_LINE]
    plain = {*logging.makeLogRecord({}).__dict__, "message", "asctime"}
    assert set(record.__dict__) - plain == {
        "job_id",
        "status",
        "error_type",
    }
    assert claim.state.token not in repr(record.__dict__)


def test_a_claim_past_its_deadline_is_refused_before_anything_is_written() -> None:
    """No renewal was refused, but the lease's deadline passed: the claim is over (ADR 0057)."""

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(streamed(sse(a_message()))))
        claim.running.lease.clock = lambda: 1.0 + 3600
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert (answered.status, answered.error["type"]) == (401, "authentication_error")
    assert claim.upstream.sent == []
    assert claim.writer.steps == []


@pytest.mark.parametrize("how", ["over", "lost"])
def test_a_call_whose_request_step_comes_back_past_the_lease_is_not_sent(how: str) -> None:
    """The lease ran out, or was refused, while the request step was written (ADR 0057).

    The step is in the log, but the call is not sent: another worker may hold the job.
    """

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(streamed(sse(a_message()))))
        written = claim.writer.append

        async def append(kind: StepKind, payload: dict[str, Any], **options: Any) -> Step:
            step = await written(kind, payload, **options)
            if kind is StepKind.MODEL_REQUEST:
                if how == "over":
                    claim.running.lease.clock = lambda: 1.0 + 3600
                else:
                    claim.running.lease.mark_lost()
            return step

        claim.writer.append = append  # type: ignore[method-assign]
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert claim.upstream.sent == []
    assert answered.status == 401
    assert answered.error["type"] == "authentication_error"
    assert claim.writer.of(StepKind.MODEL_REQUEST) != []


def test_an_answer_withheld_after_its_200_logs_a_refusal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The client has the status; the stream ends with an error event."""
    monkeypatch.setattr(model_proxy, "MAX_ANSWER", 100)

    async def scenario() -> Answered:
        claim = a_claim(Upstream(streamed(sse(a_message()))))
        answered = await ask(claim, raw(a_body(max_tokens=500)))
        await settle(claim)
        return answered

    with caplog.at_level(logging.INFO, logger="runtime.worker"):
        answered = in_loop(scenario)
    assert answered.status == 200
    assert refusal_lines(caplog) == [(JOB, 200, "api_error")]


def test_answered_calls_an_unknown_token_and_an_upstream_error_log_no_refusal_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unknown token has no job. An upstream error is the provider's, in its step."""

    async def scenario() -> list[int]:
        claim = a_claim(Upstream(streamed(sse(a_message())), status(404, "not_found_error")))
        answered = [await ask(claim, raw(a_body())), await ask(claim, raw(a_body()))]
        unknown = "not-a-claims-token"
        answered.append(await ask(claim, raw(a_body()), token=unknown))
        await settle(claim)
        return [each.status for each in answered]

    with caplog.at_level(logging.INFO, logger="runtime.worker"):
        statuses = in_loop(scenario)
    assert statuses == [200, 404, 401]
    assert refusal_lines(caplog) == []


# After a budget refusal: ENDING_READ calls read and logged, every later one refused unread


class Recording(ThreadPoolExecutor):
    """A pool that counts the checks submitted to it."""

    def __init__(self, threads: int = 1) -> None:
        super().__init__(threads)
        self.submitted = 0

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        self.submitted += 1
        return super().submit(fn, *args, **kwargs)


def budget_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.refusal  # type: ignore[attr-defined]
        for record in caplog.records
        if record.getMessage() == "model call refused for the token budget"
    ]


def test_after_a_budget_refusal_the_next_calls_are_read_and_logged_and_later_ones_refused_unread(
    caplog: pytest.LogCaptureFixture,
) -> None:
    body = a_body()
    after = ENDING_READ + 3

    async def scenario() -> tuple[Claim, list[Answered], list[int]]:
        claim = a_claim(Upstream(), budget=bound_of(body))
        pool = Recording()
        claim.proxy.checks = pool
        answered, checked = [], []
        for _ in range(1 + after):
            answered.append(await ask(claim, raw(body)))
            checked.append(pool.submitted)
        pool.shutdown()
        return claim, answered, checked

    with caplog.at_level(logging.INFO, logger="runtime.worker"):
        claim, answered, checked = in_loop(scenario)
    refused = [(each.status, each.error["message"]) for each in answered]
    assert refused == [(400, BUDGET_TEXT)] * (1 + after)
    # The refused call, then ENDING_READ read and checked; the rest are not.
    read = 1 + ENDING_READ
    assert [each.read for each in answered] == [True] * read + [False] * (after - ENDING_READ)
    assert checked == [*range(1, read + 1)] + [read] * (after - ENDING_READ)
    assert budget_lines(caplog) == ["budget"] + ["claim_ending"] * ENDING_READ
    assert refusal_lines(caplog) == [(JOB, 400, "invalid_request_error")] * read
    # Every refusal counts toward the cap.
    assert claim.state.refusals == 1 + after
    assert claim.upstream.sent == []


def test_a_claim_refused_for_the_budget_logs_within_its_bound_and_holds_both_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The cap's failure is set too; the budget's error decides the job's
    (`test_a_call_failure_at_the_moment_of_a_budget_refusal_fails_the_job_for_the_budget`)."""
    body = a_body()
    calls = 2 * REFUSAL_CAP

    async def scenario() -> Claim:
        claim = a_claim(Upstream(), budget=bound_of(body))
        for _ in range(calls):
            await ask(claim, raw(body))
        return claim

    with caplog.at_level(logging.INFO, logger="runtime.worker"):
        claim = in_loop(scenario)
    # The bound as stated: one budget line and 5 `claim_ending` lines.
    assert budget_lines(caplog) == ["budget"] + ["claim_ending"] * 5
    assert len(refusal_lines(caplog)) == 1 + 5
    assert claim.state.refusals == calls
    reason = claim.state.budget_failure()
    assert reason is not None
    assert reason.startswith(BUDGET_FAILURE)
    assert str(claim.state.failure()) == REFUSAL_CAP_TEXT


def test_calls_in_their_check_as_the_budget_refusal_comes_leave_at_most_5_ending_lines(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """IN_FLIGHT calls in their check as the claim is refused for the budget: one is the
    refusal, the others pass the early check before it and are not among the next 5."""
    release = threading.Event()
    real = model_proxy.check_body

    def held_check(raw: bytes, model: str) -> Any:
        release.wait(10)
        return real(raw, model)

    monkeypatch.setattr(model_proxy, "check_body", held_check)
    body = a_body()

    async def scenario() -> tuple[list[Answered], list[Answered], Answered]:
        claim = a_claim(Upstream(), budget=bound_of(body))
        claim.proxy.checks = pool = ThreadPoolExecutor(IN_FLIGHT)
        asking = [asyncio.ensure_future(ask(claim, raw(body))) for _ in range(IN_FLIGHT)]
        await until(lambda: claim.state.in_flight == IN_FLIGHT)
        release.set()
        racing = list(await asyncio.gather(*asking))
        next_calls = [await ask(claim, raw(body)) for _ in range(ENDING_READ)]
        later = await ask(claim, raw(body))
        pool.shutdown()
        return racing, next_calls, later

    with caplog.at_level(logging.INFO, logger="runtime.worker"):
        racing, next_calls, later = in_loop(scenario)
    assert [(each.status, each.read) for each in racing + next_calls] == [(400, True)] * (
        IN_FLIGHT + ENDING_READ
    )
    assert budget_lines(caplog) == ["budget"] + ["claim_ending"] * ENDING_READ
    assert (later.status, later.read) == (400, False)


def test_the_next_calls_after_a_budget_refusal_count_whatever_their_check_says(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A call the check refuses (another model) counts toward the 5 too."""
    body = a_body()
    other = raw(a_body(model="claude-other"))
    after = ENDING_READ + 3

    async def scenario() -> tuple[Claim, list[Answered], list[int]]:
        claim = a_claim(Upstream(), budget=bound_of(body))
        pool = Recording()
        claim.proxy.checks = pool
        await ask(claim, raw(body))
        answered, checked = [], []
        for _ in range(after):
            answered.append(await ask(claim, other))
            checked.append(pool.submitted)
        pool.shutdown()
        return claim, answered, checked

    with caplog.at_level(logging.INFO, logger="runtime.worker"):
        claim, answered, checked = in_loop(scenario)
    late = after - ENDING_READ
    messages = [each.error["message"] for each in answered]
    assert all("a model other than the job's" in each for each in messages[:ENDING_READ])
    assert messages[ENDING_READ:] == [BUDGET_TEXT] * late
    assert all(each.status == 400 for each in answered)
    assert [each.read for each in answered] == [True] * ENDING_READ + [False] * late
    assert checked == [*range(2, ENDING_READ + 2)] + [ENDING_READ + 1] * late
    # The check's refusals log their line; the later ones none.
    assert len(refusal_lines(caplog)) == 1 + ENDING_READ
    assert claim.state.refusals == 1 + after


def test_calls_refused_at_the_early_checks_after_a_budget_refusal_are_not_among_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bad header, or a third call while IN_FLIGHT are in their check: unread, and the
    next calls still get their ENDING_READ reads."""
    release = threading.Event()
    real = model_proxy.check_body

    def held_check(raw: bytes, model: str) -> Any:
        release.wait(10)
        return real(raw, model)

    monkeypatch.setattr(model_proxy, "check_body", held_check)
    body = a_body()

    async def scenario() -> tuple[list[Answered], list[Answered], Answered]:
        claim = a_claim(Upstream(), budget=bound_of(body))
        claim.proxy.checks = pool = ThreadPoolExecutor(IN_FLIGHT)
        release.set()
        await ask(claim, raw(body))
        gate = [await ask(claim, raw(body), headers=((b"x-app", b"\x01"),)) for _ in range(3)]
        release.clear()
        asking = [asyncio.ensure_future(ask(claim, raw(body))) for _ in range(IN_FLIGHT)]
        await until(lambda: claim.state.in_flight == IN_FLIGHT)
        gate.append(await ask(claim, raw(body)))
        release.set()
        read = list(await asyncio.gather(*asking))
        read += [await ask(claim, raw(body)) for _ in range(ENDING_READ - IN_FLIGHT)]
        later = await ask(claim, raw(body))
        pool.shutdown()
        return gate, read, later

    gate, read, later = in_loop(scenario)
    assert [(each.status, each.read) for each in gate] == [(400, False)] * 3 + [(429, False)]
    assert [(each.status, each.read) for each in read] == [(400, True)] * ENDING_READ
    assert (later.status, later.error["message"], later.read) == (400, BUDGET_TEXT, False)


def test_a_halted_claim_past_the_next_calls_gets_its_halts_answer_not_the_budgets() -> None:
    body = a_body()

    async def scenario() -> Answered:
        claim = a_claim(Upstream(), budget=bound_of(body))
        claim.proxy.checks = pool = ThreadPoolExecutor(1)
        for _ in range(1 + ENDING_READ):
            await ask(claim, raw(body))
        claim.running.halt.set(HaltReason.DEADLINE)
        halted = await ask(claim, raw(body))
        pool.shutdown()
        return halted

    halted = in_loop(scenario)
    # Its claim is over: the body is not read.
    assert (halted.status, halted.error["message"], halted.read) == (400, DEADLINE_TEXT, False)


async def refusing_by_check(claim: Claim) -> None:
    await ask(claim, raw(a_body(model="claude-other")))


async def refusing_as_lost(claim: Claim) -> None:
    claim.running.lease.mark_lost()
    await ask(claim, raw(a_body()))


async def refusing_as_unreachable(claim: Claim) -> None:
    async def unreachable(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route", request=request)

    claim.upstream.answers = [unreachable]
    await ask(claim, raw(a_body()))


@pytest.mark.parametrize(
    ("refuse", "counted"),
    [(refusing_by_check, True), (refusing_as_lost, False), (refusing_as_unreachable, False)],
    ids=["check", "lease-lost", "unreachable"],
)
def test_the_refusal_lines_of_a_claim_stop_at_the_cap_counted_or_not(
    refuse: Callable[[Claim], Awaitable[None]],
    counted: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls = REFUSAL_CAP + 20

    async def scenario() -> tuple[Claim, list[tuple[Any, int]]]:
        claim = a_claim(Upstream())
        # Checks in a thread: a check process is forked anew for each check.
        claim.proxy.checks = pool = ThreadPoolExecutor(1)
        for _ in range(REFUSAL_CAP):
            await refuse(claim)
        await settle(claim)
        at_cap = unlogged_lines(caplog)
        for _ in range(calls - REFUSAL_CAP):
            await refuse(claim)
        await settle(claim)
        pool.shutdown()
        return claim, at_cap

    with caplog.at_level(logging.INFO, logger="runtime.worker"):
        claim, at_cap = in_loop(scenario)
    assert len(refusal_lines(caplog)) == REFUSAL_CAP
    # At the cap no line says so; past it, one line, once.
    assert at_cap == []
    assert unlogged_lines(caplog) == [(JOB, REFUSAL_CAP)]
    # A counted one at the cap ends the claim: those after it get 503, not counted.
    assert claim.state.refusals == (REFUSAL_CAP if counted else 0)


def test_the_lines_of_answers_withheld_after_their_200_stop_at_the_cap(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(model_proxy, "MAX_ANSWER", 100)
    calls = REFUSAL_CAP + 20

    async def scenario() -> list[int]:
        claim = a_claim(Upstream(), budget=10**9)
        claim.proxy.checks = pool = ThreadPoolExecutor(1)
        statuses = []
        for _ in range(calls):
            statuses.append((await ask(claim, raw(a_body(max_tokens=500)))).status)
        await settle(claim)
        pool.shutdown()
        return statuses

    with caplog.at_level(logging.INFO, logger="runtime.worker"):
        statuses = in_loop(scenario)
    assert statuses == [200] * calls
    assert refusal_lines(caplog) == [(JOB, 200, "api_error")] * REFUSAL_CAP
    assert unlogged_lines(caplog) == [(JOB, REFUSAL_CAP)]


def test_the_claim_is_ended_for_the_budget_before_the_refusal_is_sent() -> None:
    body = a_body()
    bound = bound_of(body)
    seen: list[str | None] = []

    async def scenario() -> None:
        claim = a_claim(Upstream(), budget=bound)
        real = claim.proxy

        async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            async def sending(message: dict[str, Any]) -> None:
                if message["type"] == "http.response.start":
                    seen.append(claim.state.budget_failure())
                await send(message)

            await real(scope, receive, sending)

        claim.proxy = app  # type: ignore[assignment]
        await ask(claim, raw(body))

    in_loop(scenario)
    (reason,) = seen
    assert reason is not None
    assert reason.startswith(BUDGET_FAILURE)


def test_the_output_limit_is_lowered_to_what_is_left() -> None:
    body = a_body()
    bound = bound_of(body)

    async def scenario() -> Claim:
        claim = a_claim(Upstream(), budget=bound + 1000, tokens_used=400)
        await ask(claim, raw(body))
        return claim

    claim = in_loop(scenario)
    (asked,) = claim.writer.of(StepKind.MODEL_REQUEST)
    assert (asked["max_tokens_asked"], asked["max_tokens"]) == (32000, 600)
    assert json.loads(claim.upstream.sent[0].content)["max_tokens"] == 600


def test_a_thinking_budget_not_below_the_lowered_limit_is_refused() -> None:
    body = a_body(thinking={"type": "enabled", "budget_tokens": 600})
    bound = bound_of(body)

    async def scenario() -> tuple[Answered, Claim]:
        claim = a_claim(Upstream(), budget=bound + 1000, tokens_used=400)
        return await ask(claim, raw(body)), claim

    answered, claim = in_loop(scenario)
    assert (answered.status, answered.error["message"]) == (400, BUDGET_TEXT)
    assert claim.state.budget_failure() == (
        f"{BUDGET_FAILURE}: 400 of {bound + 1000} tokens used, and its thinking budget of"
        " 600 is not below the 600 output tokens left"
    )


def test_a_thinking_budget_that_fits_once_a_call_in_flight_settles_waits_then_goes() -> None:
    """Lowered only by the first call's reservation: the second waits, the claim goes on."""
    first_body = a_body()
    second_body = a_body(thinking={"type": "enabled", "budget_tokens": 1000})
    budget = bound_of(first_body) + 32000 + bound_of(second_body) + 500
    gate = asyncio.Event()
    small = sse(a_message(input_tokens=50, output_tokens=10, cache_creation=0, cache_read=0))

    async def scenario() -> tuple[Claim, Answered, Answered]:
        claim = a_claim(Upstream(streamed(small, gate), streamed(small)), budget=budget)
        first = asyncio.ensure_future(ask(claim, raw(first_body)))
        await until(lambda: len(claim.upstream.sent) == 1)
        second = asyncio.ensure_future(ask(claim, raw(second_body)))
        await asyncio.sleep(0.2)
        # Beside the first, 500 output tokens are left: not above its thinking budget.
        assert not second.done()
        assert claim.state.budget_failure() is None
        gate.set()
        return claim, await first, await second

    claim, first, second = in_loop(scenario)
    assert (first.status, second.status) == (200, 200)
    assert claim.state.budget_failure() is None
    _, two = claim.writer.of(StepKind.MODEL_REQUEST)
    assert (two["tokens_used"], two["max_tokens"]) == (60, 32000)


def test_every_call_after_a_budget_refusal_is_refused_and_not_sent() -> None:
    """The claim is ending: a call that would fit is refused too, and counted."""
    thinking = a_body(thinking={"type": "enabled", "budget_tokens": 600})

    async def scenario() -> tuple[Claim, Answered, Answered]:
        claim = a_claim(Upstream(), budget=bound_of(thinking) + 1000, tokens_used=400)
        refused = await ask(claim, raw(thinking))
        later = await ask(claim, raw(a_body()))
        return claim, refused, later

    claim, refused, later = in_loop(scenario)
    assert (refused.status, later.status) == (400, 400)
    assert later.error == {"type": "invalid_request_error", "message": BUDGET_TEXT}
    assert claim.upstream.sent == []
    assert claim.writer.steps == []
    assert claim.state.refusals == 2


def test_cache_tokens_count_against_the_budget() -> None:
    data = sse(a_message(input_tokens=100, output_tokens=20, cache_creation=3000, cache_read=4000))

    async def scenario() -> Claim:
        claim = a_claim(Upstream(streamed(data), streamed(data)))
        await ask(claim, raw(a_body()))
        await ask(claim, raw(a_body()))
        return claim

    first, second = in_loop(scenario).writer.of(StepKind.MODEL_REQUEST)
    assert second["tokens_used"] == first["tokens_used"] + 7120


def test_earlier_claims_unanswered_calls_count_in_the_first_request() -> None:
    steps = [request(1, 500, 300)]

    async def scenario() -> Claim:
        claim = a_claim(Upstream(), tokens_used=1000, steps=steps)
        await ask(claim, raw(a_body()))
        return claim

    (asked,) = in_loop(scenario).writer.of(StepKind.MODEL_REQUEST)
    assert asked["tokens_used"] == 1000 + 800


def test_two_at_once_the_second_waits_for_the_first_and_then_goes() -> None:
    """The second fits only once the first's real usage replaces its reservation."""
    body = a_body(max_tokens=1_000_000)
    bound = bound_of(body)
    gate = asyncio.Event()
    small = sse(a_message(input_tokens=50, output_tokens=10, cache_creation=0, cache_read=0))

    async def scenario() -> tuple[Claim, Answered, Answered]:
        claim = a_claim(Upstream(streamed(small, gate), streamed(small)), budget=3 * bound)
        first = asyncio.ensure_future(ask(claim, raw(body)))
        await until(lambda: len(claim.upstream.sent) == 1)
        second = asyncio.ensure_future(ask(claim, raw(body)))
        await asyncio.sleep(0.2)
        # Waiting: no step, no call for it yet, and the claim is not ended.
        assert len(claim.writer.of(StepKind.MODEL_REQUEST)) == 1
        assert not second.done()
        assert claim.state.reserved == 3 * bound
        gate.set()
        return claim, await first, await second

    claim, first, second = in_loop(scenario)
    assert (first.status, second.status) == (200, 200)
    assert claim.state.failure() is None
    one, two = claim.writer.of(StepKind.MODEL_REQUEST)
    assert one["max_tokens"] == 2 * bound
    assert (two["tokens_used"], two["reserved"]) == (60, 0)
    assert two["max_tokens"] == 2 * bound - 60
    assert [step.kind for step in claim.writer.steps] == [
        StepKind.MODEL_REQUEST,
        StepKind.MODEL_RESPONSE,
        StepKind.MODEL_REQUEST,
        StepKind.MODEL_RESPONSE,
    ]


def test_a_call_whose_response_step_fails_keeps_its_reservation_and_ends_the_claim() -> None:
    body = a_body(max_tokens=500)

    async def scenario() -> tuple[Claim, Answered, Answered]:
        claim = a_claim(Upstream())
        claim.writer.fail[StepKind.MODEL_RESPONSE] = [StoreUnreachable("the store went away")]
        first = await ask(claim, raw(body))
        await settle(claim)
        return claim, first, await ask(claim, raw(body))

    claim, first, second = in_loop(scenario)
    # The answer is not released: the stream ends with an error event.
    assert first.status == 200
    assert b"event: error" in first.body
    assert b"Done." not in first.body
    assert isinstance(claim.state.failure(), StoreUnreachable)
    assert claim.state.used() == bound_of(body) + 500
    assert (second.status, second.read, len(claim.upstream.sent)) == (503, False, 1)


def test_a_response_step_refused_for_good_ends_the_claim_with_the_responses_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store's writer, refused the step: the claim's failure carries what it would have
    counted, for the write that fails the job."""

    class Refused(Exception):
        sqlstate = "54000"

    async def append_step(
        engine: Any,
        *,
        job_id: uuid.UUID,
        lease_epoch: int,
        seq: int,
        kind: StepKind,
        payload: dict[str, Any],
        tokens: int,
    ) -> Step:
        if kind is StepKind.MODEL_RESPONSE:
            raise DBAPIError("INSERT INTO steps", None, Refused())
        return Step(job_id, seq, kind, payload, lease_epoch, NOW)

    monkeypatch.setattr(held, "append_step", append_step)

    async def scenario() -> Claim:
        claim = a_claim(
            Upstream(),
            make_writer=lambda lease: StepWriter(None, lease, last_seq=0),  # type: ignore[arg-type]
        )
        await ask(claim, raw(a_body()))
        await settle(claim)
        return claim

    claim = in_loop(scenario)
    failure = claim.state.failure()
    assert isinstance(failure, JobFailed)
    assert str(failure) == "the database refused a write: DBAPIError (Refused), SQLSTATE 54000"
    # Input, output and both cache counts of the default answer.
    assert failure.tokens == 100 + 20 + 30 + 40


def test_a_reservation_is_released_by_its_call_when_the_client_closes_right_after_it() -> None:
    """The client goes away in the same turn as the reservation: the call's task holds it,
    and releases it at its end; a call waiting for room then goes on."""
    body = a_body(max_tokens=1_000_000)
    bound = bound_of(body)
    small = sse(a_message(input_tokens=50, output_tokens=10, cache_creation=0, cache_read=0))
    gate = asyncio.Event()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(streamed(small, gate), streamed(small)), budget=3 * bound)
        state = claim.state
        gone = asyncio.Event()
        reserve = state.reserve

        def reserve_and_close(call: Any, tokens: int) -> None:
            reserve(call, tokens)
            gone.set()

        state.reserve = reserve_and_close  # type: ignore[method-assign]
        first = await ask(claim, raw(body), gone=gone)
        # The client is gone, the call goes on upstream.
        assert first.status == 0
        await until(lambda: len(claim.upstream.sent) == 1)
        state.reserve = reserve  # type: ignore[method-assign]
        second = asyncio.ensure_future(ask(claim, raw(body)))
        await asyncio.sleep(0.1)
        assert not second.done()
        gate.set()
        answered = await second
        await settle(claim)
        assert state.reserved == 0
        return claim, answered

    claim, second = in_loop(scenario)
    assert second.status == 200
    assert len(claim.writer.of(StepKind.MODEL_RESPONSE)) == 2


def test_a_full_claim_gets_429_with_a_retry_after() -> None:
    gate = asyncio.Event()

    async def scenario() -> Answered:
        claim = a_claim(
            Upstream(streamed(sse(a_message()), gate), streamed(sse(a_message()), gate))
        )
        held = [asyncio.ensure_future(ask(claim, raw(a_body(max_tokens=10)))) for _ in range(2)]
        await until(lambda: len(claim.upstream.sent) == 2)
        third = await ask(claim, raw(a_body()))
        gate.set()
        await asyncio.gather(*held)
        return third

    answered = in_loop(scenario)
    assert answered.status == 429
    assert answered.headers["retry-after"] == "1"
    assert not answered.read


# Refusals of a claim that has ended


@pytest.mark.parametrize(
    ("reason", "text"), [(HaltReason.DEADLINE, DEADLINE_TEXT), (HaltReason.CANCELLED, CANCEL_TEXT)]
)
def test_a_halted_claims_call_is_refused_and_not_sent(reason: HaltReason, text: str) -> None:
    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        claim.running.halt.set(reason)
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert (answered.status, answered.error["message"]) == (400, text)
    assert not any(word in text for word in RETRY_WORDS)
    assert claim.upstream.sent == []
    assert claim.writer.steps == []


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


ENDS = [("lost", 401), ("deadline", 400), ("stop", 503), ("failed", 503)]
CUTS = [*ENDS, ("closed", 503)]


@pytest.mark.parametrize(("how", "status"), [*CUTS, ("expired", 401), ("cancelled", 400)])
def test_a_claim_that_ends_cuts_the_wait_for_a_body(how: str, status: int) -> None:
    """Refused at the claim's end, not at READ_SECONDS, with the slot free and no task left."""

    async def scenario() -> tuple[Claim, Answered, int, int]:
        claim = a_claim(Upstream())
        if how == "expired":
            # A lease of 50 ms that no renewal moves.
            now = asyncio.get_running_loop().time
            short = Lease(JOB, 3, timedelta(seconds=0.05), claimed_at=now(), clock=now)
            claim.state.running = replace(claim.running, lease=short)
        before = len(asyncio.all_tasks())
        # The first piece arrives, the rest never does.
        asking = asyncio.ensure_future(ask(claim, b"{", more=True))
        await until(lambda: claim.state.in_flight == 1)
        if how != "expired":
            end(claim, how)
        answered = await asyncio.wait_for(asking, model_proxy.READ_SECONDS / 3)
        return claim, answered, claim.state.in_flight, len(asyncio.all_tasks()) - before

    claim, answered, in_flight, tasks = in_loop(scenario)
    assert (answered.status, in_flight, tasks) == (status, 0, 0)
    assert (claim.upstream.sent, claim.writer.steps) == ([], [])


@pytest.mark.parametrize(("how", "status"), CUTS)
def test_a_claim_that_ends_cuts_the_wait_for_a_check(
    how: str, status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refused at the claim's end. The check that runs keeps the slot until it ends."""
    release, running = threading.Event(), threading.Event()
    real = model_proxy.check_body

    def slow(raw: bytes, model: str) -> Any:
        running.set()
        release.wait(30)
        return real(raw, model)

    monkeypatch.setattr(model_proxy, "check_body", slow)

    async def scenario() -> tuple[Claim, Answered, int]:
        claim = a_claim(Upstream())
        claim.proxy.checks = ThreadPoolExecutor(1)
        asking = asyncio.ensure_future(ask(claim, raw(a_body())))
        await until(running.is_set)
        end(claim, how)
        try:
            answered = await asyncio.wait_for(asking, 10)
            held = claim.state.in_flight
        finally:
            release.set()
        await until(lambda: claim.state.in_flight == 0)
        return claim, answered, held

    claim, answered, held = in_loop(scenario)
    assert (answered.status, held) == (status, 1)
    assert (claim.upstream.sent, claim.writer.steps) == ([], [])


def test_a_body_that_arrives_as_the_claim_ends_is_not_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real, checked = model_proxy._read_body, threading.Event()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        claim.proxy.checks = ThreadPoolExecutor(1)

        async def read(*args: Any) -> bytes:
            body = await real(*args)
            claim.running.halt.set(HaltReason.DEADLINE)
            return body

        monkeypatch.setattr(model_proxy, "_read_body", read)
        monkeypatch.setattr(model_proxy, "check_body", lambda *_: checked.set())
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert (answered.status, answered.error["message"]) == (400, DEADLINE_TEXT)
    assert (answered.read, checked.is_set(), claim.state.in_flight) == (True, False, 0)


@pytest.mark.parametrize(("how", "status"), ENDS)
def test_a_claim_that_ends_as_a_body_is_handed_to_its_process_checks_nothing(
    how: str, status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The end comes after the call's last step and before the one that starts the check."""
    real, pool = model_proxy._while_held, Recording()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        claim.proxy.checks = pool

        async def handed(state: ClaimState, work: Coroutine[Any, Any, Any]) -> Any:
            if getattr(work, "__name__", "") == "_check":
                # Before the first step of any task made after this.
                asyncio.get_running_loop().call_soon(end, claim, how)
            return await real(state, work)

        monkeypatch.setattr(model_proxy, "_while_held", handed)
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert (answered.status, pool.submitted, claim.state.in_flight) == (status, 0, 0)
    assert (claim.upstream.sent, claim.writer.steps) == ([], [])


@pytest.mark.parametrize(("how", "status"), CUTS)
def test_a_claim_that_ends_cuts_the_wait_for_a_digest(
    how: str, status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refused at the claim's end, with no step and nothing left reserved."""
    release, running = threading.Event(), threading.Event()

    def slow(data: bytes) -> Any:
        running.set()
        release.wait(30)
        return hashlib.sha256(data)

    monkeypatch.setattr(model_proxy, "hashlib", SimpleNamespace(sha256=slow))

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        asking = asyncio.ensure_future(ask(claim, raw(a_body())))
        await until(running.is_set)
        end(claim, how)
        try:
            # Under the 10 s a closing claim gives its calls.
            answered = await asyncio.wait_for(asking, 5)
        finally:
            release.set()
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert (answered.status, claim.state.in_flight, claim.state.reserved) == (status, 0, 0)
    assert (claim.upstream.sent, claim.writer.steps) == ([], [])


@pytest.mark.parametrize(("how", "status"), [*ENDS, ("budget", 400)])
def test_a_digest_that_is_done_as_the_claim_ends_writes_no_step(
    how: str, status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = asyncio.to_thread

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())

        async def to_thread(work: Callable[..., Any], *args: Any) -> Any:
            done = await real(work, *args)
            end(claim, how)
            return done

        monkeypatch.setattr(asyncio, "to_thread", to_thread)
        answered = await ask(claim, raw(a_body()))
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert (answered.status, claim.state.in_flight, claim.state.reserved) == (status, 0, 0)
    assert (claim.upstream.sent, claim.writer.steps, claim.state.used()) == ([], [], 0)


def test_a_stop_after_the_budget_refusal_reads_no_further_call() -> None:
    """The budget still decides the job's end and the text."""
    body = raw(a_body())

    async def scenario() -> tuple[Claim, list[Answered]]:
        claim = a_claim(Upstream(), budget=1)
        refused = await ask(claim, body)
        diagnosed = await ask(claim, body)
        claim.running.stop.set()
        return claim, [refused, diagnosed, await ask(claim, body)]

    claim, answered = in_loop(scenario)
    assert [(each.status, each.error["message"]) for each in answered] == [(400, BUDGET_TEXT)] * 3
    assert [each.read for each in answered] == [True, True, False]
    assert claim.state.budget_failure() is not None
    assert (claim.state.in_flight, claim.writer.steps) == (0, [])


@pytest.mark.parametrize(
    ("how", "status"), [("deadline", 400), ("stop", 503), ("failed", 503), ("budget", 400)]
)
def test_a_request_whose_turn_comes_after_the_claims_end_is_not_written(
    how: str, status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store's writer: the second call's request waits for the first one's."""
    written: list[dict[str, Any]] = []

    class Asked(StepWriter):
        appends = 0

        async def append(self, *args: Any, **kwargs: Any) -> Step:
            self.appends += 1
            return await super().append(*args, **kwargs)

    async def scenario() -> tuple[Claim, list[Answered]]:
        commit = asyncio.Event()

        async def append_step(engine: Any, **step: Any) -> Step:
            await commit.wait()
            written.append({"kind": step["kind"], **step["payload"]})
            return Step(JOB, step["seq"], step["kind"], step["payload"], 3, NOW)

        monkeypatch.setattr(held, "append_step", append_step)
        claim = a_claim(
            Upstream(),
            make_writer=lambda lease: Asked(None, lease, last_seq=0),  # type: ignore[arg-type]
        )
        writer: Any = claim.writer
        asking = [asyncio.ensure_future(ask(claim, raw(a_body()))) for _ in range(2)]
        await until(lambda: writer.appends == 2)
        end(claim, how)
        commit.set()
        answered = [await each for each in asking]
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert [each.status for each in answered] == [status, status]
    assert (claim.upstream.sent, claim.state.in_flight, claim.state.reserved) == ([], 0, 0)
    assert claim.state.used() == 0
    # The first was under way: it commits, and is answered as not sent.
    request, response = written
    assert (request["kind"], response["kind"]) == (StepKind.MODEL_REQUEST, StepKind.MODEL_RESPONSE)
    assert (response["error_type"], response["tokens"]) == ("not_sent", 0)


@pytest.mark.parametrize("error", [CheckViolationError("refused"), OSError("no route")])
def test_a_request_behind_the_write_that_fails_the_claim_is_not_written(
    error: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store's writer: the next step has its turn as soon as the failed one gives it up."""
    begun: list[StepKind] = []

    async def scenario() -> tuple[Claim, list[Answered]]:
        answers = asyncio.Event()

        async def append_step(engine: Any, **step: Any) -> Step:
            begun.append(step["kind"])
            await answers.wait()
            if len(begun) == 1:
                raise error
            return Step(JOB, step["seq"], step["kind"], step["payload"], 3, NOW)

        monkeypatch.setattr(held, "append_step", append_step)
        claim = a_claim(
            Upstream(),
            make_writer=lambda lease: StepWriter(None, lease, last_seq=0),  # type: ignore[arg-type]
        )
        writer: Any = claim.writer
        asking = [asyncio.ensure_future(ask(claim, raw(a_body()))) for _ in range(2)]
        await until(lambda: bool(writer._lock._waiters))
        answers.set()
        answered = [await each for each in asking]
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert begun == [StepKind.MODEL_REQUEST]
    assert ([each.status for each in answered], claim.upstream.sent) == ([503, 503], [])
    assert isinstance(claim.state.failure(), JobFailed | StoreUnreachable)


@pytest.mark.parametrize(("how", "status"), [*ENDS[1:], ("budget", 400)])
def test_a_claim_that_ends_as_a_call_is_handed_over_sends_nothing(how: str, status: int) -> None:
    """The end comes after the call's task went on and before the step that sends."""

    async def scenario() -> tuple[Claim, Answered]:
        loop = asyncio.get_running_loop()

        def crash() -> None:
            # Before the first step of any task made after this.
            loop.call_soon(end, claim, how)

        claim = a_claim(Upstream(), failpoints=Failpoints("after_model_request", crash=crash))
        commit = claim.writer.hold[StepKind.MODEL_RESPONSE] = asyncio.Event()
        asking = asyncio.ensure_future(ask(claim, raw(a_body())))
        await until(lambda: StepKind.MODEL_RESPONSE in claim.writer.begun)
        # The record is still being written as the claim's end is seen.
        await asyncio.sleep(0.02)
        commit.set()
        answered = await asking
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert (answered.status, claim.upstream.sent) == (status, [])
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert (recorded["error_type"], recorded["tokens"]) == ("not_sent", 0)
    left = (claim.state.in_flight, claim.state.reserved, claim.state.unrecorded)
    assert left == (0, 0, 0)


def test_a_lease_lost_as_a_call_is_handed_over_sends_and_writes_nothing() -> None:
    """Another worker may hold the job: its claim counts the request as unanswered."""

    async def scenario() -> tuple[Claim, Answered]:
        loop = asyncio.get_running_loop()

        def crash() -> None:
            # Before the first step of any task made after this.
            loop.call_soon(claim.running.lease.mark_lost)

        claim = a_claim(Upstream(), failpoints=Failpoints("after_model_request", crash=crash))
        answered = await ask(claim, raw(a_body()))
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert (answered.status, claim.upstream.sent) == (401, [])
    assert claim.writer.begun == [StepKind.MODEL_REQUEST]
    assert isinstance(claim.state.failure(), LeaseLost)


@pytest.mark.parametrize("how", ["deadline", "stop"])
def test_a_failed_record_of_a_call_that_was_not_sent_ends_the_claim_uncharged(how: str) -> None:
    """The record outlasts the watch for the claim's end. Its failure is the claim's, no cut."""

    async def scenario() -> Claim:
        points = Failpoints("after_model_request", crash=lambda: end(claim, how))
        claim = a_claim(Upstream(), failpoints=points)
        commit = claim.writer.hold[StepKind.MODEL_RESPONSE] = asyncio.Event()
        claim.writer.fail[StepKind.MODEL_RESPONSE] = [StoreUnreachable("no answer")]
        asking = asyncio.ensure_future(ask(claim, raw(a_body())))
        await until(lambda: StepKind.MODEL_RESPONSE in claim.writer.begun)
        await asyncio.sleep(0.02)
        commit.set()
        await asking
        await settle(claim)
        return claim

    claim = in_loop(scenario)
    assert claim.upstream.sent == []
    # Not written once more as a cut call, which would count the reservation.
    assert claim.writer.begun == [StepKind.MODEL_REQUEST, StepKind.MODEL_RESPONSE]
    assert isinstance(claim.state.failure(), StoreUnreachable)
    assert (claim.state.reserved, claim.state.used()) == (0, 0)


@pytest.mark.parametrize("cancels", [0, 1, 2])
def test_a_request_written_after_the_closes_time_is_recorded_as_not_sent(cancels: int) -> None:
    """The close gives the call up while its `model_request` is still being written. The run
    can be cancelled then, too, and more than once: the close still waits for the record."""

    async def scenario() -> Claim:
        claim = a_claim(Upstream())
        commit = claim.writer.hold[StepKind.MODEL_REQUEST] = asyncio.Event()
        asking = asyncio.ensure_future(ask(claim, raw(a_body())))
        await until(lambda: StepKind.MODEL_REQUEST in claim.writer.begun)
        closing = asyncio.ensure_future(claim.state.close(within=0.05))
        await asyncio.sleep(0.15)
        for _ in range(cancels):
            closing.cancel()
            await asyncio.sleep(0.01)
        ended_early = closing.done()
        commit.set()
        await asyncio.gather(closing, return_exceptions=True)
        await asking
        assert (ended_early, closing.cancelled()) == (False, cancels > 0)
        return claim

    claim = in_loop(scenario)
    assert claim.upstream.sent == []
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert (recorded.get("error_type"), recorded["tokens"]) == ("not_sent", 0)
    assert claim.writer.tokens_added == 0


@pytest.mark.parametrize("by_the_cap", [False, True])
def test_a_claim_that_a_call_failed_takes_no_new_call(by_the_cap: bool) -> None:
    """The run ends such a claim, which takes until its container is gone."""

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        if by_the_cap:
            for _ in range(REFUSAL_CAP):
                claim.state.refused()
        else:
            end(claim, "failed")
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert (answered.status, answered.read) == (503, False)
    assert answered.error["message"] == "the worker is ending the claim"
    assert claim.state.refusals == (REFUSAL_CAP if by_the_cap else 0)
    assert (claim.upstream.sent, claim.writer.steps) == ([], [])


@pytest.mark.parametrize(("how", "status"), CUTS)
def test_a_claim_that_ends_cuts_the_wait_for_room_in_the_budget(how: str, status: int) -> None:
    """A failed call or the container's end leaves the call upstream its time."""
    gate = asyncio.Event()
    body = raw(a_body(max_tokens=100))

    async def scenario() -> tuple[Claim, Answered, Answered]:
        budget = bound_of(a_body(max_tokens=100)) + 150
        claim = a_claim(Upstream(streamed(sse(a_message()), gate)), budget=budget)
        first = asyncio.ensure_future(ask(claim, body))
        await until(lambda: len(claim.upstream.sent) == 1)
        waits, waiting = claim.state.settled, asyncio.Event()

        async def settled() -> None:
            waiting.set()
            await waits()

        claim.state.settled = settled  # type: ignore[method-assign]
        second = asyncio.ensure_future(ask(claim, body))
        await waiting.wait()
        await asyncio.sleep(0.02)
        end(claim, how)
        refused = await asyncio.wait_for(second, 5)
        gate.set()
        return claim, await first, refused

    claim, first, refused = in_loop(scenario)
    assert (refused.status, len(claim.upstream.sent)) == (status, 1)
    # A halt, a stop or a lost lease cuts the call upstream. The last writes nothing.
    whole = how in ("failed", "closed")
    assert first.body.startswith(b"event: error\n") == (not whole)
    recorded = [each["cut"] for each in claim.writer.of(StepKind.MODEL_RESPONSE)]
    assert recorded == ([] if how == "lost" else [not whole])


def watch_that_fails(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """The claim's watch of its lease fails once the event is set."""
    now = asyncio.Event()

    async def wait_lost(self: Lease) -> None:
        await now.wait()
        raise RuntimeError("no timer")

    monkeypatch.setattr(Lease, "wait_lost", wait_lost)
    return now


@pytest.mark.parametrize("beside", ["nothing", "a stop", "a cancel"])
def test_a_watch_that_fails_while_a_call_waits_ends_the_claim_with_its_error(
    beside: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever else happens in the same turn. After a cancel nobody waits for the watch."""

    async def scenario() -> tuple[Claim, Answered | None]:
        fails = watch_that_fails(monkeypatch)
        claim = a_claim(Upstream())
        asking = asyncio.ensure_future(ask(claim, b"{", more=True))
        await until(lambda: claim.state.in_flight == 1)
        fails.set()
        if beside == "a stop":
            end(claim, "stop")
        if beside == "a cancel":
            # The watch fails in the loop's next turn, the call hears of the cancel in it.
            await asyncio.sleep(0)
            asking.cancel()
        (answered,) = await asyncio.gather(asking, return_exceptions=True)
        return claim, answered if isinstance(answered, Answered) else None

    claim, answered = in_loop(scenario)
    assert str(claim.state.failure()) == "no timer"
    assert (claim.state.in_flight, claim.upstream.sent, claim.writer.steps) == (0, [], [])
    assert (answered and answered.status) == (None if beside == "a cancel" else 503)


def test_a_watch_that_fails_while_a_call_is_upstream_ends_the_claim_with_its_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The call is cut and charged at once, without the time that it has after another
    failure: the watch would not cut it any more. The run gets the error."""

    async def scenario() -> tuple[Claim, Answered]:
        fails = watch_that_fails(monkeypatch)
        claim = a_claim(Upstream(streamed(sse(a_message()), asyncio.Event())))
        sent: list[dict[str, Any]] = []
        asking = asyncio.ensure_future(ask(claim, raw(a_body(max_tokens=100)), sent=sent))
        # The provider's 200 is passed on, and its stream never ends.
        await until(lambda: bool(sent))
        fails.set()
        async with asyncio.timeout(model_proxy.END_WAIT_SECONDS / 2):
            answered = await asking
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert str(claim.state.failure()) == "no timer"
    assert (answered.status, answered.body.startswith(b"event: error\n")) == (200, True)
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert (recorded["cut"], recorded["tokens"]) == (True, bound_of(a_body()) + 100)
    assert claim.state.in_flight == 0


def test_the_error_of_a_failed_watch_is_kept_without_what_its_frames_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Local:
        pass

    held: list[weakref.ref[Local]] = []

    async def wait_lost(self: Lease) -> None:
        local = Local()
        held.append(weakref.ref(local))
        raise RuntimeError("no timer")

    async def scenario() -> tuple[Claim, bool]:
        claim = a_claim(Upstream())
        await claim.state.until_cut()
        return claim, held[0]() is None

    monkeypatch.setattr(Lease, "wait_lost", wait_lost)
    claim, freed = in_loop(scenario)
    assert (str(claim.state.failure()), freed) == ("no timer", True)


@pytest.mark.parametrize("refused", [False, True], ids=["answered", "refused"])
def test_a_watch_that_fails_as_a_call_ends_ends_the_claim_with_its_error(
    refused: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer is recorded once, whichever of the two comes first. The client gets it when
    the call ends before the failed watch cuts it, else the error event. A call that ended
    first is never cut."""
    ends = "refused" if refused else "answered"
    unreleased = (
        b'event: error\ndata: {"type": "error", "error": {"type": "api_error",'
        b' "message": "the answer could not be recorded"}}\n\n'
    )
    exchange = ModelProxy._exchange

    async def scenario(turns: int) -> tuple[Claim, Answered, list[str]]:
        """The watch fails `turns` turns after the record is committed, or before, if negative."""
        order: list[str] = []
        fails, commits = asyncio.Event(), asyncio.Event()

        async def noted(self: ModelProxy, *args: Any) -> None:
            try:
                await exchange(self, *args)
            except asyncio.CancelledError:
                order.append("cut")
                raise
            except Refused:
                order.append("refused")
                raise
            order.append("answered")

        async def wait_lost(self: Lease) -> None:
            await fails.wait()
            order.append("watch")
            raise RuntimeError("no timer")

        monkeypatch.setattr(ModelProxy, "_exchange", noted)
        monkeypatch.setattr(Lease, "wait_lost", wait_lost)
        claim = a_claim(Upstream(streamed(BEFORE_DELTA)) if refused else Upstream())
        claim.writer.hold[StepKind.MODEL_RESPONSE] = commits
        asking = asyncio.ensure_future(ask(claim, raw(a_body())))
        await until(lambda: StepKind.MODEL_RESPONSE in claim.writer.begun)
        if refused:
            # A broken answer whose claim is over by now.
            end(claim, "budget")
        first, second = (fails, commits) if turns < 0 else (commits, fails)
        first.set()
        for _ in range(abs(turns)):
            await asyncio.sleep(0)
        second.set()
        answered = await asking
        await settle(claim)
        return claim, answered, order

    orders = set()
    for turns in range(-8, 8):
        claim, answered, order = in_loop(partial(scenario, turns))
        orders.add(tuple(order))
        (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
        assert (answered.status, recorded.get("withheld", False)) == (200, refused), turns
        expected = sse(a_message()) if "answered" in order else unreleased
        assert (turns, order, answered.body) == (turns, order, expected)
        assert str(claim.state.failure()) == ("no timer" if "watch" in order else "None"), turns
    assert orders == {(ends,), (ends, "watch"), ("watch", ends), ("watch", "cut")}


def test_a_lost_lease_gets_401() -> None:
    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        claim.running.lease.mark_lost()
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert answered.status == 401
    assert not answered.read
    assert claim.upstream.sent == []


def test_a_refused_request_step_gets_401_and_no_call_and_ends_the_claim() -> None:
    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        claim.writer.fail[StepKind.MODEL_REQUEST] = [LeaseLost(JOB, 3)]
        answered = await ask(claim, raw(a_body()))
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    assert answered.status == 401
    assert claim.upstream.sent == []
    assert isinstance(claim.state.failure(), LeaseLost)


def test_a_body_over_32_mib_is_refused_by_its_length(caplog: pytest.LogCaptureFixture) -> None:
    async def scenario() -> Answered:
        claim = a_claim(Upstream())
        length = (b"content-length", str(32 * 1024 * 1024 + 1).encode())
        return await ask(claim, b"", headers=(length,))

    with caplog.at_level(logging.INFO, logger="runtime.worker"):
        answered = in_loop(scenario)
    assert answered.status == 413
    assert not answered.read
    assert refusal_lines(caplog) == [(JOB, 413, "request_too_large")]


def test_a_length_of_4301_digits_is_refused_without_reading_the_body() -> None:
    async def scenario() -> Answered:
        claim = a_claim(Upstream())
        return await ask(claim, b"", headers=((b"content-length", b"9" * 4301),))

    answered = in_loop(scenario)
    assert answered.status == 413
    assert not answered.read


@pytest.mark.parametrize("length", ["\N{SUPERSCRIPT TWO}", "0" * 4301 + "5"])
def test_a_length_that_is_not_ascii_digits_or_is_zeros_first_is_read(length: str) -> None:
    """`²` is a digit to `str.isdigit` and not to `int()`: the body is counted instead.

    The proxy answers 400 to such a header byte before it reads a body, so
    the reader is called on its own here.
    """

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"x" * 5, "more_body": False}

    body = asyncio.run(model_proxy._read_body(receive, {"content-length": length}, limit=5))
    assert body == b"x" * 5


def read_with_length(length: str, body: bytes, limit: int = 10) -> tuple[bytes | int, int]:
    """`_read_body` on its own: the body it returns or the status it refuses with, and the reads."""
    reads = 0

    async def receive() -> dict[str, Any]:
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": body, "more_body": False}

    try:
        found = asyncio.run(
            model_proxy._read_body(receive, {"content-length": length}, limit=limit)
        )
    except model_proxy.Refused as refused:
        return refused.status, reads
    return found, reads


@pytest.mark.parametrize(
    ("length", "body"),
    [("10", b"x" * 10), ("0000000010", b"x" * 10), ("0", b""), ("0000", b"")],
    ids=["at the limit", "zeros then the limit", "zero", "zeros"],
)
def test_a_length_at_or_under_the_limit_is_read(length: str, body: bytes) -> None:
    assert read_with_length(length, body) == (body, 1)


@pytest.mark.parametrize(
    "length",
    ["11", "100", "0" * 4301 + "11"],
    ids=["one over", "one digit more", "zeros then over"],
)
def test_a_length_over_the_limit_is_refused_before_a_read(length: str) -> None:
    assert read_with_length(length, b"x" * 11) == (413, 0)


def test_a_body_that_takes_too_long_gets_408(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(model_proxy, "READ_SECONDS", 0.1)

    async def scenario() -> Answered:
        claim = a_claim(Upstream())
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            await asyncio.Event().wait()
            return {}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/v1/messages",
            "query_string": b"",
            "headers": [(b"x-api-key", claim.state.token.encode())],
        }
        await claim.proxy(scope, receive, send)
        return Answered(sent[0]["status"], {}, sent[1]["body"])

    with caplog.at_level(logging.INFO, logger="runtime.worker"):
        answered = in_loop(scenario)
    assert answered.status == 408
    assert refusal_lines(caplog) == [(JOB, 408, "timeout_error")]


# The content allowlist (pass line)

SERVER_TOOL = [{"type": "web_search_20250305", "name": "web_search"}]
TWICE = (
    b'{"model": "claude-code-test", "model": "claude-code-test", "stream": true, "messages": []}'
)


@pytest.mark.parametrize(
    "body",
    [raw(with_block(URL_IMAGE)), raw(with_block(DOCUMENT)), raw(a_body(tools=SERVER_TOOL)), TWICE],
    ids=["url image", "document", "server tool", "model twice"],
)
def test_a_body_outside_the_allowlist_gets_400_and_no_step_and_no_call(body: bytes) -> None:
    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        return claim, await ask(claim, body)

    claim, answered = in_loop(scenario)
    assert answered.status == 400
    assert claim.writer.steps == []
    assert claim.upstream.sent == []
    assert claim.state.refusals == 1


@pytest.mark.parametrize(
    "key", ["compaction", "speed", "service_tier", "inference_geo", "mcp_servers", "container"]
)
def test_a_body_key_outside_the_allowlist_gets_400_and_no_step_and_no_call(key: str) -> None:
    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        return claim, await ask(claim, raw(a_body(**{key: "x"})))

    claim, answered = in_loop(scenario)
    assert claim.upstream.sent == []
    assert answered.status == 400
    assert key in answered.error["message"]
    assert claim.writer.steps == []
    assert claim.state.refusals == 1


@pytest.mark.parametrize(
    "management",
    [
        {"edits": [{"type": "compact_20260112"}]},
        {"edits": [{"type": "clear_thinking_20251015"}, {"type": "compact_20260112"}]},
        {"edits": [{"keep": "all"}]},
        {"edits": ["clear_thinking_20251015"]},
        {"edits": {"type": "clear_thinking_20251015"}},
        {"edits": [], "compaction": True},
        "clear",
        None,
    ],
)
def test_context_management_other_than_clearing_edits_gets_400_and_no_call(
    management: Any,
) -> None:
    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        return claim, await ask(claim, raw(a_body(context_management=management)))

    claim, answered = in_loop(scenario)
    assert claim.upstream.sent == []
    assert answered.status == 400
    assert "context management" in answered.error["message"]
    assert claim.state.refusals == 1


def test_a_clearing_context_edit_goes_upstream() -> None:
    management = {"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]}

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        return claim, await ask(claim, raw(a_body(context_management=management)))

    claim, answered = in_loop(scenario)
    assert answered.status == 200
    (sent,) = claim.upstream.sent
    assert json.loads(sent.content)["context_management"] == management


@pytest.mark.parametrize("literal", [b"1e999", b"-1e999", b"1" * 101, b"0." + b"1" * 99])
def test_a_number_out_of_range_or_too_long_gets_400(literal: bytes) -> None:
    body = raw(a_body(temperature=0.5)).replace(b'"temperature": 0.5', b'"temperature": ' + literal)

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        return claim, await ask(claim, body)

    claim, answered = in_loop(scenario)
    assert claim.upstream.sent == []
    assert answered.status == 400
    assert claim.state.refusals == 1


def test_a_number_of_100_characters_is_read() -> None:
    body = raw(a_body(temperature=0.5)).replace(
        b'"temperature": 0.5', b'"temperature": 0.' + b"1" * 98
    )
    assert check_body(body, MODEL).max_tokens == 32000


def nested(depth: int) -> dict[str, Any]:
    """A body whose deepest object is `depth` deep: the body, `messages`, a message,
    its content, a `tool_use` block and its input make 6."""
    value: dict[str, Any] = {"a": "ok"}
    for _ in range(depth - 6):
        value = {"a": value}
    block = {"type": "tool_use", "id": "t", "name": "Bash", "input": value}
    return a_body(messages=[{"role": "assistant", "content": [block]}])


@pytest.mark.parametrize("depth", [33, 3000])
def test_a_body_nested_more_than_32_deep_gets_400_counted(depth: int) -> None:
    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        return claim, await ask(claim, raw(nested(depth)))

    claim, answered = in_loop(scenario)
    assert answered.status == 400
    assert answered.error["message"] == "the request body nests more than 32 deep"
    assert claim.upstream.sent == []
    assert claim.state.refusals == 1


def test_a_body_nested_32_deep_is_read() -> None:
    assert check_body(raw(nested(32)), MODEL).max_tokens == 32000


def test_tool_results_nest_within_the_same_depth() -> None:
    # A message's content, then a list and a block per level: 15 levels end 33 deep.
    content: Any = "ok"
    for _ in range(15):
        content = [{"type": "tool_result", "tool_use_id": "t", "content": content}]
    body = a_body(messages=[{"role": "user", "content": content}])
    with pytest.raises(Refused, match="nests more than 32 deep"):
        check_body(raw(body), MODEL)


def test_empty_strings_count_at_least_their_bytes() -> None:
    """400,000 empty strings in a tool's input: 1.6 MB of JSON, no text."""
    block = {"type": "tool_use", "id": "t", "name": "Bash", "input": {"a": [""] * 400_000}}
    body = raw(a_body(messages=[{"role": "assistant", "content": [block]}]))
    assert check_body(body, MODEL).bound >= len(body)


# The refusal cap (pass line)


def test_the_hundredth_counted_refusal_ends_the_claim_and_429_and_5xx_do_not_count() -> None:
    async def scenario() -> tuple[Claim, list[BaseException | None]]:
        upstream = Upstream()
        claim = a_claim(upstream)
        # Checks in a thread: a check process is forked anew for each check.
        claim.proxy.checks = pool = ThreadPoolExecutor(1)
        seen: list[BaseException | None] = []
        # The proxy's own refusals.
        for _ in range(REFUSAL_CAP - 2):
            await ask(claim, raw(a_body(model="claude-other")))
        upstream.answers = (
            [status(429, "rate_limit_error")] * 20
            + [status(529, "overloaded_error")] * 20
            + [status(503, "api_error")] * 20
        )
        for _ in range(60):
            await ask(claim, raw(a_body()))
        seen.append(claim.state.failure())
        # An upstream 4xx other than 429 counts.
        upstream.answers = [status(400, "invalid_request_error")]
        await ask(claim, raw(a_body()))
        seen.append(claim.state.failure())
        await ask(claim, raw(a_body(model="claude-other")))
        seen.append(claim.state.failure())
        pool.shutdown()
        return claim, seen

    claim, seen = in_loop(scenario)
    assert seen[0] is None
    assert seen[1] is None
    assert isinstance(seen[2], JobFailed)
    assert str(seen[2]) == REFUSAL_CAP_TEXT
    assert claim.state.refusals == REFUSAL_CAP


# The event loop (pass line)


def hostile_floats() -> bytes:
    """A million long floats in one tool input: about 31 MiB, all to parse and bound."""
    floats = b"[" + b"0.12345678901234567890123456789," * (MAX_COMMAS - 20) + b"0.5]"
    return floats


def hostile_integers() -> bytes:
    """7,801 integers of 4,300 digits: each is slow to convert, and few commas."""
    return b"[" + b",".join([b"7" * 4300] * 7801) + b"]"


def hostile_text() -> bytes:
    """15.5 million two-byte characters: each is escaped to six bytes upstream."""
    return b'"' + "\u00e9".encode() * (31 * MIB // 2) + b'"'


def hostile(numbers: Callable[[], bytes]) -> bytes:
    tool = b'{"type": "tool_use", "id": "t", "name": "Bash", "input": {"v": ' + numbers() + b"}}"
    body = (
        b'{"model": "claude-code-test", "stream": true, "max_tokens": 1, "messages": '
        b'[{"role": "assistant", "content": [' + tool + b"]}]}"
    )
    assert 30 * MIB < len(body) <= 32 * MIB
    return body


def waited_to_run() -> float:
    """Seconds this thread was ready to run and waited for a CPU (Linux schedstat)."""
    return int(Path("/proc/thread-self/schedstat").read_text().split()[1]) / 1e9


async def lag_while[T](work: Awaitable[T], claim: Claim) -> tuple[float, int, T]:
    """The most a 0.1 s ticker lagged, and the most calls in flight, while `work` ran.

    The time the host ran others while the loop's thread was ready is not lag: a
    loaded host is not the loop held. Work on the loop, a blocking wait in it, or
    another thread holding the GIL still count.
    """
    task = asyncio.ensure_future(work)
    worst, most = 0.0, 0
    last, waited = time.monotonic(), waited_to_run()
    while not task.done():
        await asyncio.sleep(0.1)
        now, now_waited = time.monotonic(), waited_to_run()
        held = now - last - 0.1 - (now_waited - waited)
        worst, most = max(worst, held), max(most, claim.state.in_flight)
        last, waited = now, now_waited
    return worst, most, await task


@pytest.mark.parametrize(
    ("numbers", "refusal"),
    [
        (hostile_floats, BUDGET_TEXT),
        (hostile_integers, "not JSON the runtime reads"),
        (hostile_text, BUDGET_TEXT),
    ],
)
def test_a_hostile_32_mib_body_does_not_hold_the_event_loop(
    numbers: Callable[[], bytes], refusal: str
) -> None:
    """Parsed, walked and bounded, or refused at its first long number: in a check
    process, a 0.1 s ticker never lags more than 1 s."""
    body = hostile(numbers)

    async def scenario() -> tuple[float, Answered]:
        claim = a_claim(Upstream(), budget=1000)
        worst, _, answered = await lag_while(ask(claim, body), claim)
        return worst, answered

    worst, answered = in_loop(scenario)
    assert worst < 1.0
    assert answered.status == 400
    assert refusal in answered.error["message"]


def test_the_body_check_runs_outside_the_workers_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check processes hold their own `check_body`: one broken here is not run."""

    def here(raw: bytes, model: str) -> Any:
        raise AssertionError("the body was checked in the worker's process")

    monkeypatch.setattr(model_proxy, "check_body", here)

    async def scenario() -> Answered:
        return await ask(a_claim(Upstream()), raw(a_body()))

    answered = in_loop(scenario)
    assert answered.status == 200


def test_hostile_bodies_whose_clients_close_hold_their_slots_not_the_event_loop() -> None:
    """12 in a row, each closed 0.15 s after it was sent, once its check runs: the
    slot is held until the check ends, so no more than 2 run, others get 429, and
    the ticker keeps time."""
    body = hostile(hostile_floats)

    async def scenario() -> tuple[Claim, float, int, list[int]]:
        claim = a_claim(Upstream(), budget=1000)

        async def asking() -> list[int]:
            statuses = []
            for _ in range(12):
                gone = asyncio.Event()
                asyncio.get_running_loop().call_later(0.15, gone.set)
                statuses.append((await ask(claim, body, gone=gone)).status)
            await until(lambda: claim.state.in_flight == 0)
            return statuses

        worst, most, statuses = await lag_while(asking(), claim)
        return claim, worst, most, statuses

    claim, worst, most, statuses = in_loop(scenario)
    assert worst < 1.0
    assert most == 2
    assert 429 in statuses
    assert claim.upstream.sent == []


def test_a_check_process_that_dies_gets_400_counted_and_the_next_call_a_new_pool() -> None:
    body = hostile(hostile_floats)

    async def scenario() -> tuple[Claim, Answered, Answered, bool, set[Any]]:
        claim = a_claim(Upstream(), own_checks=True)
        try:
            await claim.proxy.ready()
            first = claim.proxy.checks
            assert isinstance(first, ProcessPoolExecutor)
            asking = asyncio.ensure_future(ask(claim, body))
            # Killed once the body is in the pool, however long the host takes to send it.
            await until(lambda: bool(first._pending_work_items))
            for process in list(first._processes.values()):
                process.kill()
            died = await asking
            after = await ask(claim, raw(a_body()))
            new = claim.proxy.checks
            limits = [new.submit(resource.getrlimit, resource.RLIMIT_DATA) for _ in range(8)]
            read = {await asyncio.wrap_future(each) for each in limits}
            return claim, died, after, new is not first, read
        finally:
            await claim.proxy.aclose()

    claim, died, after, renewed, limits = in_loop(scenario)
    assert died.status == 400
    assert died.error["message"] == "the request body could not be checked"
    assert claim.state.refusals == 1
    assert renewed
    assert after.status == 200
    # The new pool's processes are held to the limit too.
    assert limits == {(CHECK_MEMORY, CHECK_MEMORY)}


# The check processes' memory


def nested_lists() -> bytes:
    """Lists nested 25 deep, about 640,000 side by side: 16 million lists to build."""
    chain = b"[" * 25 + b"]" * 25
    return b"[" + b",".join([chain] * (31 * MIB // (len(chain) + 1))) + b"]"


EMOJI = "\U0001f600".encode()


def a_text_body(text: bytes) -> bytes:
    """A body of one text block whose JSON string holds `text`."""
    return (
        b'{"model":"' + MODEL.encode() + b'","stream":true,"max_tokens":32000,'
        b'"messages":[{"role":"user","content":[{"type":"text","text":"' + text + b'"}]}]}'
    )


ROOM = MAX_BODY - len(a_text_body(b""))
LINE = b"abcdefghijklmnopqrstuvwxyz0123456789 abcdefghijklmnopqrstuvwxyz0123456789 abcdef\\n"


def delete_characters() -> bytes:
    """U+007F, one byte each, sent upstream as six, and one four-byte character, which
    makes Python hold the text at four bytes a character. The widest valid body: 698 MiB
    of data in the worker image."""
    return a_text_body(b"\x7f" * (ROOM - len(EMOJI)) + EMOJI)


def lines_with_escapes() -> bytes:
    """25.5 MiB of ASCII, then lines with `\\n` escapes, then one four-byte character:
    465 MiB of data in the worker image."""
    head = b"a" * (51 * MIB // 2)
    room = ROOM - len(head) - len(EMOJI)
    return a_text_body(head + LINE * (room // len(LINE)) + EMOJI)


def data(status: str) -> int:
    """The VmData of a /proc status text, in bytes: what the data limit counts."""
    (line,) = [line for line in status.splitlines() if line.startswith("VmData:")]
    return int(line.split()[1]) * 1024


def limits_and_pid() -> tuple[tuple[int, int], tuple[int, int], int]:
    """A check process's data and core limits, and its pid."""
    data = resource.getrlimit(resource.RLIMIT_DATA)
    return data, resource.getrlimit(resource.RLIMIT_CORE), os.getpid()


def test_every_check_process_is_held_to_the_data_limit_writes_no_core_and_runs_one_check() -> None:
    pool = check_processes()
    try:
        read = [each.result() for each in [pool.submit(limits_and_pid) for _ in range(8)]]
    finally:
        pool.shutdown()
    assert {(data, core) for data, core, _ in read} == {((CHECK_MEMORY, CHECK_MEMORY), (0, 0))}
    assert len({pid for _, _, pid in read}) == 8


def test_the_check_processes_of_a_proxy_hold_at_most_3_5_gib_of_data_at_once() -> None:
    """The pool a proxy makes, and the one it makes after a process ends: CHECK_PROCESSES
    processes, each held to CHECK_MEMORY. The total is the one the docs state."""

    async def scenario() -> list[int]:
        proxy = ModelProxy(PROVIDER)
        try:
            totals = []
            for _ in range(2):
                pool = proxy.checks
                assert isinstance(pool, ProcessPoolExecutor)
                data, _, _ = await asyncio.wrap_future(pool.submit(limits_and_pid))
                totals.append(pool._max_workers * data[0])  # type: ignore[attr-defined]
                proxy._rebuilt(pool)
            return totals
        finally:
            await proxy.aclose()

    assert in_loop(scenario) == [3584 * MIB] * 2


@pytest.mark.parametrize("body", [delete_characters, lines_with_escapes])
def test_the_widest_valid_bodies_are_checked_within_the_limit(body: Callable[[], bytes]) -> None:
    raw_body = body()
    assert MAX_BODY - 128 <= len(raw_body) <= MAX_BODY
    result = checks().submit(model_proxy._check, raw_body, MODEL).result()
    assert isinstance(result, model_proxy.Checked)


def test_a_check_past_the_limit_fails_and_leaves_the_next_check_a_fresh_process() -> None:
    """A body of nested lists needs about 1.7 GiB. The process after it holds what a
    fresh one holds, and the widest valid body passes there."""
    widest, past = delete_characters(), hostile(nested_lists)
    pool = check_processes(1)
    try:
        fresh = data(pool.submit(Path("/proc/self/status").read_text).result())
        before = pool.submit(model_proxy._check, widest, MODEL).result()
        failed = pool.submit(model_proxy._check, past, MODEL).result()
        after = data(pool.submit(Path("/proc/self/status").read_text).result())
        again = pool.submit(model_proxy._check, widest, MODEL).result()
    finally:
        pool.shutdown()
    assert isinstance(before, model_proxy.Checked)
    assert failed == ("failed", "MemoryError")
    assert after <= fresh + 8 * MIB, (after, fresh)
    assert isinstance(again, model_proxy.Checked)


def test_a_body_past_the_memory_limit_gets_400_counted_and_the_pool_goes_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> tuple[Claim, Answered, Answered, bool]:
        claim = a_claim(Upstream(), own_checks=True)
        try:
            await claim.proxy.ready()
            first = claim.proxy.checks
            refused = await ask(claim, hostile(nested_lists))
            after = await ask(claim, raw(a_body()))
            return claim, refused, after, claim.proxy.checks is first
        finally:
            await claim.proxy.aclose()

    claim, refused, after, kept = in_loop(scenario)
    assert refused.status == 400
    assert refused.error["message"] == "the request body could not be checked"
    assert claim.state.refusals == 1
    (record,) = [r for r in caplog.records if r.getMessage() == "model call body check failed"]
    assert getattr(record, "error_type", None) == "MemoryError"
    assert after.status == 200
    assert kept


CHAIN = b"[" * 25 + b"]" * 25


def deep(chains: int) -> bytes:
    """A tool input: a four-byte character, `chains` chains of nested lists, then
    200,000 open lists. Not JSON the runtime reads."""
    value = b'["' + EMOJI + b'",' + b",".join([CHAIN] * chains) + b"," + b"[" * 200_000
    return (
        b'{"model":"' + MODEL.encode() + b'","stream":true,"max_tokens":1,"messages":'
        b'[{"role":"assistant","content":[{"type":"tool_use","id":"t","name":"Bash","input":{"v":'
        + value
    )


def beside(claim: Claim) -> Claim:
    """Another claim on the same proxy and upstream."""
    writer = Writer()
    lease = Lease(JOB, 3, timedelta(hours=1), claimed_at=0.0, clock=lambda: 1.0)
    running = HeldJob(
        a_job(1_000_000),
        lease,
        Halt(JOB),
        asyncio.Event(),
        writer,  # type: ignore[arg-type]
        [],
    )
    return Claim(claim.proxy, claim.upstream, claim.proxy.register(running, MODEL), writer, running)


def under_the_address_limit(chains: int) -> str:
    """The deep body's check in a fresh check process held to CHECK_MEMORY of address
    space, stack included: "ended" if the process ended, else what came back."""
    context = multiprocessing.get_context("forkserver")
    context.set_forkserver_preload([model_proxy.__name__])
    limit = (resource.RLIMIT_AS, (CHECK_MEMORY, CHECK_MEMORY))
    pool = ProcessPoolExecutor(
        1, mp_context=context, initializer=resource.setrlimit, initargs=limit
    )
    try:
        result = pool.submit(model_proxy._check, deep(chains), MODEL).result()
    except BrokenProcessPool:
        return "ended"
    finally:
        pool.shutdown()
    return "checked" if isinstance(result, model_proxy.Checked) else result[0]


def a_deep_body_the_address_limit_ends() -> int:
    """Chains for a deep body that ends its process under an address-space limit on
    this host, found by halving the range between a refused body and one that runs
    out of memory first. It must end the process twice."""
    low, high = 100_000, 600_000
    tried = []
    while high - low > 100:
        chains = (low + high) // 2
        outcome = under_the_address_limit(chains)
        tried.append((chains, outcome))
        if outcome == "ended" and under_the_address_limit(chains) == "ended":
            return chains
        if outcome == "refused":
            low = chains
        else:
            high = chains
    pytest.fail(f"no deep body ends a process under the address-space limit here: {tried}")


# A deep body's check takes a few seconds; the bound is many times that.
DEEP_SECONDS = 120


def test_a_deep_body_near_the_limit_is_refused_in_its_process_and_a_call_beside_it_passes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A body that ends its process under an address-space limit of the same size is
    refused in its process here: no check fails, and the pool goes on."""
    body = deep(a_deep_body_the_address_limit_ends())

    async def scenario() -> tuple[Claim, Answered, Answered, bool]:
        claim = a_claim(Upstream(), own_checks=True)
        other = beside(claim)
        try:
            await claim.proxy.ready()
            first = claim.proxy.checks
            refused = asyncio.ensure_future(ask(claim, body))
            passed = await ask(other, raw(a_body()))
            return claim, await refused, passed, claim.proxy.checks is first
        finally:
            await claim.proxy.aclose()

    async def bounded() -> tuple[Claim, Answered, Answered, bool] | None:
        try:
            async with asyncio.timeout(DEEP_SECONDS):
                return await scenario()
        except TimeoutError:
            return None

    answers = asyncio.run(bounded())
    if answers is None:
        pytest.fail(f"no answer within {DEEP_SECONDS} s: a slow host, the outcome is not known")
    claim, refused, passed, kept = answers
    # Refused by the check in its process: no check failed, no process ended.
    failed = [r for r in caplog.records if r.getMessage() == "model call body check failed"]
    assert [getattr(r, "error_type", None) for r in failed] == []
    assert (refused.status, passed.status) == (400, 200)
    assert refused.error["message"] == "the request body is not JSON the runtime reads"
    assert claim.state.refusals == 1
    assert kept


class Raising(ThreadPoolExecutor):
    """A pool whose work fails with `error`, as from a check process."""

    def __init__(self, error: type[BaseException]) -> None:
        super().__init__(1)
        self.error = error

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        failed: Future[Any] = Future()
        failed.set_exception(self.error())
        return failed


def test_an_error_raised_outside_the_check_in_its_process_gets_400_counted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        claim.proxy.checks = Raising(MemoryError)
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert answered.status == 400
    assert answered.error["message"] == "the request body could not be checked"
    assert claim.state.refusals == 1
    assert claim.upstream.sent == []
    (record,) = [r for r in caplog.records if r.getMessage() == "model call body check failed"]
    assert getattr(record, "error_type", None) == "MemoryError"


def unpicklable(raw: bytes, model: str) -> None:
    """Not a module's function: the worker cannot send it to a check process."""


async def a_process_that_ends(claim: Claim, monkeypatch: pytest.MonkeyPatch) -> Answered:
    """A body that takes seconds to check, whose process is killed while it checks."""
    await claim.proxy.ready()
    pool = claim.proxy.checks
    assert isinstance(pool, ProcessPoolExecutor)
    asking = asyncio.ensure_future(ask(claim, hostile(hostile_floats)))
    await asyncio.sleep(0.3)
    for process in list(pool._processes.values()):
        process.kill()
    return await asking


async def a_body_not_sent(claim: Claim, monkeypatch: pytest.MonkeyPatch) -> Answered:
    """The worker fails to send the body: the check is not a module's function."""
    monkeypatch.setattr(model_proxy, "_check", lambda raw, model: unpicklable(raw, model))
    return await ask(claim, b"x" * (16 * MIB))


async def a_body_that_stops(claim: Claim, monkeypatch: pytest.MonkeyPatch) -> Answered:
    """Its last piece never arrives: refused once the time is up."""
    monkeypatch.setattr(model_proxy, "READ_SECONDS", 0.05)
    return await ask(claim, b"x" * (16 * MIB), more=True)


async def a_body_over_the_limit(claim: Claim, monkeypatch: pytest.MonkeyPatch) -> Answered:
    """No header gives its size: refused once too much has arrived."""
    return await ask(claim, b"x" * (model_proxy.MAX_BODY + 1), more=True)


async def a_body_as_the_claim_ends(claim: Claim, monkeypatch: pytest.MonkeyPatch) -> Answered:
    """The claim is halted as the body has arrived: the refusal drops it."""
    real = model_proxy._read_body

    async def read(*args: Any) -> bytes:
        body = await real(*args)
        claim.running.halt.set(HaltReason.DEADLINE)
        return body

    monkeypatch.setattr(model_proxy, "_read_body", read)
    return await ask(claim, b"x" * (16 * MIB))


async def a_check_as_the_claim_ends(claim: Claim, monkeypatch: pytest.MonkeyPatch) -> Answered:
    """The claim is halted as the body is checked: the check's frame and its result hold it."""
    real = claim.proxy._check

    async def check(*args: Any) -> Any:
        checked = await real(*args)
        claim.running.halt.set(HaltReason.DEADLINE)
        return checked

    monkeypatch.setattr(claim.proxy, "_check", check)
    return await ask(claim, a_large_body())


def a_large_body() -> bytes:
    return raw(a_body(messages=[{"role": "user", "content": "x" * (16 * MIB)}]))


async def a_call_after_the_budget_refusal(
    claim: Claim, monkeypatch: pytest.MonkeyPatch
) -> Answered:
    """Read and checked for the log, then refused where it would reserve its tokens."""
    end(claim, "budget")
    return await ask(claim, a_large_body())


async def a_request_written_as_the_job_is_halted(
    claim: Claim, monkeypatch: pytest.MonkeyPatch
) -> Answered:
    """Refused in the task that would send it, which holds the bytes to send."""
    return await a_request_written_as(claim, "deadline")


async def a_request_written_as_a_call_fails(
    claim: Claim, monkeypatch: pytest.MonkeyPatch
) -> Answered:
    """As above, with no wait cut: the refusal comes from the sending task itself."""
    return await a_request_written_as(claim, "failed")


async def a_request_written_as(claim: Claim, how: str) -> Answered:
    failpoints = Failpoints("after_model_request", crash=lambda: end(claim, how))
    claim.state.failpoints = failpoints
    answered = await ask(claim, a_large_body())
    assert (len(claim.writer.steps), claim.upstream.sent) == (2, [])
    return answered


async def a_request_refused_at_its_turn(claim: Claim, monkeypatch: pytest.MonkeyPatch) -> Answered:
    """Refused by the writer: the task of the write keeps the refusal."""
    append = claim.writer.append

    async def turn(kind: StepKind, payload: dict[str, Any], **named: Any) -> Step:
        end(claim, "deadline")
        return await append(kind, payload, **named)

    monkeypatch.setattr(claim.writer, "append", turn)
    answered = await ask(claim, a_large_body())
    assert claim.writer.steps == []
    return answered


async def a_lease_lost_as_the_request_is_written(
    claim: Claim, monkeypatch: pytest.MonkeyPatch
) -> Answered:
    """The claim keeps the error of the call that fails it."""
    claim.state.failpoints = Failpoints("after_model_request", crash=lambda: end(claim, "lost"))
    answered = await ask(claim, a_large_body())
    assert isinstance(claim.state.failure(), LeaseLost)
    return answered


async def an_answer_that_is_not_written(claim: Claim, monkeypatch: pytest.MonkeyPatch) -> Answered:
    """As above, once the provider has the body."""
    claim.writer.fail[StepKind.MODEL_RESPONSE] = [StoreUnreachable("no answer")]
    answered = await ask(claim, a_large_body())
    assert isinstance(claim.state.failure(), StoreUnreachable)
    # The stand-in keeps what it was sent.
    claim.upstream.sent.clear()
    return answered


async def a_lost_connection_that_is_not_written(
    claim: Claim, monkeypatch: pytest.MonkeyPatch
) -> Answered:
    """As above. The client's error comes first, and holds its request."""

    async def lost(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadError("connection lost")

    claim.upstream.answers = [lost]
    claim.writer.fail[StepKind.MODEL_RESPONSE] = [StoreUnreachable("no answer")]
    answered = await ask(claim, a_large_body())
    assert isinstance(claim.state.failure(), StoreUnreachable)
    claim.upstream.sent.clear()
    return answered


async def an_answer_the_store_does_not_take(
    claim: Claim, monkeypatch: pytest.MonkeyPatch
) -> Answered:
    """As above. The store's error holds the step: in its frames, and as the bound values."""
    append = claim.writer.append

    async def insert(payload: dict[str, Any]) -> Step:
        raise DBAPIError("INSERT INTO steps", {"payload": json.dumps(payload)}, OSError("gone"))

    async def appended(kind: StepKind, payload: dict[str, Any], **named: Any) -> Step:
        if kind is StepKind.MODEL_RESPONSE:
            return await stored(insert(payload), write=True)
        return await append(kind, payload, **named)

    monkeypatch.setattr(claim.writer, "append", appended)
    # One event with all of the text.
    answer = sse(a_message(text="y")).replace(b'"y"', b'"' + b"y" * (4 * MIB) + b'"')
    claim.upstream.answers = [streamed(answer)]
    answered = await ask(claim, a_large_body())
    assert isinstance(claim.state.failure(), StoreUnreachable)
    claim.upstream.sent.clear()
    claim.upstream.answers.clear()
    return answered


async def a_call_cut_at_the_closes_limit(claim: Claim, monkeypatch: pytest.MonkeyPatch) -> Answered:
    """The provider does not answer: the call's task is cancelled, and the one that sent it."""
    claim.upstream.answers = [streamed(b"", asyncio.Event())]
    asking = asyncio.ensure_future(ask(claim, a_large_body()))
    await until(lambda: len(claim.upstream.sent) == 1)
    claim.upstream.sent.clear()
    await claim.state.close(within=0.01)
    return await asking


async def a_client_that_leaves_during_the_check(
    claim: Claim, monkeypatch: pytest.MonkeyPatch
) -> Answered:
    """Nobody is answered. The check goes on in its process, and holds the slot and the body."""
    real, gone = claim.proxy._check, asyncio.Event()

    async def check(*args: Any) -> Any:
        gone.set()
        return await real(*args)

    monkeypatch.setattr(claim.proxy, "_check", check)
    answered = await ask(claim, a_large_body(), gone=gone)
    assert claim.state.in_flight == 1
    await until(lambda: claim.state.in_flight == 0)
    return answered


@pytest.mark.parametrize(
    ("fails", "status"),
    [
        (a_process_that_ends, 400),
        (a_body_not_sent, 503),
        (a_body_that_stops, 408),
        (a_body_over_the_limit, 413),
        (a_body_as_the_claim_ends, 400),
        (a_check_as_the_claim_ends, 400),
        (a_call_after_the_budget_refusal, 400),
        (a_request_written_as_the_job_is_halted, 400),
        (a_request_written_as_a_call_fails, 503),
        (a_request_refused_at_its_turn, 400),
        (a_lease_lost_as_the_request_is_written, 401),
        (an_answer_that_is_not_written, 200),
        (a_lost_connection_that_is_not_written, 503),
        (an_answer_the_store_does_not_take, 200),
        (a_call_cut_at_the_closes_limit, 200),
        (a_client_that_leaves_during_the_check, 0),
    ],
)
def test_a_refused_calls_body_is_freed_without_the_cyclic_collector(
    monkeypatch: pytest.MonkeyPatch,
    fails: Callable[[Claim, pytest.MonkeyPatch], Awaitable[Answered]],
    status: int,
) -> None:
    """Through a real pool, once it is shut: a pool's thread that sends bodies holds the
    last one it tried until it sends another. Counted: all memory allocated since the
    start and still held, the body as it was sent, as checked and as passed on."""

    async def scenario() -> tuple[Answered, int]:
        claim = a_claim(Upstream(), own_checks=True, budget=100 * MIB)
        try:
            answered = await fails(claim, monkeypatch)
        finally:
            await claim.proxy.aclose()
        # The loop holds what woke this task until its step ends, a wait's results among it.
        await asyncio.sleep(0)
        return answered, tracemalloc.get_traced_memory()[0]

    gc.disable()
    tracemalloc.start()
    try:
        answered, kept = in_loop(scenario)
    finally:
        tracemalloc.stop()
        gc.enable()
    assert answered.status == status
    assert kept < MIB, kept


def unread_errors(scenario: Callable[[], Awaitable[Any]]) -> list[str]:
    """What asyncio reports of `scenario`: the errors of its tasks and futures nobody read."""
    unread: list[str] = []

    async def watched() -> None:
        asyncio.get_running_loop().set_exception_handler(
            lambda _, context: unread.append(context["message"])
        )
        await scenario()
        await asyncio.sleep(0)
        gc.collect()

    in_loop(watched)
    return unread


class DiesLater(ThreadPoolExecutor):
    """Its one check runs until `die`: the process that checks is killed then."""

    work: Future[Any] | None = None

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        self.work = Future()
        self.work.set_running_or_notify_cancel()
        return self.work

    def die(self) -> None:
        assert self.work is not None
        self.work.set_exception(BrokenProcessPool("a process died"))
        self.work = None


@pytest.mark.parametrize("how", ["deadline", "stop", "failed", "closed"])
def test_the_error_of_a_check_the_claims_end_gave_up_is_read(how: str) -> None:
    """Its process dies after the call is answered."""

    async def scenario() -> None:
        claim = a_claim(Upstream())
        pool = claim.proxy.checks = DiesLater(1)
        asking = asyncio.ensure_future(ask(claim, raw(a_body())))
        await until(lambda: pool.work is not None)
        end(claim, how)
        assert (await asking).status in (400, 503)
        pool.die()
        await asyncio.sleep(0.02)

    assert unread_errors(scenario) == []


@pytest.mark.parametrize("turns", range(12))
def test_a_refusal_of_the_sending_task_is_read_when_the_call_is_cancelled(turns: int) -> None:
    """The close's time is up while the task that sends the call refuses it."""

    async def scenario() -> None:
        claim = a_claim(Upstream())
        claim.state.failpoints = Failpoints(
            "after_model_request", crash=lambda: end(claim, "failed")
        )
        asking = asyncio.ensure_future(ask(claim, raw(a_body())))
        while claim.state.failure() is None:  # noqa: ASYNC110 - each step of the loop is counted
            await asyncio.sleep(0)
        for _ in range(turns):
            await asyncio.sleep(0)
        for call in claim.state.tasks:
            call.cancel()
        await asking
        await settle(claim)
        assert claim.upstream.sent == []

    assert unread_errors(scenario) == []


class NotStarting(ThreadPoolExecutor):
    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        raise RuntimeError("cannot schedule new futures after shutdown")


class BrokenAtSubmit(ThreadPoolExecutor):
    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        raise BrokenProcessPool("a process died")


def not_started(caplog: pytest.LogCaptureFixture) -> list[tuple[int, Any]]:
    return [
        (r.levelno, getattr(r, "error_type", None))
        for r in caplog.records
        if r.getMessage() == "model call body check not started"
    ]


def test_a_check_the_worker_cannot_start_gets_503_not_counted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        claim.proxy.checks = NotStarting(1)
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert answered.status == 503
    assert answered.error == {"type": "api_error", "message": model_proxy.CHECK_NOT_STARTED}
    assert claim.state.refusals == 0
    assert claim.upstream.sent == []
    assert not_started(caplog) == [(logging.ERROR, "RuntimeError")]


def test_a_pool_the_worker_cannot_rebuild_gets_503_not_counted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refused(processes: int = CHECK_PROCESSES) -> ProcessPoolExecutor:
        raise OSError("no fork server")

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(), own_checks=True)
        unused = claim.proxy.checks
        assert isinstance(unused, ProcessPoolExecutor)
        unused.shutdown()
        claim.proxy.checks = BrokenAtSubmit(1)
        monkeypatch.setattr(model_proxy, "check_processes", refused)
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert answered.status == 503
    assert claim.state.refusals == 0
    assert not_started(caplog) == [(logging.ERROR, "OSError")]


def test_a_body_the_worker_cannot_send_gets_503_not_counted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Pickling the body for the check process fails in the worker: the worker's error."""

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(), own_checks=True)
        try:
            return claim, await a_body_not_sent(claim, monkeypatch)
        finally:
            await claim.proxy.aclose()

    claim, answered = in_loop(scenario)
    assert answered.status == 503
    assert answered.error == {"type": "api_error", "message": model_proxy.CHECK_NOT_STARTED}
    assert claim.state.refusals == 0
    assert claim.upstream.sent == []
    assert [level for level, _ in not_started(caplog)] == [logging.ERROR]


def test_a_body_whose_check_cannot_start_is_never_checked(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Starting a check process fails once, after the pool has queued the body: the
    body goes with its pool, and the next call gets a new one."""

    async def scenario() -> tuple[Claim, Answered, Answered, list[Future[Any]], bool]:
        claim = a_claim(Upstream(), own_checks=True)
        first = claim.proxy.checks
        assert isinstance(first, ProcessPoolExecutor)
        queued: list[Future[Any]] = []
        spawn = first._spawn_process  # type: ignore[attr-defined]

        def once() -> None:
            if not queued:
                queued.extend(item.future for item in first._pending_work_items.values())
                raise OSError("no process")
            spawn()

        first._spawn_process = once  # type: ignore[attr-defined]
        try:
            refused = await ask(claim, raw(a_body()))
            after = await ask(claim, raw(a_body()))
            return claim, refused, after, queued, claim.proxy.checks is not first
        finally:
            await claim.proxy.aclose()
            first.shutdown(cancel_futures=True)

    claim, refused, after, queued, renewed = in_loop(scenario)
    assert refused.status == 503
    # Its check never ran: cancelled, or left in a pool that never started a process.
    assert len(queued) == 1
    assert queued[0].cancelled() or not queued[0].done()
    assert claim.state.refusals == 0
    assert not_started(caplog) == [(logging.ERROR, "OSError")]
    assert after.status == 200
    assert renewed


def test_a_dead_check_process_whose_pool_the_worker_cannot_rebuild_gets_400_and_an_error_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The check's end is the body's, counted. The failed rebuild is the worker's: an
    error line with its type, and the next call tries again."""

    def refused(processes: int = CHECK_PROCESSES) -> ProcessPoolExecutor:
        raise OSError("no fork server")

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(), own_checks=True)
        unused = claim.proxy.checks
        assert isinstance(unused, ProcessPoolExecutor)
        unused.shutdown()
        claim.proxy.checks = Raising(BrokenProcessPool)
        monkeypatch.setattr(model_proxy, "check_processes", refused)
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert answered.status == 400
    assert answered.error["message"] == "the request body could not be checked"
    assert claim.state.refusals == 1
    assert [
        (r.levelno, getattr(r, "error_type", None))
        for r in caplog.records
        if r.getMessage() == "model call check processes not rebuilt"
    ] == [(logging.ERROR, "OSError")]


@pytest.mark.parametrize("threads", [1, 2])
def test_a_call_whose_client_went_away_holds_its_slot_until_its_check_ends(
    monkeypatch: pytest.MonkeyPatch, threads: int
) -> None:
    """A check that runs holds the slot; one not started yet is cancelled."""
    release = threading.Event()
    real = model_proxy.check_body

    def slow(raw: bytes, model: str) -> Any:
        release.wait(10)
        return real(raw, model)

    monkeypatch.setattr(model_proxy, "check_body", slow)
    gone = asyncio.Event()

    async def scenario() -> tuple[Claim, int, Answered]:
        claim = a_claim(Upstream())
        claim.proxy.checks = ThreadPoolExecutor(threads)
        gone.set()
        await ask(claim, raw(a_body()), gone=gone)
        await ask(claim, raw(a_body()), gone=gone)
        await asyncio.sleep(0.1)
        held = claim.state.in_flight
        third = await ask(claim, raw(a_body()), gone=gone)
        release.set()
        await until(lambda: claim.state.in_flight == 0)
        return claim, held, third

    claim, held, third = in_loop(scenario)
    assert held == threads
    assert third.status == (429 if threads == 2 else 0)
    assert claim.upstream.sent == []


# The end of a claim


def test_a_halt_cuts_a_call_upstream_and_records_its_reservation() -> None:
    gate = asyncio.Event()

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(streamed(sse(a_message()), gate)))
        asking = asyncio.ensure_future(ask(claim, raw(a_body(max_tokens=100))))
        await until(lambda: len(claim.upstream.sent) == 1)
        claim.running.halt.set(HaltReason.CANCELLED)
        answered = await asking
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    # The client had the 200 already: the stream ends with nothing released.
    assert answered.status == 200
    assert b"Done." not in answered.body
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert recorded["cut"] is True
    assert recorded["tokens"] == bound_of(a_body()) + 100
    assert claim.state.reserved == 0


@pytest.mark.parametrize("how", ["deadline", "cancelled", "closed"])
def test_a_cut_calls_record_that_fails_does_not_change_the_claims_end(
    how: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The claim has ended already. The call's reservation counts as unrecorded."""

    async def scenario() -> Claim:
        claim = a_claim(Upstream(streamed(b"", asyncio.Event())))
        claim.writer.fail[StepKind.MODEL_RESPONSE] = [StoreUnreachable("no answer")]
        asking = asyncio.ensure_future(ask(claim, raw(a_body(max_tokens=100))))
        await until(lambda: len(claim.upstream.sent) == 1)
        if how == "closed":
            await claim.state.close(within=0.01)
        else:
            end(claim, how)
        await asking
        await settle(claim)
        return claim

    claim = in_loop(scenario)
    assert claim.writer.begun == [StepKind.MODEL_REQUEST, StepKind.MODEL_RESPONSE]
    assert claim.state.failure() is None
    assert (claim.state.reserved, claim.state.unrecorded) == (0, bound_of(a_body()) + 100)
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings == ["cut model call not recorded"]


def test_a_halt_while_a_broken_answer_is_recorded_ends_it_with_an_error_event(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The record and its charge stay. The claim's end decides the client's answer."""
    caplog.set_level(logging.INFO, logger=model_proxy.log.name)

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(streamed(BEFORE_DELTA)))
        commit = claim.writer.hold[StepKind.MODEL_RESPONSE] = asyncio.Event()
        asking = asyncio.ensure_future(ask(claim, raw(a_body(max_tokens=100))))
        await until(lambda: StepKind.MODEL_RESPONSE in claim.writer.begun)
        claim.running.halt.set(HaltReason.DEADLINE)
        # The call is cut at its write, which goes on.
        await asyncio.sleep(0.05)
        commit.set()
        answered = await asking
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    tokens = bound_of(a_body()) + 100
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert (recorded["withheld"], recorded["cut"], recorded["tokens"]) == (True, True, tokens)
    assert (claim.writer.tokens_added, claim.state.reserved) == (tokens, 0)
    assert (answered.status, answered.closes, answered.completed) == (200, 0, True)
    assert answered.body.startswith(b"event: error\n")
    assert "model answer held back" not in [r.getMessage() for r in caplog.records]


@pytest.mark.parametrize(
    "how", ["lost", "deadline", "cancelled", "stop", "failed", "budget", "closed"]
)
def test_an_end_in_the_turn_of_a_broken_answers_record_asks_for_no_retry(how: str) -> None:
    """A closed connection would: the coding agent sends the call again, to a claim that is over."""

    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream(streamed(BEFORE_DELTA)))
        commit = claim.writer.hold[StepKind.MODEL_RESPONSE] = asyncio.Event()
        asking = asyncio.ensure_future(ask(claim, raw(a_body(max_tokens=100))))
        await until(lambda: StepKind.MODEL_RESPONSE in claim.writer.begun)
        end(claim, how)
        commit.set()
        answered = await asking
        await settle(claim)
        return claim, answered

    claim, answered = in_loop(scenario)
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert (recorded["withheld"], recorded["tokens"]) == (True, bound_of(a_body()) + 100)
    assert (answered.status, answered.closes, answered.completed) == (200, 0, True)
    assert answered.body.startswith(b"event: error\n")


@pytest.mark.parametrize("turns", range(12))
def test_a_call_that_is_cancelled_twice_is_recorded_once(turns: int) -> None:
    """The run is cancelled just after its close gave the call up. The exchange ends with
    the call: a later answer is not counted beside the cut."""
    gate = asyncio.Event()

    async def scenario() -> Claim:
        claim = a_claim(Upstream(streamed(sse(a_message()), gate)))
        asking = asyncio.ensure_future(ask(claim, raw(a_body())))
        await until(lambda: len(claim.upstream.sent) == 1)
        (call,) = claim.state.tasks
        closing = asyncio.ensure_future(claim.state.close(within=0.01))
        while not call.cancelling():  # noqa: ASYNC110 - each step of the loop is counted
            await asyncio.sleep(0)
        for _ in range(turns):
            await asyncio.sleep(0)
        closing.cancel()
        await asyncio.gather(closing, return_exceptions=True)
        gate.set()
        await asking
        await settle(claim)
        await asyncio.sleep(0.02)
        return claim

    claim = in_loop(scenario)
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert recorded["cut"] is True
    assert claim.writer.tokens_added == recorded["tokens"]


def test_the_claims_end_waits_for_its_calls_then_cancels_them() -> None:
    gate = asyncio.Event()

    async def scenario() -> tuple[Claim, float]:
        claim = a_claim(Upstream(streamed(sse(a_message()), gate)))
        asking = asyncio.ensure_future(ask(claim, raw(a_body(max_tokens=100))))
        await until(lambda: len(claim.upstream.sent) == 1)
        started = time.monotonic()
        await claim.state.close(within=0.3)
        took = time.monotonic() - started
        await asking
        return claim, took

    claim, took = in_loop(scenario)
    assert 0.3 <= took < 2
    (recorded,) = claim.writer.of(StepKind.MODEL_RESPONSE)
    assert (recorded["cut"], recorded["tokens"]) == (True, bound_of(a_body()) + 100)
    assert claim.state.tasks == set()


def test_a_call_that_ends_within_the_wait_is_recorded_whole() -> None:
    gate = asyncio.Event()

    async def scenario() -> Claim:
        claim = a_claim(Upstream(streamed(sse(a_message()), gate)))
        asking = asyncio.ensure_future(ask(claim, raw(a_body())))
        await until(lambda: len(claim.upstream.sent) == 1)
        asyncio.get_running_loop().call_later(0.1, gate.set)
        await claim.state.close(within=5)
        await asking
        return claim

    (recorded,) = in_loop(scenario).writer.of(StepKind.MODEL_RESPONSE)
    assert (recorded["cut"], recorded["tokens"]) == (False, 190)


def test_a_closing_claim_takes_no_new_call() -> None:
    async def scenario() -> tuple[Claim, Answered]:
        claim = a_claim(Upstream())
        await claim.state.close()
        return claim, await ask(claim, raw(a_body()))

    claim, answered = in_loop(scenario)
    assert answered.status == 503
    assert claim.upstream.sent == []


def test_a_held_answer_gets_pings_until_its_step_is_committed() -> None:
    """In process, with a short ping interval. The same with 10 s over a socket is in
    the integration suite."""

    def pinged(sent: list[dict[str, Any]]) -> int:
        return sum(message.get("body") == PING for message in sent)

    async def scenario() -> tuple[int, Answered]:
        claim = a_claim(Upstream())
        claim.proxy.ping_seconds = 0.05
        commit = asyncio.Event()
        claim.writer.hold[StepKind.MODEL_RESPONSE] = commit
        sent: list[dict[str, Any]] = []
        asking = asyncio.ensure_future(ask(claim, raw(a_body()), sent=sent))
        # Held from its start line. Committed at the third ping, or after 10 ticks of
        # the ping interval: ticks and pings are on one clock and slow down together.
        await until(lambda: bool(sent))
        for _ in range(10):
            if pinged(sent) >= 3:
                break
            await asyncio.sleep(0.05)
        at_commit = pinged(sent)
        commit.set()
        return at_commit, await asking

    at_commit, answered = in_loop(scenario)
    assert at_commit >= 3
    pings = [piece for piece in answered.pieces if piece == PING]
    assert len(pings) >= 3
    assert answered.pieces[: len(pings)] == pings
    assert answered.pieces[-1] == sse(a_message())
