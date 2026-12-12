"""The Gitea repository the tools change, and what both tools share.

Each request goes through a client whose connection can be given up: the
tools put one deadline on a whole call, counted from before its intent
(ADR 0025), and one on a whole check. Past it the request is cancelled and
its connection reset (`runtime.tools.trackers.given_up_at_once`).

Every answer is asked uncompressed. One sent with any other
`Content-Encoding` is refused before its body is read, and one longer than
MAX_ANSWER bytes is cut off at the bound: both are unclear answers. Only the tools' own texts
leave here: never Gitea's body, a URL or the token.
"""

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx2

from runtime.tools.base import CheckAnswer, CheckOutcome, ToolCall
from runtime.tools.trackers import Network, given_up_at_once

# Seconds for a check, over all its requests.
CHECK_WITHIN = 15.0
# Added to a tool's own deadline for the worker that takes the job over. Its
# wait is counted on the database's clock, the deadline on this worker's.
MARGIN = 2.0
# The characters an operation id may have here, as for `create_issue`: the
# check finds a call by the id, so a space or a line break could match another's.
SENDABLE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,200}")
# Bytes of one answer the tools read, after any decoding.
MAX_ANSWER = 1024 * 1024


class Unclear(Exception):
    """An answer of the forge that does not say whether the call happened."""


class TooLong(ValueError):
    """An answer longer than MAX_ANSWER: unclear, as one that is not JSON."""


class Encoded(ValueError):
    """An answer sent compressed although asked uncompressed: unclear, its body unread."""


@dataclass(frozen=True, slots=True)
class Answer:
    """The status and the body of one answer, read in full within the bound."""

    status_code: int
    content: bytes

    def json(self) -> Any:
        """The body as JSON. Raises ValueError."""
        return json.loads(self.content)


async def fetch(http: httpx2.AsyncClient, method: str, url: str, **sent: Any) -> Answer:
    """Send one request and read its answer as a stream, at most MAX_ANSWER bytes.

    Raises Encoded for an answer with a `Content-Encoding` other than
    identity, before its body is read: a compressed chunk can grow far past
    the bound when it is decoded. Raises TooLong past the bound.
    """
    async with http.stream(method, url, **sent) as response:
        if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
            raise Encoded("an answer sent compressed")
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > MAX_ANSWER:
                raise TooLong(f"an answer over {MAX_ANSWER} bytes")
            chunks.append(chunk)
        return Answer(response.status_code, b"".join(chunks))


@dataclass(frozen=True, slots=True)
class Forge:
    """A repository in Gitea. The token needs `write:repository` and `read:user`."""

    url: str
    # `owner/name`.
    repo: str
    token: str = field(repr=False)

    def client(self, transport: Network | None) -> httpx2.AsyncClient:
        """A client for one call or one check. `transport` replaces the network in tests."""
        return httpx2.AsyncClient(
            base_url=f"{self.url}/api/v1",
            headers={
                "Authorization": f"token {self.token}",
                "Accept": "application/json",
                # Asked uncompressed. A forge that compresses anyway is bounded after decoding.
                "Accept-Encoding": "identity",
            },
            # No timeout per step: one deadline covers the call or the check.
            timeout=None,
            transport=given_up_at_once(transport),
        )


def time_left(call: ToolCall, within: float) -> float:
    """Seconds the call may still take: its deadline counts from before the intent."""
    if call.started is None:
        return within
    return call.started + within - time.monotonic()


async def user(http: httpx2.AsyncClient) -> str:
    """The name of the user the token belongs to. Raises Unclear."""
    response = await fetch(http, "GET", "/user")
    if response.status_code != 200:
        raise Unclear(f"the forge answered {response.status_code} for the token's user")
    login = response.json().get("login")
    if not isinstance(login, str) or not login:
        raise Unclear("the token's user has no name")
    return login


def same_user(entry: Any, key: str, login: str) -> bool:
    """Whether `entry[key]` is the user `login`. Gitea's user names ignore case."""
    who = entry.get(key) if isinstance(entry, dict) else None
    name = who.get("login") if isinstance(who, dict) else None
    return isinstance(name, str) and name.lower() == login.lower()


def ask(
    forge: Forge,
    transport: Network | None,
    within: float,
    find: Callable[[httpx2.AsyncClient], Awaitable[CheckAnswer]],
) -> CheckAnswer:
    """Run `find` with one deadline over all its requests. Anything unclear: UNKNOWN.

    This runs in a thread of the worker, which has no event loop of its own.
    """

    async def bounded() -> CheckAnswer:
        async with asyncio.timeout(within), forge.client(transport) as http:
            return await find(http)

    try:
        return asyncio.run(bounded())
    except Exception:  # Any failure to ask, the deadline included, is an unclear answer.
        return CheckOutcome.UNKNOWN
