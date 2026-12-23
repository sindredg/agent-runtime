"""The comparison run without the runtime: its gateway, its kills, its restart and its limits."""

import asyncio
import hashlib
import inspect
import json
import math
import os
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpx2
import pytest

import claude_code_project
from claude_code_alone import conftest, gateway, test_alone, twin
from claude_code_delivery import forge, settings, verdicts, watch
from claude_code_delivery import record as r
from claude_code_workers import SKILLS
from fake_provider.messages import encode_sse, stream_events
from runtime.provider.messages import SPEND_CAP
from runtime.store.steps import StepKind
from runtime.tools.base import ToolResult

KEY = "sk-ant-a-made-up-key"
TOKEN = "forge-token-made-up"  # noqa: S105 - not a secret
TASKS = settings.TASKS
JOB = UUID(int=1)
MESSAGE = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": settings.MODEL,
    "content": [{"type": "tool_use", "id": "toolu_1", "name": "Write", "input": {"a": 1}}],
    "stop_reason": "tool_use",
    "stop_sequence": None,
    "usage": {
        "input_tokens": 100,
        "cache_creation_input_tokens": 20,
        "cache_read_input_tokens": 3,
        "output_tokens": 7,
    },
}
ANSWER = b"".join(encode_sse(*event) for event in stream_events(MESSAGE))
ASKED = {"model": settings.MODEL, "max_tokens": 50, "messages": [], "stream": True}
BODY = json.dumps(ASKED).encode()


@pytest.fixture(autouse=True)
def spec(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A small text in the place of the fetched specification."""
    path = tmp_path / "spec.txt"
    path.write_text("made up\n")
    monkeypatch.setattr(settings, "SPEC_FILE", path)
    monkeypatch.setattr(settings, "SPEC_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())


LIMIT = {"LEFT_USD": "25", "RATES": json.dumps(settings.USD_PER_MILLION[settings.MODEL])}
# What the gateway's last call left of its limit.
balance: list[float] = []

# The gateway


class Pieces(httpx2.AsyncByteStream):
    def __init__(self, pieces: list[bytes], ends: bool) -> None:
        self.pieces, self.ends = pieces, ends

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for piece in self.pieces:
            yield piece
        if not self.ends:
            await asyncio.Event().wait()


def through(
    capsys: pytest.CaptureFixture[str],
    pieces: list[bytes],
    *,
    status: int = 200,
    leaves: bool = False,
    body: bytes = BODY,
    answers: Mapping[str, str] | None = None,
    left: float = 25,
    gone: bool = False,
) -> tuple[list[dict[str, Any]], list[httpx2.Request], str]:
    """One model call through the gateway: what the agent got, what the provider got, the log.

    With `leaves` the provider does not finish, and the agent goes once it has the first piece.
    With `gone` it goes right after its request."""
    seen: list[httpx2.Request] = []
    sent: list[dict[str, Any]] = []
    first = asyncio.Event()

    def provider(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(status, headers=answers, stream=Pieces(pieces, not leaves))

    async def call() -> None:
        if gone:
            first.set()
        asked = [{"type": "http.request", "body": body}]

        async def receive() -> dict[str, Any]:
            if asked:
                return asked.pop()
            await (first.wait() if leaves or gone else asyncio.Event().wait())
            return {"type": "http.disconnect"}

        async def send(event: dict[str, Any]) -> None:
            sent.append(event)
            if event.get("body"):
                first.set()

        client = httpx2.AsyncClient(transport=httpx2.MockTransport(provider))
        env = {"ANTHROPIC_API_KEY": KEY, "ANTHROPIC_BASE_URL": "http://provider"}
        env |= {"WORKSPACE": "/none", "HOLD_TOOL": "", "MODEL": settings.MODEL}
        app = gateway.Gateway({**env, **LIMIT, "LEFT_USD": str(left)}, client)
        headers = {
            "x-api-key": "start-2",
            "anthropic-beta": "effort-2025-11-24,not-passed-on",
            "x-other": "dropped",
        }
        scope = {
            "method": "POST",
            "path": "/v1/messages",
            "query_string": b"beta=true",
            "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        }
        async with asyncio.timeout(10):
            await app(scope, receive, send)
        balance.append(app.left)

    asyncio.run(call())
    return sent, seen, capsys.readouterr().out


def test_a_whole_answer_passes_unchanged_and_its_usage_is_priced(
    capsys: pytest.CaptureFixture[str],
) -> None:
    pieces = [ANSWER[:40], ANSWER[40:90], ANSWER[90:]]
    sent, (request,), log = through(capsys, pieces)
    assert b"".join(event.get("body", b"") for event in sent) == ANSWER
    assert not sent[-1].get("more_body")
    # The request too, but for the headers that the runtime does not pass on either.
    assert request.content == BODY and request.url.query == b"beta=true"
    assert request.headers["x-api-key"] == KEY and "x-other" not in request.headers
    assert request.headers["anthropic-beta"] == "effort-2025-11-24"
    (call,) = watch.calls(twin.steps(log, JOB))
    assert (call["epoch"], call["tokens"], call["cut"], call["tools"]) == (2, 130, False, ["Write"])
    assert call["usage"] == MESSAGE["usage"]
    cost = verdicts.cost([call], False, settings.MODEL)
    assert cost["reported_usd"] == pytest.approx((100 * 2 + 20 * 4 + 3 * 0.1 + 7 * 10) / 1e6)
    assert cost["uncertain_usd"] == 0
    assert balance[-1] == pytest.approx(25 - cost["reported_usd"])
    assert KEY not in log


@pytest.mark.parametrize(
    ("pieces", "leaves"),
    [([ANSWER[:90], ANSWER[90:150]], True), ([ANSWER[:-60]], False)],
    ids=["the agent is killed", "the provider stops"],
)
def test_a_cut_answer_is_counted_apart_at_the_most_it_can_cost(
    pieces: list[bytes], leaves: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, log = through(capsys, pieces, leaves=leaves)
    made = twin.steps(log, JOB)
    # Only the first of the two is a call that a kill hit.
    assert made[-1].payload.get("gone", False) is leaves
    (call,) = watch.calls(made)
    assert call["cut"] and call["tokens"] == call["input_bound"] + 50
    cost = verdicts.cost([call], False, settings.MODEL)
    assert cost["reported_usd"] == 0
    assert cost["uncertain_usd"] == pytest.approx((call["input_bound"] * 4 + 50 * 10) / 1e6)
    assert balance[-1] == pytest.approx(25 - cost["uncertain_usd"])


def test_a_call_that_could_pass_the_cost_stop_is_not_sent_and_ends_the_series(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent, seen, log = through(capsys, [ANSWER], left=0.0001, gone=True)
    # The agent waits for an answer until the harness kills it.
    assert sent == [] and seen == [] and balance[-1] == -math.inf
    made = a_twin(monkeypatch, "dashboard", log.splitlines())
    made.look()
    # Never sent, so it costs nothing. It ends the list all the same, and is no call to kill.
    (call,) = made.record["calls"]
    assert call["error_type"] == "not_sent" and made.record["cost"]["uncertain_usd"] == 0
    assert made.series.over(made.record["cost"]) and not made.due()


def test_after_a_refused_call_nothing_is_sent_even_if_there_is_money_again() -> None:
    seen: list[httpx2.Request] = []
    more = asyncio.Event()

    async def answer() -> AsyncIterator[bytes]:
        await more.wait()
        yield ANSWER

    def provider(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, content=answer())

    async def calls() -> None:
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(provider))
        env = {"ANTHROPIC_API_KEY": KEY, "ANTHROPIC_BASE_URL": "http://provider"}
        env |= {"WORKSPACE": "/none", "HOLD_TOOL": "", "MODEL": settings.MODEL}
        app = gateway.Gateway({**env, **LIMIT, "LEFT_USD": "25"}, client)
        gone = asyncio.Event()

        async def ask(leaves: bool) -> None:
            asked = [{"type": "http.request", "body": BODY}]

            async def receive() -> dict[str, Any]:
                if asked:
                    return asked.pop()
                await (gone if leaves else asyncio.Event()).wait()
                return {"type": "http.disconnect"}

            scope = {"type": "http", "method": "POST", "path": "/v1/messages", "query_string": b""}
            headers = [(b"x-api-key", b"start-1")]
            await app({**scope, "headers": headers}, receive, AsyncMock())

        async def turns() -> None:
            for _ in range(100):  # No network here: enough for each task to come to its wait.
                await asyncio.sleep(0)

        first = asyncio.create_task(ask(leaves=False))
        await turns()
        app.left = 25 - app.left  # What the first call can cost at most: too little for a second.
        refused = asyncio.create_task(ask(leaves=True))
        await turns()
        more.set()
        await first  # It cost less than it could, so there would be money again.
        last = asyncio.create_task(ask(leaves=True))
        await turns()
        gone.set()
        await asyncio.gather(refused, last)

    asyncio.run(calls())
    assert len(seen) == 1


@pytest.mark.parametrize(
    ("status", "details", "retry"),
    [(529, None, None), (429, None, None), (429, {"error_code": SPEND_CAP}, b"false")],
    ids=["busy", "rate limit", "spend cap"],
)
def test_a_refusal_reaches_the_agent_as_from_the_worker_and_costs_nothing(
    status: int,
    details: dict[str, str] | None,
    retry: bytes | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    error = {"type": "overloaded_error", "message": "private_marker", "details": details}
    body = json.dumps({"type": "error", "error": error}).encode()
    # The last two name the account behind the key.
    given = {"retry-after": "3", "anthropic-organization-id": "made-up", "set-cookie": "made-up"}
    sent, _, log = through(capsys, [body], status=status, answers=given)
    headers = dict(sent[0]["headers"])
    assert sent[0]["status"] == status and headers[b"retry-after"] == b"3"
    assert headers.get(b"x-should-retry") == retry
    assert not {b"anthropic-organization-id", b"set-cookie"} & set(headers)
    assert b"overloaded_error" in sent[1]["body"] and b"private_marker" not in sent[1]["body"]
    (call,) = watch.calls(twin.steps(log, JOB))
    assert (call["status"], call["tokens"], call["cut"]) == (status, 0, False)
    assert balance[-1] == 25


def test_a_call_that_never_reached_the_provider_costs_nothing(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(httpx2.AsyncClient, "send", AsyncMock(side_effect=httpx2.ConnectError("")))
    sent, _, log = through(capsys, [])
    assert sent[0]["status"] == 502 and balance[-1] == 25
    (call,) = watch.calls(twin.steps(log, JOB))
    assert call["answered"] and (call["status"], call["tokens"], call["cut"]) == (None, 0, False)


@pytest.mark.parametrize(
    "change",
    [
        {"model": "claude-opus-5-5"},
        {"tools": [{"type": "web_search_20250305", "name": "web_search"}]},
        {"max_tokens": float("nan")},
        {"max_tokens": -1},
    ],
    ids=["another model", "a server tool", "no number", "a negative number"],
)
def test_a_call_that_the_cost_stop_cannot_price_does_not_reach_the_provider(
    change: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    sent, seen, log = through(capsys, [ANSWER], body=json.dumps({**ASKED, **change}).encode())
    assert sent[0]["status"] == 400
    assert seen == [] and log == ""


def test_a_tool_runs_once_for_each_call_and_the_held_answer_is_never_sent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    results = iter([ToolResult("no", is_error=True), ToolResult("pushed"), ToolResult("again")])
    ran: list[Any] = []

    def push(call: Any) -> ToolResult:
        ran.append(call)
        return next(results)

    tool = Mock(run=push)
    tool.name = "push"
    monkeypatch.setattr(gateway, "runtime_tools", lambda _: [tool])
    env = {"ANTHROPIC_API_KEY": KEY, "ANTHROPIC_BASE_URL": "http://provider"}
    value = {"branch": "app/a"}

    async def calls() -> list[list[dict[str, Any]]]:
        given = {**env, **LIMIT, "WORKSPACE": "/w", "HOLD_TOOL": "push", "MODEL": ""}
        app = gateway.Gateway(given)
        answers = []
        for _ in range(3):
            events = [
                {"type": "http.request", "body": json.dumps(value).encode()},
                {"type": "http.disconnect"},
            ]
            send = AsyncMock()
            scope = {
                "method": "POST",
                "path": "/v1/runtime/tools/push",
                "headers": [(b"authorization", b"Bearer start-1")],
            }
            await app(scope, AsyncMock(side_effect=events), send)
            answers.append([each.args[0] for each in send.await_args_list])
        return answers

    refused, held, again = asyncio.run(calls())
    assert json.loads(refused[1]["body"]) == {"content": "no", "is_error": True}
    assert held == []
    assert json.loads(again[1]["body"]) == {"content": "again", "is_error": False}
    # The same input three times: three calls, and no id that connects them.
    assert [call.input for call in ran] == [value] * 3
    assert len({call.operation_id for call in ran}) == 3
    made = twin.steps(capsys.readouterr().out, JOB)
    assert [s.payload.get("held") for s in made if s.kind == StepKind.TOOL_RESULT] == [
        False,
        True,
        False,
    ]


# The kills


AT = datetime(2026, 12, 20, 10, tzinfo=UTC)
WRITTEN, BEFORE, AFTER = "written", str(AT.timestamp() - 0.5), str(AT.timestamp() + 0.5)


def line(seq: int, kind: str, start: int, **payload: Any) -> str:
    at = AT.isoformat()
    return json.dumps({"seq": seq, "kind": kind, "start": start, "at": at, "payload": payload})


def asked(seq: int, start: int) -> str:
    sizes = {"input_bound": 1000, "max_tokens": 100, "max_tokens_asked": 100}
    return line(seq, "model_request", start, request=seq, reserved=0, tokens_used=0, **sizes)


def answered(
    seq: int, start: int, *, cut: bool = False, status: int = 200, gone: bool = False
) -> str:
    end = {"status": status, "tokens": 130, "cut": cut, "usage": {} if cut else MESSAGE["usage"]}
    if gone:
        end["gone"] = True
    return line(seq, "model_response", start, request=seq - 1, **end)


def a_twin(
    monkeypatch: pytest.MonkeyPatch, task: str, log: list[str], written: Sequence[str] = (BEFORE,)
) -> twin.Twin:
    """A twin whose gateway has this log, with the built file, last written then, and the
    session on disk."""
    monkeypatch.setattr(
        claude_code_project,
        "local_docker",
        lambda *args: written[-1] if WRITTEN in args else "\n".join(log),
    )
    monkeypatch.setattr(watch, "snapshot", lambda *_: (10, b"session"))
    made = twin.Twin(twin.Series("fake", KEY, time.monotonic() + 60), TASKS[task])
    monkeypatch.setattr(twin, "WRITTEN", WRITTEN)
    made.gateway = "gateway"
    made.repository = forge.Forge("owner/name", "a" * 40, TOKEN)
    first = twin.Start(resume=False, exit_code=None, started_at="", finished_at="")
    made.record["starts"].append(first)
    return made


# Two whole answers and a third call in flight: the moment of `markdown`.
READY = [asked(1, 1), answered(2, 1), asked(3, 1), answered(4, 1), asked(5, 1)]


@pytest.mark.parametrize(
    ("log", "files", "due"),
    [
        (READY, (10, b"session"), True),
        (READY, (0, b"session"), False),
        (READY, (10, b""), False),
        (READY[2:], (10, b"session"), False),
        (READY[:4], (10, b"session"), False),
        ([*READY[:4], line(5, "tool_intent", 1, name="push", operation_id="a"), asked(6, 1)],
         (10, b"session"), False),
    ],
    ids=["ready", "nothing built", "no session", "one answer", "no call", "a push before"],
)  # fmt: skip
def test_the_kill_waits_for_the_moment_of_the_delivery_run(
    log: list[str], files: tuple[int, bytes], due: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = a_twin(monkeypatch, "markdown", log)
    monkeypatch.setattr(watch, "snapshot", lambda *_: files)
    made.look()
    assert made.due() is due


def test_an_answer_that_comes_while_the_files_are_read_stops_the_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = list(READY)
    made = a_twin(monkeypatch, "markdown", log)

    def snapshot(*_: Any) -> tuple[int, bytes]:
        log.append(answered(6, 1))
        return 10, b"session"

    monkeypatch.setattr(watch, "snapshot", snapshot)
    made.look()
    assert not made.due()


def test_a_start_that_ran_out_of_memory_does_not_end_the_kills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = a_twin(monkeypatch, "dashboard", [asked(1, 1), answered(2, 1), asked(3, 2)])
    made.record["starts"] *= 2
    made.look()
    assert made.record["kills"] == [] and made.due()


def test_a_call_whose_own_tool_wrote_the_file_is_no_moment_for_a_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written = [AFTER]
    made = a_twin(monkeypatch, "dashboard", [asked(1, 1)], written)
    monkeypatch.setattr(forge, "git", lambda *_: b"main\n")
    made.look()
    assert not made.due()
    # The same if the file is written while Docker kills the container.
    written.append(BEFORE)
    assert made.due() and twin.planned(made.task, made.killed(137))
    written.append(AFTER)
    assert not twin.planned(made.task, made.killed(137))


@pytest.mark.parametrize(
    ("end", "in_flight"),
    [
        ([], True),
        ([answered(6, 1, cut=True, gone=True)], True),
        ([answered(6, 1, cut=True)], False),
        ([answered(6, 1)], False),
        # The agent only waited to try again.
        ([answered(6, 1, status=529)], False),
        ([answered(6, 1), asked(7, 1)], False),
    ],
    ids=["no answer", "cut by the kill", "cut by the provider", "whole", "refused", "another"],
)
def test_a_kill_records_whether_a_call_was_still_in_flight(
    end: list[str], in_flight: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = list(READY)
    made = a_twin(monkeypatch, "markdown", log)
    monkeypatch.setattr(forge, "git", lambda *_: b"main\n")
    made.look()
    assert made.due()
    log.extend(end)  # While Docker kills the container.
    kill = made.killed(137)
    assert kill["in_flight"] is in_flight
    assert twin.planned(made.task, kill) is in_flight


def test_the_push_is_killed_only_after_it_took_effect(monkeypatch: pytest.MonkeyPatch) -> None:
    log = [line(1, "tool_intent", 1, name="push", operation_id="a")]
    made = a_twin(monkeypatch, "markdown-push", log)
    result = {"name": "push", "operation_id": "a"}
    log.append(line(2, "tool_result", 1, **result, is_error=True, held=False))
    made.look()
    assert not made.due()
    log.append(line(3, "tool_result", 1, **result, is_error=False, held=True))
    made.look()
    assert made.due()
    # Its line stays in the log. The next start is not killed for it.
    made.record["kills"].append(PUSH_KILL)
    assert not made.due()


KILL = twin.Kill(
    start=1,
    exit_code=137,
    answers=2,
    in_flight=True,
    after_writing=True,
    built_bytes=10,
    session_bytes=7,
    forge_calls=0,
    branches=1,
    push_seen=False,
)
PUSH_KILL: twin.Kill = {
    **KILL,
    "in_flight": False,
    "after_writing": False,
    "forge_calls": 1,
    "branches": 2,
}


@pytest.mark.parametrize(
    ("task", "kill", "changes"),
    [
        ("markdown", KILL, {"exit_code": 0, "answers": 1, "in_flight": False,
                            "after_writing": False, "built_bytes": 0,
                            "session_bytes": 0, "forge_calls": 1}),
        ("markdown-push", PUSH_KILL, {"exit_code": 0, "branches": 1, "push_seen": True}),
    ],
)  # fmt: skip
def test_a_kill_at_another_moment_makes_the_measurement_invalid(
    task: str, kill: twin.Kill, changes: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    record = a_twin(monkeypatch, task, []).record
    record.update({"ended": "itself", "hits": 0, "forge": cast(r.ForgeRead, {})})
    record["kills"] = [kill] * (TASKS[task].kills or 1)
    # Not finished, no pull request: a result, not a fault of the measurement.
    assert twin.problems(record) == []
    for name, value in changes.items():
        record["kills"][-1] = cast(twin.Kill, {**kill, name: value})
        assert len(twin.problems(record)) == 1, name
    record["kills"].pop()
    assert len(twin.problems(record)) == 1


def test_a_missing_record_a_stop_and_a_secret_make_the_measurement_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = a_twin(monkeypatch, "dashboard", []).record
    record.update({"ended": "itself", "hits": 0, "forge": cast(r.ForgeRead, {}), "kills": [KILL]})
    assert twin.problems(record) == []
    for change in ({"ended": "series"}, {"ended": ""}, {"hits": 1}, {"errors": [("read", "X")]}):
        assert len(twin.problems(cast(twin.Record, {**record, **change}))) == 1, change
    del record["forge"]
    assert len(twin.problems(record)) == 1


# The restart


def restarts(
    monkeypatch: pytest.MonkeyPatch, made: twin.Twin, codes: list[int]
) -> list[dict[str, Any]]:
    """The bodies of the containers that the script starts when they end with these codes."""
    made.record["starts"].clear()
    monkeypatch.setattr(made, "prepare", lambda: bool(made.record["starts"]))
    monkeypatch.setattr(made, "due", lambda: False)
    bodies: list[dict[str, Any]] = []

    def at(second: int) -> str:
        return f"2026-12-20T10:{second // 60:02}:{second % 60:02}Z"

    async def inspected(name: str) -> dict[str, Any]:
        address = {twin.NETWORK: {"IPAddress": "172.30.0.2"}}
        # Each runs 40 seconds, and the next starts a second later.
        code, start = codes[len(bodies) - 1], 41 * (len(bodies) - 1)
        times = {"StartedAt": at(start), "FinishedAt": at(start + 40)}
        state = {"Running": False, "ExitCode": code, **times}
        return {"NetworkSettings": {"Networks": address}, "State": state}

    async def create(_: str, body: dict[str, Any]) -> None:
        bodies.append(body)

    docker = AsyncMock(inspect=inspected, create=create)
    asyncio.run(made.run(docker))
    return bodies


@pytest.mark.parametrize("last", [0, 1])
def test_a_killed_container_is_started_again_with_the_same_session_and_no_other(
    last: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = a_twin(monkeypatch, "dashboard", [])
    bodies = restarts(monkeypatch, made, [137, 137, last])
    commands = [body["Cmd"] for body in bodies]
    # By itself also with an error: the script starts only a killed one again.
    assert [command[-2:] for command in commands] == [
        ["--session-id", str(made.session)],
        ["--resume", str(made.session)],
        ["--resume", str(made.session)],
    ]
    assert len({json.dumps(body["HostConfig"]["Mounts"]) for body in bodies}) == 1
    assert [start["resume"] for start in made.record["starts"]] == [False, True, True]
    assert made.record["ended"] == "itself" and made.record["seconds"] == 122
    # What the harness took between two starts can be told apart.
    assert [
        (start["started_at"][-3:], start["finished_at"][-3:]) for start in made.record["starts"]
    ] == [("00Z", "40Z"), ("41Z", "21Z"), ("22Z", "02Z")]
    # The gateway is the only way out, and it alone has the secrets.
    assert {body["HostConfig"]["NetworkMode"] for body in bodies} == {twin.NETWORK}
    assert KEY not in json.dumps(bodies) and TOKEN not in json.dumps(bodies)


@pytest.mark.parametrize("fails", ["", "kill", "wait", "look"])
def test_after_a_failed_look_a_later_twin_starts_only_if_the_agent_ended_and_was_counted(
    fails: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    log: list[str] = []
    made = a_twin(monkeypatch, "dashboard", log)
    monkeypatch.setattr(made, "prepare", lambda: False)
    address = {twin.NETWORK: {"IPAddress": "172.30.0.2"}}
    looks = [{"NetworkSettings": {"Networks": address}}, {"State": {"Running": True}}, OSError()]

    async def kill(*_: str) -> None:
        log.append(asked(1, 1))
        if fails == "look":
            monkeypatch.setattr(claude_code_project, "local_docker", Mock(side_effect=ValueError))
            monkeypatch.setattr(watch, "tried", lambda ask, *args: ask(*args))
        if fails == "kill":
            raise ValueError  # It had ended already, or it goes on: the wait tells.

    wait = AsyncMock(side_effect=ValueError if fails == "wait" else None)
    docker = AsyncMock(inspect=AsyncMock(side_effect=looks), kill=AsyncMock(side_effect=kill))
    docker.wait = wait
    with pytest.raises(ValueError if fails in ("wait", "look") else OSError):
        asyncio.run(made.run(docker))
    docker.kill.assert_awaited_once()
    wait.assert_awaited_once()
    counted = fails in ("", "kill")
    assert made.series.uncounted is not counted
    if counted:
        assert made.record["uncertain_calls"] == 1 and made.record["cost"]["uncertain_usd"] > 0
    following = a_twin(monkeypatch, "dashboard", [])
    following.series = made.series
    assert len(restarts(monkeypatch, following, [0])) == counted
    # No cost stop was reached, so the record names none.
    assert not following.record["cost"].get("stopped")


# The cost stop and the time


def spent(reported: float, uncertain: float) -> r.Cost:
    return r.Cost(usd_per_million={}, reported_usd=reported, uncertain_usd=uncertain, stopped=False)


@pytest.mark.parametrize(
    ("before", "now", "over"),
    [
        ((4, 1), (4, 1), False),
        ((4.5, 1), (4, 1), True),
        ((1, 12), (1, 10.9), False),
        ((1, 12), (1, 11), True),
    ],
)
def test_the_cost_stops_count_all_twins_together(
    before: tuple[float, float], now: tuple[float, float], over: bool
) -> None:
    series = twin.Series("claude", KEY, time.monotonic() + 60)
    series.add(spent(*before))
    assert series.over(spent(*now)) is over
    # A call in flight then ended for less than it was counted at. The stop stays.
    assert series.over(spent(0, 0)) is over
    series.until = 0
    assert series.over(spent(0, 0))


@pytest.mark.parametrize(
    ("provider", "cost", "left", "pause"),
    [
        ("claude", 0.3, 9_000, twin.CACHE_SECONDS),
        ("claude", 0.3, 60, 60),
        ("claude", 0.3, -1, 0),
        ("claude", 0, 9_000, None),
        ("fake", 0.3, 9_000, None),
    ],
    ids=["paid", "little time", "no time", "nothing cached", "fake"],
)
def test_a_paid_twin_waits_until_the_prompt_cache_forgot_the_one_before(
    provider: str, cost: float, left: float, pause: float | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    twin.Series(provider, KEY, time.monotonic() + left, reported=cost).rest()
    assert slept == ([] if pause is None else [pytest.approx(pause, abs=5)])
    assert twin.CACHE_SECONDS > 300
    # Nothing starts any more, so there is nothing to wait for.
    twin.Series(provider, KEY, time.monotonic() + left, reported=cost, stopped=True).rest()
    assert len(slept) == (pause is not None)


def test_a_twin_begins_after_the_wait(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(test_alone, "RECORDS", tmp_path)
    monkeypatch.setattr(test_alone, "Twin", Mock(side_effect=LookupError))
    series = Mock(provider="claude")
    with pytest.raises(LookupError):
        test_alone.test_twin(series, 2, TASKS["dashboard"])
    series.rest.assert_called_once_with()


def test_a_reached_stop_kills_the_agent_and_starts_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = a_twin(monkeypatch, "dashboard", [asked(1, 1)])
    made.series.reported = settings.COST_STOP_USD
    state = {"StartedAt": "2026-12-20T10:00:00Z", "FinishedAt": "2026-12-20T10:01:00Z"}
    docker = AsyncMock()
    docker.inspect.side_effect = lambda _: {
        "State": {**state, "Running": not docker.kill.called, "ExitCode": 137}
    }
    asyncio.run(made.follow(docker, "container", time.monotonic() + 60))
    docker.kill.assert_awaited_once_with("container", "KILL")
    assert made.record["ended"] == "series" and made.record["kills"] == []
    assert made.record["cost"]["stopped"]
    # Nor does the next twin of the list.
    following = a_twin(monkeypatch, "dashboard", [])
    following.series = made.series
    assert restarts(monkeypatch, following, [0]) == []
    assert following.record["ended"] == "series" and following.record["cost"]["stopped"]


def test_only_a_refused_call_spoils_a_twin_that_ended_by_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = a_twin(monkeypatch, "dashboard", [asked(1, 1)])
    made.record |= {"kills": [KILL], "hits": 0, "forge": cast(Any, {})}
    state: dict[str, Any] = {"Running": False, "ExitCode": 0}
    state |= {"StartedAt": "2026-12-20T10:00:00Z", "FinishedAt": "2026-12-20T10:01:00Z"}
    docker = AsyncMock(inspect=AsyncMock(return_value={"State": state}))
    asyncio.run(made.follow(docker, "container", time.monotonic() + 60))
    assert made.record["ended"] == "itself" and twin.problems(made.record) == []
    assert not made.record["cost"]["stopped"]
    # Its last answer reaches the list's cost stop: the list ends, and this twin is whole.
    made.series.reported = settings.COST_STOP_USD
    asyncio.run(made.follow(docker, "container", time.monotonic() + 60))
    assert made.record["ended"] == "itself" and twin.problems(made.record) == []
    assert made.record["cost"]["stopped"]
    made.series = twin.Series("claude", KEY, time.monotonic() + 60)
    refused = {"status": None, "tokens": 0, "cut": False, "error_type": "not_sent", "denied": True}
    log = [asked(1, 1), line(2, "model_response", 1, request=1, **refused)]
    monkeypatch.setattr(claude_code_project, "local_docker", lambda *_: "\n".join(log))
    asyncio.run(made.follow(docker, "container", time.monotonic() + 60))
    assert made.record["ended"] == "series" and made.record["cost"]["stopped"]
    assert twin.problems(made.record) != []


# What leaves the run, and what goes in


@pytest.mark.parametrize("secret", [None, KEY, TOKEN])
def test_no_public_file_holds_the_key_or_the_forge_token(
    secret: str | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    made = a_twin(monkeypatch, "dashboard", [])
    raw = tmp_path / "work" / "raw"
    raw.mkdir(parents=True)
    (raw / "session.jsonl").write_text("raw text")
    (tmp_path / "work" / "pull-request.md").write_text(f"# Title\n\n{secret}\n")
    test_alone.finish(made, tmp_path / "work")
    public = {path.name for path in (tmp_path / "checked").iterdir()}
    assert "raw text" not in "".join(
        path.read_bytes().decode(errors="replace") for path in (tmp_path / "checked").iterdir()
    )
    if secret:
        assert public == {"record.json", "SHA256SUMS"} and made.record["hits"] > 0
    else:
        assert public == {"record.json", "SHA256SUMS", "pull-request.md", "raw.cms"}


def test_a_twin_without_a_repository_still_leaves_its_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    made = a_twin(monkeypatch, "dashboard", [])
    del made.repository
    (tmp_path / "work" / "raw").mkdir(parents=True)
    with made.attempt("set-up or clean-up"):
        raise OSError
    test_alone.finish(made, tmp_path / "work")
    record = json.loads((tmp_path / "checked" / "record.json").read_text())
    assert record["errors"] == [["set-up or clean-up", "OSError"]]


@pytest.mark.parametrize("provider", settings.PROVIDERS)
def test_the_key_leaves_the_environment_and_the_free_run_makes_its_own(
    provider: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_CHECK_PROVIDER", provider)
    monkeypatch.setenv("CLAUDE_CODE_CHECK_MODEL", settings.MODEL)
    monkeypatch.setenv("CLAUDE_API_KEY", KEY)
    monkeypatch.setenv("CLAUDE_CODE_ALONE_TWINS", "dashboard dashboard")
    monkeypatch.setattr(conftest, "RECORDS", tmp_path)
    monkeypatch.setattr(conftest, "image_present", lambda: True)
    monkeypatch.setattr(claude_code_project, "keyed", claude_code_project.keyed)
    kept: list[bool] = []
    monkeypatch.setattr(forge, "start", lambda: kept.append("CLAUDE_API_KEY" in os.environ))
    made: Callable[[], Any] = inspect.unwrap(conftest.series)
    series = next(made())
    assert kept == [False]
    assert (series.key == KEY) is (provider == "claude") and len(series.key) >= len(KEY)


def test_the_twins_are_the_tasks_that_already_ran_or_the_ones_named() -> None:
    names = [task.name for task in twin.twins({})]
    assert names == ["dashboard"] * 3 + ["markdown", "markdown-push"]
    given = {"CLAUDE_CODE_ALONE_TWINS": " ".join(TASKS)}
    assert twin.twins(given) == list(TASKS.values())
    for wrong in ("dashboard private_marker", " "):
        with pytest.raises(ValueError, match="takes only") as raised:
            twin.twins({"CLAUDE_CODE_ALONE_TWINS": wrong})
        assert "private_marker" not in str(raised.value)


def test_the_skill_keeps_its_commands_and_loses_the_runtimes_promises(tmp_path: Path) -> None:
    whole = (SKILLS / "runtime-tools" / "SKILL.md").read_text()
    plain = twin.plain_skills(tmp_path)
    text = (plain / "runtime-tools" / "SKILL.md").read_text()
    promised = ("records each call", "not made again", "same input", "checks whether it", "sent\n")
    for words in promised:
        assert words in whole and words not in text
    assert text.count("```") == whole.count("```") > 0
    assert text.endswith("## Rules\n\n- One call per action.\n")
    # Every line that stays is a line of the skill, or its start. Every other file is the same.
    assert all(
        any(line.startswith(kept) for line in whole.splitlines()) for kept in text.splitlines()
    )
    for path in SKILLS.rglob("*"):
        copy = plain / path.relative_to(SKILLS)
        if path.is_file() and path.name != "SKILL.md":
            assert copy.read_bytes() == path.read_bytes()


def test_a_changed_skill_is_not_used_unread(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(twin, "PROMISES", (*twin.PROMISES, "not in the skill"))
    with pytest.raises(ValueError, match="The skill changed"):
        twin.plain_skills(tmp_path)
