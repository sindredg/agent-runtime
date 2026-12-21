"""A large JSON request keeps its wire semantics and its own parser."""

import asyncio
import json
import sys
import time
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal

import httpx2
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.types import Message, Receive, Scope, Send

from runtime.api import parse_body, parse_route
from runtime.api.app import create_app
from runtime.api.body import BODY_READ_SECONDS, MAX_BODY_BYTES, BodyLimit
from runtime.api.models import Answer, JobSubmission, ValidationAnswer
from runtime.api.parse_route import LARGE_BODY
from runtime.config import ApiConfig

CONFIG = ApiConfig(
    database_url="postgresql+asyncpg://unused/unused",
    default_token_budget=1000,
    default_timeout_seconds=60,
    host="127.0.0.1",
    port=8000,
    allowed_hosts=("localhost",),
)


@pytest.mark.parametrize(
    ("path", "wire", "media", "status"),
    [
        ("/jobs", b"null", "application/json", 422),
        ("/jobs", b"{}", None, 422),
        ("/jobs", b"{}", "application/form-data", 422),
        ("/jobs", b"{}", "Application/vendor+JSON; charset=utf-8", 422),
        ("/jobs", b"\xff", "application/json", 400),
        ("/jobs/bad/approve", b"{]", "application/json", 422),
        ("/jobs/bad/deny", b'{"question":0}', "application/json", 422),
        ("/jobs/bad/approve", b'{"question":0,"question":3}', "application/json", 422),
        ("/jobs/bad/cancel", b"invalid", "application/json", 422),
    ],
)
def test_large_and_small_requests_answer_alike(
    path: str, wire: bytes, media: str | None, status: int
) -> None:
    client = TestClient(create_app(CONFIG), base_url="http://localhost")
    headers = {"content-type": media} if media else {}
    small = client.post(path, content=wire, headers=headers)
    large = client.post(path, content=wire.ljust(LARGE_BODY), headers=headers)
    assert (large.status_code, small.status_code) == (status, status)
    assert large.json() == small.json()


def test_typed_success_preserves_the_stored_spec() -> None:
    served = create_app(CONFIG)

    @served.post("/echo")
    async def echo(body: JobSubmission) -> str:
        return json.dumps(body.spec())

    body = (
        rb'{"prompt":"ok","files":{"a":"\udfff"},'
        b'"scope":[{"host":"LAB.example","ports":["443",80]}]}'
    )
    client = TestClient(served, base_url="http://localhost")
    headers = {"content-type": "application/json"}
    small = client.post("/echo", content=body, headers=headers)
    large = client.post("/echo", content=body.ljust(LARGE_BODY), headers=headers)
    assert small.status_code == large.status_code == 200
    assert small.json() == large.json()
    assert json.loads(large.json())["scope"] == [{"host": "lab.example", "ports": [80, 443]}]


@pytest.mark.parametrize("model", [Answer, JobSubmission])
def test_refusal_marker_cannot_reach_a_handler(model: type[Answer | JobSubmission]) -> None:
    marker = ValidationAnswer(detail=[], errors=1)
    with pytest.raises(ValidationError):
        model.model_validate(marker, from_attributes=True)


def test_only_typed_json_at_the_threshold_uses_a_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    async def record(raw: bytes, model: Any) -> Any:
        calls.append(len(raw))
        return {}

    monkeypatch.setattr(parse_route, "_parse", record)
    served = create_app(CONFIG)

    @served.post("/other")
    async def other(request: Request) -> Any:
        return await request.json()

    client = TestClient(served, base_url="http://localhost")
    headers = {"content-type": "application/json"}
    for length in (LARGE_BODY - 1, LARGE_BODY):
        client.post("/jobs", content=b"{}".ljust(length), headers=headers)
    client.post("/other", content=b"{}".ljust(LARGE_BODY), headers=headers)
    client.post("/jobs", content=b"{}".ljust(LARGE_BODY))
    assert calls == [256 * 1024]


def test_encoder_bounds_the_whole_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parse_body, "MAX_BODY_BYTES", 16)
    assert len(parse_body.encode(["a" * 12])) == 16
    with pytest.raises(ValueError, match="exceeds"):
        parse_body.encode(["a" * 13])


def test_refusal_frame_contains_only_clipped_diagnostics() -> None:
    raw = json.dumps({"prompt": "", "files": {"./" + "a" * 1000: "private-content"}}).encode()
    tag, refusal = parse_body.parse(raw, JobSubmission)
    assert tag == "refusal"
    assert refusal["errors"] == len(refusal["detail"]) == 2
    assert all(set(item) == {"msg", "loc", "type"} for item in refusal["detail"])
    wire = parse_body.encode([tag, refusal])
    assert b"private-content" not in wire
    assert len(wire) < 2048


# The child marks three objects inside the real decoder. After the first two,
# wait for the health request to advance. All waits have a deadline.
MARK_OBJECTS = """
import json, runpy, socket, sys, time
sock = socket.socket(socket.AF_UNIX)
sock.settimeout(10)
sock.connect(sys.argv.pop(1))
loads = json.loads
count = 0
def mark(obj):
    global count
    count += 1
    if count in (1, 32, 63):
        sock.sendall(f'{time.monotonic_ns()}\\n'.encode())
        if count < 63:
            assert sock.recv(1) == b'+'
    return obj
json.loads = lambda raw: loads(raw, object_hook=mark)
runpy.run_module("runtime.api.parse_body", run_name="__main__")
"""


def test_health_completes_during_a_real_decode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        address = str(tmp_path / "marks")
        spawn = asyncio.create_subprocess_exec
        connected = asyncio.get_running_loop().create_future()

        def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            connected.set_result((reader, writer))

        async def marked(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
            return await spawn(
                sys.executable, "-I", "-B", "-c", MARK_OBJECTS, address, args[-1], **kwargs
            )

        monkeypatch.setattr(asyncio, "create_subprocess_exec", marked)
        served = create_app(CONFIG)
        times = []

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            async def observe(message: Message) -> None:
                if scope["path"] == "/healthz" and message["type"] == "http.response.start":
                    times.append(time.monotonic_ns())
                    reader, writer = await connected
                    writer.write(b"+")
                    times.append(int(await reader.readline()))
                await send(message)

            await served(scope, receive, observe)

        async with (
            await asyncio.start_unix_server(accept, address),
            asyncio.timeout(15),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://localhost"
            ) as client,
        ):
            body = (
                b'{"scope":['
                + b",".join([b'{"host":"a"}'] * 63)
                + b'],"system":"'
                + b"s" * LARGE_BODY
                + b'"}'
            )
            parse = asyncio.create_task(
                client.post("/jobs", content=body, headers={"content-type": "application/json"})
            )
            reader, writer = await connected
            times.append(int(await reader.readline()))
            health = await client.get("/healthz")
            assert health.json() == {"status": "ok"}
            times.append(time.monotonic_ns())
            writer.write(b"+")
            times.append(int(await reader.readline()))
            assert (await parse).status_code == 422
            writer.close()
            await writer.wait_closed()
        assert len(times) == 5 and all(a < b for a, b in pairwise(times))

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["spawning", "running"])
def test_cancellation_holds_the_slot_and_bytes_until_reap(
    monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    async def run() -> None:
        served = create_app(CONFIG)
        capacity = 2 * LARGE_BODY
        admitted = BodyLimit(served, budget=capacity)
        spawning, allow_spawn, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
        processes: list[asyncio.subprocess.Process] = []
        attempts = 0
        spawn = asyncio.create_subprocess_exec

        class ObservedLock(asyncio.Lock):
            async def acquire(self) -> Literal[True]:
                if self.locked():
                    waiting.set()
                return await super().acquire()

        served.state.parse_slot = ObservedLock()

        async def delayed(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
            nonlocal attempts
            attempts += 1
            if phase == "spawning":
                spawning.set()
                await allow_spawn.wait()
            child = await spawn(*args, **kwargs)
            processes.append(child)
            if phase == "running":
                spawning.set()
                await allow_spawn.wait()
            return child

        monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed)
        async with (
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=admitted), base_url="http://localhost"
            ) as client,
            asyncio.timeout(15),
        ):

            def post() -> asyncio.Task[httpx2.Response]:
                return asyncio.create_task(
                    client.post(
                        "/jobs",
                        content=b"{}".ljust(LARGE_BODY),
                        headers={"content-type": "application/json"},
                    )
                )

            active = post()
            await spawning.wait()
            if phase == "running":
                assert len(processes) == 1 and processes[0].returncode is None
            queued = post()
            await waiting.wait()
            assert admitted.remaining == 0 and attempts == 1
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
            for _ in range(2):
                active.cancel()
                await asyncio.sleep(0)
                assert not active.done()
                assert served.state.parse_slot.locked()
                assert admitted.remaining == LARGE_BODY
            allow_spawn.set()
            with pytest.raises(asyncio.CancelledError):
                await active
            assert len(processes) == 1 and processes[0].returncode == 0
            assert admitted.remaining == capacity and not served.state.parse_slot.locked()
            assert (await post()).status_code == 422

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["exit", "malformed", "over", "timeout", "spawn"])
def test_child_failure_is_fixed_and_the_next_parse_runs(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    spawn = asyncio.create_subprocess_exec
    children: list[asyncio.subprocess.Process] = []
    original_limit = MAX_BODY_BYTES
    original_seconds = BODY_READ_SECONDS
    attempts = 0

    async def first_fails(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if failure == "spawn":
                raise OSError("private diagnostic")
            statement = {
                "exit": "sys.exit(1)",
                "malformed": "print('private diagnostic')",
                "over": "print('[\"null\"]')",
                "timeout": "time.sleep(3)",
            }[failure]
            args = (
                sys.executable,
                "-I",
                "-B",
                "-c",
                "import sys,time;sys.stdin.buffer.read();" + statement,
            )
        child = await spawn(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", first_fails)
    if failure == "over":
        monkeypatch.setattr(parse_route, "MAX_BODY_BYTES", len(b'["null"]'))
    if failure == "timeout":
        monkeypatch.setattr(parse_route, "BODY_READ_SECONDS", 0.1)
    client = TestClient(create_app(CONFIG), base_url="http://localhost")
    headers = {"content-type": "application/json"}
    body = b"{}".ljust(LARGE_BODY)
    response = client.post("/jobs", content=body, headers=headers)
    assert response.status_code == 503
    assert response.json() == {"detail": "the request body parser is unavailable"}
    assert all(child.returncode is not None for child in children)
    if failure == "timeout":
        assert children[0].returncode == -9
    monkeypatch.setattr(parse_route, "MAX_BODY_BYTES", original_limit)
    monkeypatch.setattr(parse_route, "BODY_READ_SECONDS", original_seconds)
    assert client.post("/jobs", content=body, headers=headers).status_code == 422


def test_child_receives_only_the_fixed_command_and_empty_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawn = asyncio.create_subprocess_exec
    commands = []

    async def observe(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        commands.append((args, kwargs["env"], kwargs["close_fds"]))
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe)
    raw = b'{"question":3}'
    result = asyncio.run(parse_route._parse(raw, Answer))
    assert result == Answer(question=3)
    assert commands == [
        ((sys.executable, "-I", "-B", "-m", "runtime.api.parse_body", "Answer"), {}, True)
    ]


def test_reader_accepts_an_exact_limit_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    wire = b'["model",{"question":3}]'
    monkeypatch.setattr(parse_route, "MAX_BODY_BYTES", len(wire))
    assert asyncio.run(parse_route._exchange(b'{"question":3}', Answer)) == wire
