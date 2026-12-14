"""The issue trackers that `create_issue` can open issues in.

Each tracker can create an issue that carries the call's operation id, and
find that issue again by the id. The fake tracker stores the id as a field.
Gitea has no such field, so the id goes into the issue's last body line, and
the lookup lists issues instead of searching (ADR 0019): those updated since
shortly before the call's intent, when the call has one (ADR 0054).

The request that creates an issue goes through a client of its own, one that
can be given up: the tool puts one deadline on the whole request (ADR 0025).

Every answer is asked uncompressed and read as a stream into one buffer:
a list page up to MAX_ANSWER bytes, any other answer up to MAX_ONE. The
create's whole answer, headers included, is under the tool's deadline. A
lookup answer waits at most TIMEOUT seconds for each read, and is given up
once its body, or the end of its stream, is still to come READ_WITHIN
seconds after the request.
An answer of another status than the one wanted is not read. One sent
compressed is refused before its body is read. An answer over its bound,
late or compressed is not an issue. Redirects are not followed.
"""

import json
import socket
import struct
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Protocol

import httpx2

from runtime.config import TrackerConfig

# Seconds of the lookup's client for each step of a request: the connect,
# each write, and each wait for bytes of the answer, its headers included.
TIMEOUT = 10.0
# Bytes of one list page. A page of Gitea's list holds 50 issues with their
# whole bodies: 50 that `create_issue` opened fit, each body at most its
# MAX_BODY, with room for Gitea's other fields.
MAX_ANSWER = 4 * 1024 * 1024
# Bytes of any other answer: the token's user, or one issue.
MAX_ONE = 128 * 1024
# Seconds to read one answer's body to the end of its stream, counted from
# before its request is sent. Looked at as each chunk arrives, and at the end.
READ_WITHIN = TIMEOUT
# Asked of every answer: a compressed chunk can grow far past MAX_ANSWER
# when it is decoded.
UNCOMPRESSED = {"Accept-Encoding": "identity"}

# What replaces the network in tests. It serves both kinds of client.
type Network = httpx2.MockTransport

# For the connection of a request that can be given up: closing it drops what
# the kernel has not sent yet, and resets the connection. Without it a
# request that was written but not delivered is sent again by the kernel
# after the close, for a minute or more, and can arrive long after it was
# given up. The option is the socket's, so a request that was answered ends
# with a reset too: a tracker may log one for each issue.
ABORTIVE_CLOSE = (socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))


def given_up_at_once(transport: Network | None) -> httpx2.AsyncBaseTransport:
    """The transport of a client whose request can be given up.

    A transport of its own does not go through a proxy named in the
    environment, which the client for reading does.
    """
    return transport or httpx2.AsyncHTTPTransport(socket_options=[ABORTIVE_CLOSE])


@dataclass(frozen=True, slots=True)
class Issue:
    number: int


class Refused(Exception):
    """The tracker answered a create request with an error status."""

    def __init__(self, status: int) -> None:
        super().__init__(f"the tracker answered {status}")
        self.status = status


class Unclear(Exception):
    """The tracker's answer does not say whether the issue exists."""


class TooLong(ValueError):
    """An answer over its bound: read no further, and not an issue."""


class TooSlow(ValueError):
    """An answer's body or its end still to come READ_WITHIN seconds after the request."""


class Encoded(ValueError):
    """An answer sent compressed although asked uncompressed: its body unread."""


@dataclass(frozen=True, slots=True)
class Answer:
    """The status, headers and body of one answer: in full within its bound, or unread."""

    status_code: int
    headers: httpx2.Headers
    content: bytes

    def json(self) -> Any:
        """The body as JSON. Raises ValueError."""
        return json.loads(self.content)


class _Body:
    """One answer's bytes, in one buffer. Raises TooLong past `limit`, TooSlow past the time."""

    def __init__(self, limit: int, started: float) -> None:
        # One buffer, not a list of chunks: an answer sent a byte at a time
        # holds its bytes, not an object per byte.
        self.buffer = bytearray()
        self.limit = limit
        self.deadline = started + READ_WITHIN

    def add(self, chunk: bytes) -> None:
        if len(self.buffer) + len(chunk) > self.limit:
            raise TooLong(f"an answer over {self.limit} bytes")
        self.buffer += chunk
        self._in_time()

    def answer(self, response: httpx2.Response) -> Answer:
        """The whole answer, once its stream has ended. Raises TooSlow if it ended late.

        The end, a last chunk, trailers or the close, can come long after
        the last byte of the body.
        """
        self._in_time()
        return Answer(response.status_code, response.headers, bytes(self.buffer))

    def _in_time(self) -> None:
        if time.monotonic() > self.deadline:
            raise TooSlow(f"an answer not read within {READ_WITHIN:g} s")


def _unread(response: httpx2.Response, wanted: int) -> Answer | None:
    """The answer, unread, when its status is not `wanted`. Raises Encoded for a compressed one.

    The status alone says what such an answer means: its body is not needed.
    """
    if response.status_code != wanted:
        return Answer(response.status_code, response.headers, b"")
    if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
        raise Encoded("an answer sent compressed")
    return None


def read(
    http: httpx2.Client, method: str, url: str, *, wanted: int, limit: int = MAX_ONE, **sent: Any
) -> Answer:
    """Send one request and read its answer. Raises TooLong, TooSlow, Encoded.

    An answer with the status `wanted` is read up to `limit` bytes; any
    other is not read.
    """
    started = time.monotonic()
    with http.stream(method, url, **sent) as response:
        if (unread := _unread(response, wanted)) is not None:
            return unread
        body = _Body(limit, started)
        for chunk in response.iter_bytes():
            body.add(chunk)
        return body.answer(response)


async def read_async(
    http: httpx2.AsyncClient,
    method: str,
    url: str,
    *,
    wanted: int,
    limit: int = MAX_ONE,
    **sent: Any,
) -> Answer:
    """`read` for the client that sends the issue."""
    started = time.monotonic()
    async with http.stream(method, url, **sent) as response:
        if (unread := _unread(response, wanted)) is not None:
            return unread
        body = _Body(limit, started)
        async for chunk in response.aiter_bytes():
            body.add(chunk)
        return body.answer(response)


# The largest issue number taken from a tracker: Gitea's is a 64-bit integer.
MAX_ISSUE_NUMBER = 2**63 - 1


class Tracker(Protocol):
    def client(self, transport: Network | None) -> httpx2.Client:
        """A client for reading from the tracker. `transport` replaces the network in tests."""
        ...

    def sender(self, transport: Network | None) -> httpx2.AsyncClient:
        """A client for the request that opens an issue. Giving the request up closes it."""
        ...

    async def create(
        self, http: httpx2.AsyncClient, title: str, body: str, operation_id: str
    ) -> Issue:
        """Open the issue. Raises `Refused`, `httpx2.HTTPError`, `OSError` (a TLS error), or
        on a malformed answer `httpx2.InvalidURL`, `ValueError` (`TooLong`, `TooSlow` and
        `Encoded` too), `LookupError` or `TypeError`."""
        ...

    def find(
        self,
        http: httpx2.Client,
        operation_id: str,
        since: datetime | None = None,
        clock: tuple[datetime, float] | None = None,
    ) -> Issue | None:
        """The issue of this operation id, or None after a clear answer without one.
        Raises `Unclear`, `TooLong`, `TooSlow`, `Encoded` or `httpx2.HTTPError` otherwise.

        `since`: the issue was opened at or after this time, if at all. A
        tracker may use it to read less. None: at any time. `clock`: a reading
        of the database clock (`ToolCall.db_clock`), to check the tracker's
        clock against."""
        ...


def _issue(entry: Any, number_key: str) -> Issue:
    """An issue from a tracker's JSON: its number. Raises if the entry is not one.

    A whole number in range, as JSON sent it. `int()` would also take `true`,
    1.9 and a string of thousands of digits, which would reach the tool result.
    """
    number = entry[number_key]
    if not isinstance(number, int) or isinstance(number, bool):
        raise TypeError("an issue number is a whole number")
    if not 0 < number <= MAX_ISSUE_NUMBER:
        raise ValueError("an issue number is out of range")
    return Issue(number)


@dataclass(frozen=True, slots=True)
class FakeTracker:
    """The fake tracker of the compose stack. It stores the operation id with the issue."""

    url: str

    def client(self, transport: Network | None) -> httpx2.Client:
        return httpx2.Client(
            base_url=self.url,
            headers=UNCOMPRESSED,
            timeout=TIMEOUT,
            follow_redirects=False,
            transport=transport,
        )

    def sender(self, transport: Network | None) -> httpx2.AsyncClient:
        # No timeout per step: the tool's one deadline covers the whole request.
        return httpx2.AsyncClient(
            base_url=self.url,
            headers=UNCOMPRESSED,
            timeout=None,
            follow_redirects=False,
            transport=given_up_at_once(transport),
        )

    async def create(
        self, http: httpx2.AsyncClient, title: str, body: str, operation_id: str
    ) -> Issue:
        response = await read_async(
            http,
            "POST",
            "/issues",
            wanted=201,
            json={"title": title, "body": body, "operation_id": operation_id},
        )
        if response.status_code != 201:
            raise Refused(response.status_code)
        return _issue(response.json(), "id")

    def find(
        self,
        http: httpx2.Client,
        operation_id: str,
        since: datetime | None = None,
        clock: tuple[datetime, float] | None = None,
    ) -> Issue | None:
        # Looked up by the operation id: `since` and `clock` are not needed. This tracker
        # shows an issue as soon as it has created it, which is what makes an
        # empty answer a clear no.
        response = read(
            http,
            "GET",
            "/issues",
            wanted=200,
            limit=MAX_ANSWER,
            params={"operation_id": operation_id},
        )
        if response.status_code != 200:
            raise Unclear(f"the tracker answered {response.status_code}")
        try:
            found = response.json()
            if not isinstance(found, list):
                raise Unclear("the answer is not a list")
            return _issue(found[0], "id") if found else None
        except (ValueError, LookupError, TypeError) as error:
            raise Unclear(f"the answer is not a list of issues: {error!r}") from error


# The last line of every issue body the tool opens in Gitea.
MARKER = "agent-runtime operation-id: "
# Issues per page, Gitea's default maximum, and pages read before the answer
# is unknown.
PAGE = 50
MAX_PAGES = 20
# Taken off the intent's time before the lookup asks Gitea for the issues
# updated since then. The intent's time is the database's clock, Gitea
# stamps the issue with its own: this covers the skew between them. A
# Gitea clock more than this behind when it stamped the issue misses it, and
# the call runs again (ADR 0054).
SINCE_MARGIN = timedelta(minutes=15)
# How far Gitea's clock may be behind the database's when the lookup uses
# `since`. Further behind, the answer is unknown: an issue it stamps could
# fall out of the window. Well inside SINCE_MARGIN, so an issue is missed
# only when the skew was larger at its stamp and has shrunk by more than 10
# minutes by the lookup.
MAX_SKEW = timedelta(minutes=5)


def marked(body: str, operation_id: str) -> str:
    """The body as sent to Gitea: the operation id as its last line."""
    return f"{body}\n\n{MARKER}{operation_id}"


def marks(body: str, operation_id: str) -> bool:
    """True when the body ends with this operation id's marker line.

    The tool writes the marker after the model's text, so nothing the model
    wrote can end the body.
    """
    end, marker = body.rstrip(), f"{MARKER}{operation_id}"
    return end == marker or end.endswith(f"\n{marker}")


def _number(entry: Any) -> int:
    """The issue number of a list entry. Raises `Unclear` if it has no whole number."""
    number = entry.get("number") if isinstance(entry, dict) else None
    # bool is an int in Python, and JSON true is no issue number.
    if not isinstance(number, int) or isinstance(number, bool):
        raise Unclear("an entry has no issue number")
    if not 0 < number <= MAX_ISSUE_NUMBER:
        raise Unclear("an entry's issue number is out of range")
    return number


def since_text(at: datetime) -> str:
    """A time as Gitea's `since` takes it: RFC 3339 in UTC, in whole seconds.

    The fraction is cut, so the list can only start earlier. Gitea 28.4.0
    keeps whole seconds and lists an issue updated at `since` itself.
    """
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _in_step(date: str | None, clock: tuple[datetime, float] | None) -> None:
    """Raises `Unclear` unless Gitea's `Date` is at most MAX_SKEW behind the database's time.

    The database's time now is taken as the reading plus the monotonic time
    since: at least the true time, so Gitea can only look further behind.
    Gitea ahead only widens the window, and is not checked.
    """
    if clock is None:
        raise Unclear("no database time to compare Gitea's clock with")
    try:
        gitea_now = parsedate_to_datetime(date or "")
    except (TypeError, ValueError, IndexError, OverflowError) as error:
        raise Unclear("Gitea's answer has no readable Date") from error
    if gitea_now.tzinfo is None:
        raise Unclear("Gitea's Date has no time zone")
    read_at, read_on = clock
    database_now = read_at + timedelta(seconds=time.monotonic() - read_on)
    if database_now - gitea_now > MAX_SKEW:
        raise Unclear("Gitea's clock is behind the database's")


def _count(response: Answer) -> int:
    """Gitea's count of all issues the list holds, from `X-Total-Count`."""
    text = response.headers.get("X-Total-Count", "")
    if not (text.isascii() and text.isdigit()):
        raise Unclear("the answer has no issue count")
    return int(text)


@dataclass(frozen=True, slots=True)
class GiteaTracker:
    """A repository in Gitea. The token needs `write:issue` and `read:user`."""

    url: str
    # `owner/name`.
    repo: str
    token: str = field(repr=False)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"token {self.token}",
            "Accept": "application/json",
            **UNCOMPRESSED,
        }

    def client(self, transport: Network | None) -> httpx2.Client:
        return httpx2.Client(
            base_url=f"{self.url}/api/v1",
            headers=self._headers(),
            timeout=TIMEOUT,
            follow_redirects=False,
            transport=transport,
        )

    def sender(self, transport: Network | None) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            base_url=f"{self.url}/api/v1",
            headers=self._headers(),
            timeout=None,
            follow_redirects=False,
            transport=given_up_at_once(transport),
        )

    async def create(
        self, http: httpx2.AsyncClient, title: str, body: str, operation_id: str
    ) -> Issue:
        response = await read_async(
            http,
            "POST",
            f"/repos/{self.repo}/issues",
            wanted=201,
            json={"title": title, "body": marked(body, operation_id)},
        )
        if response.status_code != 201:
            raise Refused(response.status_code)
        return _issue(response.json(), "number")

    def find(
        self,
        http: httpx2.Client,
        operation_id: str,
        since: datetime | None = None,
        clock: tuple[datetime, float] | None = None,
    ) -> Issue | None:
        """Read every page of the token's user's issues, those of the window when `since` is given.

        Not found only after the whole list.

        Gitea's search goes through a full-text index, which can lag behind
        and does not match an operation id exactly. A plain list reads the
        database. The user comes from the token, so the list holds the
        issues this tool opened, whatever the settings say.

        With `since`, only the issues updated since then: Gitea filters by
        update time, and an issue is updated when it is opened. So the
        MAX_PAGES bound counts the issues of that window, not all the user's.
        Gitea stamps the issue by its own clock, so that clock is checked
        first against `clock`, the database's.
        """
        user, date = self._user(http)
        if since is not None:
            _in_step(date, clock)
        after = None if since is None else since_text(since)
        # Issue numbers, not entries: an issue listed on two pages would
        # otherwise stand in for one that was never listed (issue 126).
        seen: set[int] = set()
        first_total = None
        for page in range(1, MAX_PAGES + 1):
            entries, total = self._page(http, user, page, after)
            # A deletion while the list is read moves issues up past the
            # page being read. It also lowers the count, which is how it shows.
            # Under `since`, an edit or a comment adds the issue to the list,
            # and raises the count.
            if first_total is not None and total != first_total:
                raise Unclear(f"the count changed from {first_total} to {total} during the list")
            first_total = total
            for entry in entries:
                ours = self._is_ours(entry, user, operation_id)
                number = _number(entry)
                if ours:
                    return _issue(entry, "number")
                if number in seen:
                    raise Unclear(f"issue {number} is listed twice")
                seen.add(number)
            if len(entries) < PAGE:
                if len(seen) != total:
                    raise Unclear(f"saw {len(seen)} of {total} issues")
                return None
        raise Unclear(f"more than {MAX_PAGES * PAGE} issues by {user}")

    def _user(self, http: httpx2.Client) -> tuple[str, str | None]:
        """The name of the user the token belongs to, and the answer's `Date`."""
        response = read(http, "GET", "/user", wanted=200)
        if response.status_code != 200:
            raise Unclear(f"the tracker answered {response.status_code} for the token's user")
        login = response.json()["login"]
        if not isinstance(login, str) or not login:
            raise Unclear("the token's user has no name")
        return login, response.headers.get("Date")

    def _page(
        self, http: httpx2.Client, user: str, page: int, since: str | None
    ) -> tuple[list[Any], int]:
        params: dict[str, str | int] = {
            "state": "all",
            "type": "issues",
            "created_by": user,
            "limit": PAGE,
            "page": page,
        }
        if since is not None:
            # X-Total-Count then counts the filtered list (Gitea 28.4.0).
            params["since"] = since
        response = read(
            http, "GET", f"/repos/{self.repo}/issues", wanted=200, limit=MAX_ANSWER, params=params
        )
        if response.status_code != 200:
            raise Unclear(f"the tracker answered {response.status_code}")
        entries = response.json()
        if not isinstance(entries, list):
            raise Unclear("the answer is not a list")
        return entries, _count(response)

    def _is_ours(self, entry: Any, user: str, operation_id: str) -> bool:
        try:
            body, author = entry["body"], entry["user"]["login"]
        except (LookupError, TypeError) as error:
            raise Unclear(f"an entry is not an issue: {error!r}") from error
        if not isinstance(body, str) or not isinstance(author, str):
            raise Unclear("an issue body or author is not a string")
        # Gitea's user names ignore case. Another author in a list asked for
        # one user's issues is an answer that cannot be trusted.
        if author.lower() != user.lower():
            raise Unclear("the list holds an issue by another user")
        return marks(body, operation_id)


def tracker_for(config: TrackerConfig) -> Tracker:
    """The tracker the worker's settings name."""
    if config.kind == "gitea":
        return GiteaTracker(config.url, config.repo, config.token)
    return FakeTracker(config.url)
