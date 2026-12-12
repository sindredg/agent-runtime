"""What create_issue reads of a tracker's answer, and what its result repeats.

A broken or hostile tracker can answer with a body of any size. The tool
reads at most MAX_ANSWER bytes of each answer, asks for it uncompressed,
and refuses one sent compressed before its body is read. Each is an answer
that is not an issue. The result repeats the call's title, cut to a fixed length.
"""

import gzip
import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest

from runtime.tools.base import CheckOutcome, ToolCall, ToolResult
from runtime.tools.create_issue import TITLE_IN_RESULT, create_issue_tool
from runtime.tools.trackers import MAX_ANSWER, FakeTracker, GiteaTracker, marked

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
        self.seen: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.seen.append(request)
        what = which(request)
        status = 201 if what == "create" else 200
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
    # The lookup asked too, and read no further than the bound either.
    assert 0 < created.read <= MAX_ANSWER + CHUNK
    assert 0 < listed.read <= MAX_ANSWER + CHUNK


@each_tracker
@pytest.mark.parametrize("size", [MAX_ANSWER, MAX_ANSWER + 1], ids=["at", "past"])
def test_a_created_answer_of_the_bound_is_read_and_one_past_it_is_not_an_issue(
    kind: str, size: int
) -> None:
    tracker = Shaped(kind)
    tracker.bodies["create"] = padded(good(kind, "create"), size)
    tracker.nothing_listed()
    result = tracker.tool().run(CALL)
    if size == MAX_ANSWER:
        assert result == CREATED
    else:
        assert result.is_error
        assert result.content.startswith("the tracker's answer was not an issue: TooLong")


CHECKED = [("fake", "list"), ("gitea", "list"), ("gitea", "user")]


@pytest.mark.parametrize(("kind", "what"), CHECKED)
@pytest.mark.parametrize("size", [MAX_ANSWER, MAX_ANSWER + 1], ids=["at", "past"])
def test_a_checked_answer_of_the_bound_is_read_and_one_past_it_is_unknown(
    kind: str, what: str, size: int
) -> None:
    tracker = Shaped(kind)
    tracker.bodies[what] = padded(good(kind, what), size)
    answer = tracker.tool().check(CALL)
    assert answer == (CREATED if size == MAX_ANSWER else CheckOutcome.UNKNOWN)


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
