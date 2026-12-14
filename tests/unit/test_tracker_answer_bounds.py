"""What create_issue reads of a tracker's answer, what it sends, and what its result repeats.

A broken or hostile tracker can answer with a body of any size, at any pace.
The tool reads a list page up to MAX_ANSWER bytes and any other answer up
to MAX_ONE, into one buffer. The create's answer is under its deadline; a
lookup answer waits TIMEOUT for each read, and READ_WITHIN for its body. It
asks for each answer uncompressed and refuses one sent compressed before its
body is read. Each is an answer that is not an issue. The body it sends is
at most MAX_BODY bytes as JSON at its longest, so a page of 50 issues it
opened always reads. The result repeats the call's title, cut to a fixed length.
"""

import asyncio
import gzip
import json
import logging
import socket
import threading
import time
import tracemalloc
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest

from fake_tracker.app import create_app
from runtime.tools import trackers
from runtime.tools.base import CheckOutcome, ToolCall, ToolResult
from runtime.tools.create_issue import (
    BODY_TEXT,
    MAX_BODY,
    REFUSED_ANSWER_LINE,
    TITLE_IN_RESULT,
    create_issue_tool,
    json_bytes,
)
from runtime.tools.trackers import (
    MAX_ANSWER,
    MAX_ONE,
    FakeTracker,
    GiteaTracker,
    TooSlow,
    marked,
    read,
    read_async,
)

URL, OPERATION, BOT = "http://tracker.test", "job-1:toolu_1", "bot"
CALL = ToolCall(Path("unused"), {"title": "CI is red", "body": "b"}, OPERATION, 1)
CREATED = ToolResult("created issue 1: CI is red")
TRACKERS: dict[str, Any] = {
    "fake": FakeTracker(URL),
    "gitea": GiteaTracker(URL, "owner/repo", "token123"),
}
# The issue each tracker lists for the call, without its title.
ISSUES: dict[str, dict[str, Any]] = {
    "fake": {"id": 1, "operation_id": OPERATION},
    "gitea": {"number": 1, "body": marked("b", OPERATION), "user": {"login": BOT}},
}
# Bytes in one chunk of a stream made as it is read.
CHUNK = 64 * 1024
TEN_MB = 10_000_000


def which(request: httpx2.Request) -> str:
    if request.method == "POST":
        return "create"
    return "user" if request.url.path.endswith("/user") else "list"


def good(kind: str, what: str) -> bytes:
    """A good answer of a tracker of `kind` to `what`."""
    if what == "user":
        return json.dumps({"login": BOT}).encode()
    issue = {**ISSUES[kind], "title": "t"}
    return json.dumps([issue] if what == "list" else issue).encode()


class Titled(httpx2.SyncByteStream, httpx2.AsyncByteStream):
    """A good answer whose title runs to `size` bytes, made as it is read. Counts what was read."""

    def __init__(self, kind: str, what: str, size: int) -> None:
        start = json.dumps(ISSUES[kind])[:-1] + ', "title": "'
        self.head, self.tail = start.encode(), b'"}'
        if what == "list":
            self.head, self.tail = b"[" + self.head, self.tail + b"]"
        self.size = size
        self.read = 0

    def chunks(self) -> Iterator[bytes]:
        yield self.head
        for start in range(0, self.size, CHUNK):
            yield b"x" * min(CHUNK, self.size - start)
        yield self.tail

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self.chunks():
            self.read += len(chunk)
            yield chunk

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks():
            self.read += len(chunk)
            yield chunk


class Unread(httpx2.SyncByteStream, httpx2.AsyncByteStream):
    """A compressed body that records whether anything read it."""

    def __init__(self, body: bytes) -> None:
        self.body = gzip.compress(body)
        self.read = False

    def __iter__(self) -> Iterator[bytes]:
        self.read = True
        yield self.body

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.read = True
        yield self.body


class Shaped:
    """A tracker of either kind whose answers can be replaced, by what they answer."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.bodies: dict[str, bytes | httpx2.SyncByteStream] = {}
        self.headers: dict[str, dict[str, str]] = {}
        self.status: dict[str, int] = {}
        self.seen: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.seen.append(request)
        what = which(request)
        status = self.status.get(what, 201 if what == "create" else 200)
        headers = {"X-Total-Count": "1", **self.headers.get(what, {})}
        body = self.bodies.get(what, good(self.kind, what))
        if isinstance(body, bytes):
            return httpx2.Response(status, content=body, headers=headers)
        return httpx2.Response(status, stream=body, headers=headers)

    def nothing_listed(self) -> None:
        self.bodies["list"] = b"[]"
        self.headers["list"] = {"X-Total-Count": "0"}

    def tool(self) -> Any:
        return create_issue_tool(TRACKERS[self.kind], transport=httpx2.MockTransport(self))


def padded(body: bytes, size: int) -> bytes:
    """`body` with spaces after it, to `size` bytes: the same JSON."""
    return body + b" " * (size - len(body))


each_tracker = pytest.mark.parametrize("kind", TRACKERS)


@each_tracker
def test_a_10_mb_title_in_the_answers_is_a_failed_result_read_no_further_than_the_bound(
    kind: str,
) -> None:
    tracker = Shaped(kind)
    created, listed = Titled(kind, "create", TEN_MB), Titled(kind, "list", TEN_MB)
    tracker.bodies.update(create=created, list=listed)
    result = tracker.tool().run(CALL)
    # Plain values: on a failure pytest would print the whole text.
    failed, length = result.is_error, len(result.content)
    assert failed
    assert length < 200
    assert "TooLong" in result.content
    # The lookup asked too, and read no further than its bound either.
    assert 0 < created.read <= MAX_ONE + CHUNK
    assert 0 < listed.read <= MAX_ANSWER + CHUNK


@each_tracker
@pytest.mark.parametrize("size", [MAX_ONE, MAX_ONE + 1], ids=["at", "past"])
def test_a_created_answer_of_the_bound_is_read_and_one_past_it_is_not_an_issue(
    kind: str, size: int
) -> None:
    """One issue: a bound far below a list page's."""
    tracker = Shaped(kind)
    tracker.bodies["create"] = padded(good(kind, "create"), size)
    tracker.nothing_listed()
    result = tracker.tool().run(CALL)
    if size == MAX_ONE:
        assert result == CREATED
    else:
        assert result.is_error
        assert result.content.startswith("the tracker's answer was not an issue: TooLong")


CHECKED = [("fake", "list"), ("gitea", "list"), ("gitea", "user")]
# A list page's bound, and the token's user's: one user, far below a page.
BOUNDS = {"list": MAX_ANSWER, "user": MAX_ONE}


@pytest.mark.parametrize(("kind", "what"), CHECKED)
@pytest.mark.parametrize("past", [0, 1], ids=["at", "past"])
def test_a_checked_answer_of_the_bound_is_read_and_one_past_it_is_unknown(
    kind: str, what: str, past: int
) -> None:
    tracker = Shaped(kind)
    tracker.bodies[what] = padded(good(kind, what), BOUNDS[what] + past)
    answer = tracker.tool().check(CALL)
    assert answer == (CheckOutcome.UNKNOWN if past else CREATED)


@pytest.mark.parametrize(("kind", "what"), [("fake", "create"), ("gitea", "create"), *CHECKED])
def test_an_answer_sent_compressed_is_refused_before_its_body_is_read(kind: str, what: str) -> None:
    tracker = Shaped(kind)
    body = Unread(good(kind, what))
    tracker.bodies[what] = body
    tracker.headers[what] = {"Content-Encoding": "gzip"}
    if what == "create":
        tracker.nothing_listed()
        result = tracker.tool().run(CALL)
        assert result.is_error
        assert result.content.startswith("the tracker's answer was not an issue: Encoded")
    else:
        assert tracker.tool().check(CALL) is CheckOutcome.UNKNOWN
    assert not body.read


@each_tracker
def test_every_request_asks_for_an_uncompressed_answer(kind: str) -> None:
    tracker = Shaped(kind)
    built = tracker.tool()
    assert built.run(CALL) == CREATED
    assert built.check(CALL) == CREATED
    assert len(tracker.seen) >= 2
    assert {request.headers.get("Accept-Encoding") for request in tracker.seen} == {"identity"}


@pytest.mark.parametrize(
    ("size", "shown"),
    [
        (TITLE_IN_RESULT, "T" * TITLE_IN_RESULT),
        (TITLE_IN_RESULT + 1, "T" * TITLE_IN_RESULT + "..."),
        (TEN_MB, "T" * TITLE_IN_RESULT + "..."),
    ],
    ids=["at", "past", "10-mb"],
)
@each_tracker
def test_the_title_in_the_result_is_cut_past_a_fixed_length(
    kind: str, size: int, shown: str
) -> None:
    """The title is the call's own, sent whole. Only the result cuts it."""
    tracker = Shaped(kind)
    call = ToolCall(Path("unused"), {"title": "T" * size, "body": "b"}, OPERATION, 1)
    built = tracker.tool()
    ran, checked = built.run(call), built.check(call)
    assert (ran.content, ran.is_error) == (f"created issue 1: {shown}", False)
    assert ran == checked
    sent = json.loads(tracker.seen[0].content)["title"]
    assert len(sent) == size


class Dripped(httpx2.SyncByteStream, httpx2.AsyncByteStream):
    """`body` in chunks of `size` bytes, `pause` seconds apart."""

    def __init__(self, body: bytes, size: int, pause: float = 0.0) -> None:
        self.body, self.size, self.pause = body, size, pause
        self.read = 0

    def chunks(self) -> Iterator[bytes]:
        for start in range(0, len(self.body), self.size):
            if self.pause:
                time.sleep(self.pause)
            chunk = self.body[start : start + self.size]
            self.read += len(chunk)
            yield chunk

    def __iter__(self) -> Iterator[bytes]:
        yield from self.chunks()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks():
            yield chunk


def served(stream: Any, status: int = 200) -> httpx2.MockTransport:
    return httpx2.MockTransport(lambda request: httpx2.Response(status, stream=stream))


def read_both(transport: httpx2.MockTransport, which: str, limit: int) -> trackers.Answer:
    """One answer through `read` or `read_async`."""
    if which == "sync":
        with httpx2.Client(base_url=URL, transport=transport) as http:
            return read(http, "GET", "/x", wanted=200, limit=limit)

    async def through() -> trackers.Answer:
        async with httpx2.AsyncClient(base_url=URL, transport=transport) as http:
            return await read_async(http, "GET", "/x", wanted=200, limit=limit)

    return asyncio.run(through())


# 256 KiB sent two bytes at a time: 131,072 chunks. Held as a list of
# chunks, about 5.5 MiB; in one buffer, the bytes and one copy.
SMALL_CHUNKS = 256 * 1024
HELD_AT_MOST = 2 * 1024 * 1024


@pytest.mark.parametrize("which", ["sync", "async"])
def test_an_answer_in_two_byte_chunks_holds_about_its_bytes(
    which: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # This test guards memory, not time: the time bound has its own tests.
    monkeypatch.setattr(trackers, "READ_WITHIN", 600.0)
    body = b"x" * SMALL_CHUNKS
    stream = Dripped(body, 2)
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        answer = read_both(served(stream), which, MAX_ANSWER)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert answer.content == body
    assert peak < HELD_AT_MOST


@pytest.mark.parametrize("which", ["sync", "async"])
def test_an_answer_not_read_within_the_time_is_given_up(
    which: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trackers, "READ_WITHIN", 0.2)
    stream = Dripped(b"[" + b" " * 98 + b"]", 5, pause=0.05)
    with pytest.raises(TooSlow):
        read_both(served(stream), which, MAX_ANSWER)
    # Given up after about 0.2 s of 1.0 s.
    assert stream.read < 100


class LateEnd(httpx2.SyncByteStream, httpx2.AsyncByteStream):
    """`body` at once, and the end of the stream `pause` seconds later."""

    def __init__(self, body: bytes, pause: float) -> None:
        self.body, self.pause = body, pause

    def __iter__(self) -> Iterator[bytes]:
        yield self.body
        time.sleep(self.pause)

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.body
        await asyncio.sleep(self.pause)


@pytest.mark.parametrize("which", ["sync", "async"])
def test_an_answer_whose_stream_ends_late_is_given_up(
    which: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every byte of the body in time is not enough: the end is late."""
    monkeypatch.setattr(trackers, "READ_WITHIN", 0.2)
    with pytest.raises(TooSlow):
        read_both(served(LateEnd(b"[]", 1.0)), which, MAX_ANSWER)


@each_tracker
def test_a_late_answer_is_not_an_issue_and_a_late_lookup_cannot_tell(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trackers, "READ_WITHIN", 0.2)
    tracker = Shaped(kind)
    created = Dripped(padded(good(kind, "create"), 100), 5, pause=0.05)
    listed = Dripped(padded(good(kind, "list"), 100), 5, pause=0.05)
    tracker.bodies.update(create=created, list=listed)
    result = tracker.tool().run(CALL)
    assert result.is_error
    assert result.content.startswith("the tracker's answer was not an issue: TooSlow")
    assert created.read < 100
    assert listed.read < 100


class Loopback:
    """A tracker on a loopback port: each answer's parts, each sent after its pause.

    `answers` maps what a request asks (`which`) to the parts of its answer.
    The network stand-in hands over a whole answer at once; this one can be
    late in its headers, or go silent within its body.
    """

    def __init__(self, answers: dict[str, list[tuple[float, bytes]]]) -> None:
        self.answers = answers
        self.asked: list[str] = []
        # Parts sent, by what was asked.
        self.sent: dict[str, int] = {}
        self.done = threading.Event()
        self.server = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.server.getsockname()[1]}"
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self) -> None:
        while True:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self.answer, args=(connection,), daemon=True).start()

    def answer(self, connection: socket.socket) -> None:
        with connection:
            head = b""
            while b"\r\n\r\n" not in head:
                if not (data := connection.recv(65536)):
                    return
                head += data
            method, path = head.decode("latin-1").split(" ")[:2]
            what = "create" if method == "POST" else ("user" if path.endswith("/user") else "list")
            self.asked.append(what)
            for pause, part in self.answers[what]:
                if self.done.wait(pause):
                    return
                try:
                    connection.sendall(part)
                except OSError:
                    return
                self.sent[what] = self.sent.get(what, 0) + 1

    def close(self) -> None:
        self.done.set()
        self.server.close()


def http_answer(status: str, body: bytes, *headers: str) -> tuple[bytes, bytes]:
    """The head and the body of an answer, apart."""
    lines = [f"HTTP/1.1 {status}", f"Content-Length: {len(body)}", "X-Total-Count: 1"]
    # One request per connection: the next one finds its own answers.
    lines += ["Connection: close", *headers]
    return ("\r\n".join(lines) + "\r\n\r\n").encode(), body


def at(kind: str, url: str) -> Any:
    """A tracker of `kind` at `url`."""
    return FakeTracker(url) if kind == "fake" else GiteaTracker(url, "owner/repo", "token123")


def whole(status: str, body: bytes) -> list[tuple[float, bytes]]:
    """An answer sent at once."""
    return [(0.0, b"".join(http_answer(status, body)))]


# Header lines of a late create answer, one every 0.3 s: 6 s in all.
LATE_LINES = 20


@each_tracker
def test_a_create_answer_with_late_headers_is_given_up_at_the_deadline(kind: str) -> None:
    """The create's deadline covers the whole answer, its headers too, not only its body."""
    head, body = http_answer("201 Created", good(kind, "create"))
    status_line = head.index(b"\r\n") + 2
    dripped = [(0.0, head[:status_line])] + [(0.3, b"X-Late: 1\r\n")] * LATE_LINES
    dripped.append((0.0, head[status_line:] + body))
    loop = Loopback(
        {
            "create": dripped,
            "user": whole("200 OK", good(kind, "user")),
            "list": whole("200 OK", b"[]"),
        }
    )
    try:
        result = create_issue_tool(at(kind, loop.url), create_within=2.0).run(CALL)
    finally:
        loop.close()
    assert result.content.startswith("the tracker did not answer within 2 s")
    assert result.is_error
    # Given up within the headers: the status line went out, the body did not.
    assert loop.asked[0] == "create"
    assert 1 <= loop.sent.get("create", 0) <= LATE_LINES


@pytest.mark.parametrize("where", ["before-headers", "within-body"])
@each_tracker
def test_a_lookup_answer_that_goes_silent_ends_at_the_read_timeout(
    kind: str, where: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each read of a lookup answer, its headers too, waits at most the client's timeout."""
    monkeypatch.setattr(trackers, "TIMEOUT", 0.3)
    head, body = http_answer("200 OK", good(kind, "list"))
    if where == "before-headers":
        silent = [(1.5, head + body)]
    else:
        silent = [(0.0, head + body[:1]), (1.5, body[1:])]
    loop = Loopback({"user": whole("200 OK", good(kind, "user")), "list": silent})
    tracker = at(kind, loop.url)
    try:
        with tracker.client(None) as http, pytest.raises(httpx2.ReadTimeout):
            tracker.find(http, OPERATION)
    finally:
        loop.close()


@each_tracker
def test_each_step_of_a_lookup_request_waits_at_most_10_s_and_its_answer_10_s(kind: str) -> None:
    """The bounds the late and silent answers here run with patched small."""
    with at(kind, URL).client(None) as http:
        assert http.timeout == httpx2.Timeout(10.0)
    assert trackers.READ_WITHIN == 10.0


def chunked_head(*headers: str) -> bytes:
    """The head of a list answer with no length: its body chunked, or up to the close."""
    lines = ["HTTP/1.1 200 OK", "X-Total-Count: 1", "Connection: close", *headers]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


@pytest.mark.parametrize("end", ["last-chunk", "close"])
@each_tracker
def test_a_lookup_answer_whose_end_is_late_cannot_tell_and_logs_it(
    kind: str, end: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The issue's whole entry in time, the end of the answer 1.5 s later: not an issue."""
    monkeypatch.setattr(trackers, "READ_WITHIN", 0.5)
    caplog.set_level(logging.WARNING, logger="runtime.tools")
    body = good(kind, "list")
    if end == "last-chunk":
        chunk = f"{len(body):x}\r\n".encode() + body + b"\r\n"
        late = [(0.0, chunked_head("Transfer-Encoding: chunked") + chunk), (1.5, b"0\r\n\r\n")]
    else:
        late = [(0.0, chunked_head() + body), (1.5, b"")]
    loop = Loopback({"user": whole("200 OK", good(kind, "user")), "list": late})
    check = create_issue_tool(at(kind, loop.url)).check
    assert check is not None
    try:
        answer = check(CALL)
    finally:
        loop.close()
    assert answer is CheckOutcome.UNKNOWN
    refused = [r for r in caplog.records if r.getMessage() == REFUSED_ANSWER_LINE]
    assert [getattr(r, "error_type", None) for r in refused] == ["TooSlow"]


# The fields of every log record, and those the capture adds.
RECORD_FIELDS = {*logging.makeLogRecord({}).__dict__, "message", "asctime"}


@pytest.mark.parametrize("case", ["too-long", "compressed", "late"])
@each_tracker
def test_a_lookup_answer_refused_logs_one_line_with_its_type_only(
    kind: str, case: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="runtime.tools")
    tracker = Shaped(kind)
    if case == "too-long":
        tracker.bodies["list"] = padded(good(kind, "list"), MAX_ANSWER + 1)
    elif case == "compressed":
        tracker.bodies["list"] = gzip.compress(good(kind, "list"))
        tracker.headers["list"] = {"Content-Encoding": "gzip"}
    else:
        monkeypatch.setattr(trackers, "READ_WITHIN", 0.2)
        tracker.bodies["list"] = Dripped(padded(good(kind, "list"), 100), 5, pause=0.05)
    assert tracker.tool().check(CALL) is CheckOutcome.UNKNOWN
    (line,) = [r for r in caplog.records if r.getMessage() == REFUSED_ANSWER_LINE]
    kinds = {"too-long": "TooLong", "compressed": "Encoded", "late": "TooSlow"}
    assert getattr(line, "error_type", None) == kinds[case]
    # Nothing of the answer and no address: the record holds the line and the type.
    assert (line.msg, line.args, line.exc_info) == (REFUSED_ANSWER_LINE, (), None)
    assert set(line.__dict__) - RECORD_FIELDS == {"error_type"}
    assert URL.removeprefix("http://") not in json.dumps(line.__dict__, default=str)


@each_tracker
def test_a_redirect_is_not_followed(kind: str) -> None:
    hosts: list[str] = []

    def elsewhere(request: httpx2.Request) -> httpx2.Response:
        hosts.append(request.url.host)
        if request.url.path.endswith("/user"):
            return httpx2.Response(200, json={"login": BOT})
        return httpx2.Response(
            307, headers={"Location": f"http://elsewhere.test{request.url.path}"}
        )

    built: Any = create_issue_tool(TRACKERS[kind], transport=httpx2.MockTransport(elsewhere))
    assert built.run(CALL).is_error
    assert built.check(CALL) is CheckOutcome.UNKNOWN
    assert set(hosts) == {"tracker.test"}


@each_tracker
def test_a_refusal_is_answered_from_its_status_with_its_body_unread(kind: str) -> None:
    tracker = Shaped(kind)
    body = Titled(kind, "create", TEN_MB)
    tracker.bodies["create"] = body
    tracker.status["create"] = 422
    result = tracker.tool().run(CALL)
    assert (result.content, result.is_error) == ("the tracker answered 422", True)
    assert body.read == 0


@each_tracker
def test_a_lookup_page_of_another_status_is_not_read_and_cannot_tell(
    kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The status alone says the lookup cannot tell: a body past the page bound is not read."""
    caplog.set_level(logging.WARNING, logger="runtime.tools")
    tracker = Shaped(kind)
    body = Titled(kind, "list", TEN_MB)
    tracker.bodies["list"] = body
    tracker.status["list"] = 500
    assert tracker.tool().check(CALL) is CheckOutcome.UNKNOWN
    assert body.read == 0
    # Not refused for its size: the line for an answer refused is not logged.
    assert [r for r in caplog.records if r.getMessage() == REFUSED_ANSWER_LINE] == []


# A character of each width as the body bound counts it, and the control
# characters that Python's encoder writes in 2 bytes and others in 6.
WIDTHS = {
    "lt": "<",
    "quote": '"',
    "u2028": "\u2028",
    "control": "\x01",
    "bs": "\b",
    "ff": "\f",
    "nl": "\n",
    "cr": "\r",
    "tab": "\t",
}


def test_each_control_character_of_a_body_counts_at_its_longest_escape() -> None:
    """`\\u0000` to `\\u001f`: 6 bytes each, however an encoder writes it."""
    assert [json_bytes(chr(code)) for code in range(0x20)] == [6] * 0x20


@pytest.mark.parametrize("char", WIDTHS.values(), ids=WIDTHS)
@pytest.mark.parametrize("past", [0, 1], ids=["at", "past"])
def test_a_body_is_sent_up_to_its_bound_as_json(char: str, past: int) -> None:
    width = {"<": 1, '"': 2, "\u2028": 3}.get(char, 6)
    assert json_bytes(char) == width
    body = char * (MAX_BODY // width + past)
    tracker = Shaped("gitea")
    result = tracker.tool().run(
        ToolCall(Path("unused"), {"title": "t", "body": body}, OPERATION, 1)
    )
    if past:
        assert (result.content, result.is_error) == (BODY_TEXT, True)
        assert tracker.seen == []
    else:
        assert result == ToolResult("created issue 1: t")


@each_tracker
def test_the_check_takes_a_found_issue_whatever_the_size_of_the_calls_body(kind: str) -> None:
    """The operation id is the call's own: a call sent before the body cap is recovered."""
    call = ToolCall(
        Path("unused"), {"title": "CI is red", "body": "x" * (MAX_BODY + 1)}, OPERATION, 1
    )
    tracker = Shaped(kind)
    built = tracker.tool()
    assert built.run(call).content == BODY_TEXT
    assert built.check(call) == CREATED


def test_the_fake_tracker_answers_a_create_at_the_bound_of_non_ascii_text_within_its_bound() -> (
    None
):
    """The fake writes UTF-8 as Gitea does, not an ASCII escape of 6 bytes a character."""
    app = create_app({})
    asked: list[str] = []

    async def counted(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            asked.append(f"{scope['method']} {scope['path']}")
        await app(scope, receive, send)

    body = "\u00e9" * (MAX_BODY // 2)
    assert json_bytes(body) == MAX_BODY
    network: Any = httpx2.ASGITransport(app=counted)
    built = create_issue_tool(FakeTracker("http://fake-tracker"), transport=network)
    result = built.run(ToolCall(Path("unused"), {"title": "t", "body": body}, OPERATION, 1))
    assert result == ToolResult("created issue 1: t")
    assert asked == ["POST /issues"]


# Gitea's other fields of one list entry: 1,209 bytes on 28.4.0 in the lab,
# taken as 4 KiB for longer names, URLs and labels.
GITEA_FIELDS = 4096
# A title as long as Gitea keeps it, of the widest character.
WIDEST_TITLE = "\x01" * 255


def written(text: str) -> str:
    """`text` inside a JSON string at its longest: each control character as `\\uXXXX`.

    `<`, `>`, `&`, U+2028 and U+2029 as they are: so Gitea 28.4.0 writes them.
    """
    return "".join(
        f"\\u{ord(char):04x}" if char < " " else f"\\{char}" if char in '"\\' else char
        for char in text
    )


def listed(number: int, body: str) -> str:
    """One list entry, its title and body written at their longest."""
    fields = {"number": number, "user": {"login": BOT}, "fields": "x" * GITEA_FIELDS}
    start = json.dumps(fields, ensure_ascii=False)[:-1]
    return f'{start}, "title": "{written(WIDEST_TITLE)}", "body": "{written(body)}"}}'


# Each character a body can be made of at the bound, at its longest.
LONGEST = {**WIDTHS, "gt": ">", "amp": "&", "u2029": "\u2029", "backslash": "\\"}


@pytest.mark.parametrize("char", LONGEST.values(), ids=LONGEST)
def test_a_page_of_50_issues_the_tool_opened_reads_at_their_largest(char: str) -> None:
    """Each body at the bound, written at its longest, not by Python's encoder."""
    at_bound = char * (MAX_BODY // json_bytes(char))
    entries = [
        listed(number, marked(at_bound, f"job-{number}:{'f' * 160}")) for number in range(50, 1, -1)
    ]
    entries.append(listed(1, marked(at_bound, OPERATION)))
    page = f"[{','.join(entries)}]".encode()
    # Plain values: on a failure pytest would print the whole page.
    size = len(page)
    assert size <= MAX_ANSWER
    tracker = Shaped("gitea")
    tracker.bodies["list"] = page
    tracker.headers["list"] = {"X-Total-Count": "50"}
    assert tracker.tool().check(CALL) == CREATED
