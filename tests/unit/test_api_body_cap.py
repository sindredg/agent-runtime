"""A request body over the cap is refused with 413 before it is parsed.

The cap is set from the largest valid `POST /jobs` body: every field at its
limit, every character at its longest JSON escape.
"""

import asyncio
import contextlib
import json
import tracemalloc
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from starlette.types import Message

from runtime.api import body as body_module
from runtime.api.app import create_app
from runtime.api.body import MAX_BODY_BYTES, BodyLimit
from runtime.api.bounds import MAX_TIMEOUT_SECONDS
from runtime.api.models import JobSubmission
from runtime.api.parse_body import encode
from runtime.config import ApiConfig
from runtime.scope import MAX_PORTS, MAX_TARGETS, Target
from runtime.spec import (
    MAX_FILES_BYTES,
    MAX_FILES_ENTRIES,
    MAX_GATED_TOOLS,
    MAX_TEXT_LENGTH,
    MAX_TOOL_NAME_LENGTH,
)

CONFIG = ApiConfig(
    database_url="postgresql+asyncpg://unused/unused",
    default_token_budget=1000,
    default_timeout_seconds=60,
    host="127.0.0.1",
    port=8000,
    allowed_hosts=("localhost", "127.0.0.1"),
)
# Bytes between the largest valid body and the cap, at most.
SLACK = 1024 * 1024


def escaped(text: str) -> str:
    """Every UTF-16 unit of `text` as `\\uXXXX`: the longest way JSON can write it."""
    units = text.encode("utf-16-be")
    return "".join("\\u" + units[i : i + 2].hex() for i in range(0, len(units), 2))


def string(text: str) -> str:
    return '"' + escaped(text) + '"'


def repeated(text: str, count: int) -> str:
    return '"' + escaped(text) * count + '"'


def obj(pairs: list[tuple[str, str]]) -> str:
    return "{" + ",".join(string(key) + ":" + value for key, value in pairs) + "}"


def array(items: list[str]) -> str:
    return "[" + ",".join(items) + "]"


def host(i: int) -> str:
    """A host name of 253 characters, the longest a target takes, one per `i`."""
    first = chr(ord("a") + i % 26) + chr(ord("a") + i // 26)
    return ".".join([first + "a" * 61, "b" * 63, "c" * 63, "d" * 61])


def largest_body() -> bytes:
    """The largest valid body, with every field given and no whitespace between tokens.

    An agent job: it takes `system`, `scope` and `needs_approval`, which a
    `claude_code` job does not, and those weigh far more than its `skills`,
    sent as `null`. A character outside the Basic Multilingual Plane takes
    12 bytes, as an escaped pair. A byte of `files` takes 6 at most, as
    `\\u0001`. A port is taken as a string too, 32 bytes with its escapes.
    Not counted: numbers padded with zeros and repeated keys (see the API page).
    """
    wide = "\U0001f600"
    names = [f"{i:04d}" for i in range(MAX_FILES_ENTRIES)]
    left, extra = divmod(MAX_FILES_BYTES - sum(len(n) for n in names), len(names))
    files = [(n, repeated("\x01", left + (i < extra))) for i, n in enumerate(names)]
    ports = array([string(str(65535 - j)) for j in range(MAX_PORTS)])
    scope = [obj([("host", string(host(i))), ("ports", ports)]) for i in range(MAX_TARGETS)]
    gated = [repeated(chr(0x10000 + i), MAX_TOOL_NAME_LENGTH) for i in range(MAX_GATED_TOOLS)]
    return obj(
        [
            ("kind", string("agent")),
            ("prompt", repeated(wide, MAX_TEXT_LENGTH)),
            ("system", repeated(wide, MAX_TEXT_LENGTH)),
            ("model", repeated(wide, 200)),
            ("files", obj(files)),
            ("scope", array(scope)),
            ("needs_approval", array(gated)),
            ("skills", "null"),
            ("token_budget", str(2**63 - 1)),
            ("timeout_seconds", str(MAX_TIMEOUT_SECONDS)),
        ]
    ).encode()


def test_the_largest_valid_body_is_just_under_the_cap() -> None:
    body = largest_body()

    submission = JobSubmission.model_validate_json(body)
    assert (len(submission.prompt), len(submission.files)) == (MAX_TEXT_LENGTH, MAX_FILES_ENTRIES)
    assert submission.scope is not None
    assert set(submission.scope[0].ports or ()) == set(range(65535, 65535 - MAX_PORTS, -1))
    # Every field is given: a new one fails here until the body has it.
    assert len(encode(["model", submission.model_dump()])) <= MAX_BODY_BYTES
    parsed = json.loads(body)
    assert set(parsed) == set(JobSubmission.model_fields)
    assert set(parsed["scope"][0]) == set(Target.model_fields)
    assert MAX_BODY_BYTES - SLACK < len(body) <= MAX_BODY_BYTES


def client() -> TestClient:
    # The lifespan, which connects to the database, does not run.
    return TestClient(create_app(CONFIG), base_url="http://127.0.0.1:8000")


def test_a_job_body_one_byte_over_the_cap_is_413() -> None:
    body = b"{}" + b" " * (MAX_BODY_BYTES - 1)

    response = client().post("/jobs", content=body, headers={"content-type": "application/json"})

    assert len(body) == MAX_BODY_BYTES + 1
    assert response.status_code == 413
    assert response.json() == {"detail": f"the request body is over {MAX_BODY_BYTES} bytes"}


def test_a_job_body_at_the_cap_is_parsed() -> None:
    """`{}` and spaces: parsed and refused for its missing prompt, not for its size."""
    body = b"{}" + b" " * (MAX_BODY_BYTES - 2)

    response = client().post("/jobs", content=body, headers={"content-type": "application/json"})

    assert len(body) == MAX_BODY_BYTES
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "prompt"]


class Inner:
    """An application that records what it was handed."""

    def __init__(self) -> None:
        self.bodies: list[bytes] = []

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        message = await receive()
        self.bodies.append(message["body"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})


def call(
    chunks: list[bytes], *, length: int | bytes | None = None, limit: int = 10
) -> tuple[Inner, int, int]:
    """Run BodyLimit over a request sent as `chunks`: the app, the status and the reads.

    A `length` given as bytes is sent as it is.
    """
    inner = Inner()
    declared = str(length).encode() if isinstance(length, int) else length
    headers = [] if declared is None else [(b"content-length", declared)]
    messages = [
        {"type": "http.request", "body": chunk, "more_body": i < len(chunks) - 1}
        for i, chunk in enumerate(chunks)
    ]
    reads = 0
    sent: list[Message] = []

    async def receive() -> Message:
        nonlocal reads
        reads += 1
        return messages.pop(0)

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/jobs", "headers": headers}
    asyncio.run(BodyLimit(inner, limit=limit)(scope, receive, send))
    return inner, sent[0]["status"], reads


@pytest.mark.parametrize("chunks", [[b"x" * 11], [b"xxxx", b"xxxx", b"xxx"], [b"", b"x" * 11]])
def test_a_body_without_a_length_is_counted_and_refused_one_byte_over(chunks: list[bytes]) -> None:
    inner, status, _ = call(chunks)
    assert (status, inner.bodies) == (413, [])


@pytest.mark.parametrize("chunks", [[b"x" * 10], [b"xxxx", b"xxxx", b"xx"], [b""]])
def test_a_body_at_the_limit_reaches_the_app_whole(chunks: list[bytes]) -> None:
    inner, status, _ = call(chunks)
    assert (status, inner.bodies) == (200, [b"".join(chunks)])


def test_a_declared_length_over_the_limit_is_refused_before_the_body_is_read() -> None:
    inner, status, reads = call([b"x" * 11], length=11)
    assert (status, inner.bodies, reads) == (413, [], 0)


def test_a_declared_length_at_the_limit_is_read() -> None:
    inner, status, reads = call([b"x" * 10], length=10)
    assert (status, inner.bodies, reads) == (200, [b"x" * 10], 1)


@pytest.mark.parametrize(
    "length",
    [b"9" * 4301, b"100", b"0" * 4301 + b"11"],
    ids=["4301 digits", "one digit more than the limit", "zeros then over"],
)
def test_a_length_with_more_digits_than_the_limit_is_refused_unread(length: bytes) -> None:
    """`int()` refuses more than 4300 digits: such a length is not converted."""
    inner, status, reads = call([b"x" * 11], length=length)
    assert (status, inner.bodies, reads) == (413, [], 0)


@pytest.mark.parametrize("length", [b"0000000010", b"0" * 4301 + b"10"])
def test_a_length_with_leading_zeros_at_the_limit_is_read(length: bytes) -> None:
    inner, status, reads = call([b"x" * 10], length=length)
    assert (status, inner.bodies, reads) == (200, [b"x" * 10], 1)


@pytest.mark.parametrize("length", [b"0", b"0000"])
def test_a_length_of_zero_is_read(length: bytes) -> None:
    inner, status, reads = call([b""], length=length)
    assert (status, inner.bodies, reads) == (200, [b""], 1)


@pytest.mark.parametrize("length", [b"1e3", b"-1", b"0x10", b"\xd9\xa1", b"+11", b"1_1", b" 11 "])
def test_a_length_that_is_not_digits_is_passed_over_and_the_body_counted(length: bytes) -> None:
    """The server refuses such a length first; past it, the count still holds.

    `int()` takes `+11`, `1_1` and ` 11 ` as 11: they are still passed over.
    """
    over, over_status, _ = call([b"x" * 6, b"x" * 5], length=length)
    within, within_status, _ = call([b"x" * 10], length=length)
    assert (over_status, over.bodies, within_status, within.bodies) == (413, [], 200, [b"x" * 10])


def test_a_client_that_leaves_mid_body_is_not_answered_and_its_buffer_is_freed() -> None:
    size = 1024 * 1024
    inner = Inner()
    sent: list[Message] = []
    messages: list[Message] = [
        {"type": "http.request", "body": bytes(size), "more_body": True},
        {"type": "http.disconnect"},
    ]

    async def receive() -> Message:
        return messages.pop(0)

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/jobs", "headers": []}
    tracemalloc.start()
    try:
        start = tracemalloc.get_traced_memory()[0]
        asyncio.run(BodyLimit(inner, limit=2 * size)(scope, receive, send))
        held = tracemalloc.get_traced_memory()[0] - start
    finally:
        tracemalloc.stop()
    assert (inner.bodies, sent) == ([], [])
    assert held < size // 4


def through_the_api(
    method: str, path: str, *, host: bytes, length: int, stall: bool = False
) -> tuple[int | None, int]:
    """One request through the whole API: the status (None if none came) and the body reads.

    The body is sent in one piece unless `stall`: then one byte comes and the
    rest never does.
    """
    reads = 0
    sent: list[Message] = []

    async def receive() -> Message:
        nonlocal reads
        reads += 1
        if reads == 1:
            piece = b"x" * (1 if stall else length)
            return {"type": "http.request", "body": piece, "more_body": stall}
        await asyncio.Event().wait()
        raise AssertionError("never reached")

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", host), (b"content-length", str(length).encode())],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8000),
    }

    async def run() -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(create_app(CONFIG)(scope, receive, send), 5)

    asyncio.run(run())
    starts = [m["status"] for m in sent if m["type"] == "http.response.start"]
    return (starts[0] if starts else None), reads


def test_a_foreign_host_is_refused_before_a_body_over_the_cap_is_read() -> None:
    """The host check runs first: a body is never read for a name the API does not answer to."""
    assert through_the_api(
        "POST", "/jobs", host=b"rebound.example:8000", length=MAX_BODY_BYTES + 1
    ) == (400, 0)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/healthz"),
        ("POST", "/jobs/01a1d655-88bd-7468-afc4-5ca3a1947906/approve"),
        ("POST", "/jobs/01a1d655-88bd-7468-afc4-5ca3a1947906/cancel"),
        ("GET", "/no-such-route"),
    ],
)
def test_the_cap_holds_on_every_route(method: str, path: str) -> None:
    assert through_the_api(method, path, host=b"127.0.0.1:8000", length=MAX_BODY_BYTES + 1) == (
        413,
        0,
    )


def test_a_body_that_stops_coming_is_answered_408(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(body_module, "BODY_READ_SECONDS", 0.05)
    status, reads = through_the_api("POST", "/jobs", host=b"127.0.0.1:8000", length=100, stall=True)
    assert (status, reads) == (408, 2)


def test_the_read_bound_is_thirty_seconds() -> None:
    assert BodyLimit(Inner()).seconds == body_module.BODY_READ_SECONDS == 30.0


def test_a_body_in_small_pieces_is_held_once() -> None:
    """The pieces are not kept beside the whole body while the application runs."""
    size, piece = 1024 * 1024, 64
    held: list[int] = []
    left = size

    async def app(scope: Any, receive: Any, send: Any) -> None:
        held.append(tracemalloc.get_traced_memory()[0])
        assert len((await receive())["body"]) == size
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive() -> Message:
        nonlocal left
        count = min(piece, left)
        left -= count
        return {"type": "http.request", "body": bytes(count), "more_body": left > 0}

    async def send(message: Message) -> None:
        return None

    scope = {"type": "http", "method": "POST", "path": "/jobs", "headers": []}
    tracemalloc.start()
    try:
        start = tracemalloc.get_traced_memory()[0]
        asyncio.run(BodyLimit(app, limit=2 * size)(scope, receive, send))
    finally:
        tracemalloc.stop()
    assert held[0] - start < 1.25 * size


def test_aggregate_budget_survives_until_handler_returns() -> None:
    async def exercise() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def handler(scope: Any, receive: Any, send: Any) -> None:
            body = (await receive())["body"]
            if body == b"abc":
                entered.set()
                await release.wait()
            await send({"type": "http.response.start", "status": 200, "headers": []})

        app = BodyLimit(handler, limit=4, budget=4)

        async def request(*chunks: bytes) -> int:
            messages = iter(enumerate(chunks))

            async def receive() -> Message:
                index, chunk = next(messages)
                return {"type": "http.request", "body": chunk, "more_body": index + 1 < len(chunks)}

            sent: list[Message] = []

            async def send(message: Message) -> None:
                sent.append(message)

            await app({"type": "http", "headers": []}, receive, send)
            return int(sent[0]["status"])

        first = asyncio.create_task(request(b"abc"))
        await entered.wait()
        assert await request(b"x") == 200
        assert await request(b"x", b"y") == 503
        assert await request(b"") == 200
        release.set()
        assert await first == 200
        assert await request(b"x") == 200

    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


@pytest.mark.parametrize("exit_path", ["disconnect", "timeout", "cancel", "handler", "overflow"])
def test_aggregate_budget_returns_after_early_exit(exit_path: str) -> None:
    async def exercise() -> None:
        started = asyncio.Event()
        sent = []
        waiting = asyncio.Event()

        async def receive() -> Message:
            started.set()
            if exit_path in {"timeout", "cancel"}:
                await waiting.wait()
            if exit_path == "disconnect":
                return {"type": "http.disconnect"}
            return {"type": "http.request", "body": b"xxx" if exit_path == "overflow" else b"x"}

        async def handler(scope: Any, receive: Any, send: Any) -> None:
            raise ValueError("handler failed")

        async def send(message: Message) -> None:
            sent.append(message)

        seconds = 0 if exit_path == "timeout" else 30
        app = BodyLimit(handler, limit=2, budget=2, seconds=seconds)
        scope = {"type": "http", "headers": [(b"content-length", b"2")]}
        task = asyncio.create_task(app(scope, receive, send))
        await started.wait()
        if exit_path == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif exit_path == "handler":
            with pytest.raises(ValueError, match="handler failed"):
                await task
        else:
            await task
        assert app.remaining == 2
        if exit_path in {"timeout", "overflow"}:
            assert sent[0]["status"] == {"timeout": 408, "overflow": 413}[exit_path]

    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


def test_declared_capacity_reserved_before_receiving() -> None:
    async def exercise() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        app = BodyLimit(Inner(), limit=4, budget=4)
        statuses = []

        async def incoming() -> Message:
            started.set()
            await release.wait()
            return {"type": "http.request", "body": b"abcd"}

        async def unread() -> Message:
            pytest.fail("a declared body past the remaining budget must be refused unread")

        async def send(message: Message) -> None:
            if message["type"] == "http.response.start":
                statuses.append(message)

        def scope(size: bytes) -> Any:
            return {"type": "http", "headers": [(b"content-length", size)]}

        first = asyncio.create_task(app(scope(b"4"), incoming, send))
        await started.wait()
        await app(scope(b"1"), unread, send)
        assert statuses[0]["status"] == 503
        assert (b"connection", b"close") in statuses[0]["headers"]
        release.set()
        await first
        assert statuses[1]["status"] == 200

    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


def test_bodyless_health_check_at_the_default_body_budget() -> None:
    async def exercise() -> None:
        app = create_app(CONFIG)
        transport = httpx2.ASGITransport(app=app)

        async def upload(entered: asyncio.Event) -> AsyncIterator[bytes]:
            entered.set()
            await asyncio.Event().wait()
            yield b""

        async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            # Reserving the full budget twice also checks recovery after cancellation.
            for _ in range(2):
                entered = asyncio.Event()

                held = asyncio.create_task(
                    client.post(
                        "/jobs",
                        headers={"Content-Length": str(72 * 1024 * 1024)},
                        content=upload(entered),
                    )
                )
                try:
                    await entered.wait()
                    assert (await client.get("/healthz")).status_code == 200
                    extra = await client.post("/jobs", content=b"x")
                    assert (extra.status_code, extra.headers.get("connection")) == (503, "close")
                finally:
                    held.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await held

    asyncio.run(asyncio.wait_for(exercise(), timeout=5))
