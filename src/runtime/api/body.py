"""A request body over a fixed size is refused with 413 before it is parsed."""

import asyncio
import json
from collections.abc import Callable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

# 72 MiB. The largest valid `POST /jobs` body is 74,871,535 bytes, about
# 71.4 MiB: an agent job with every field given, `prompt` and `system` at
# 1,000,000 characters each, 8 MiB of `files` (ADR 0032) and every other
# field at its limit, each character and each port sent as the longest JSON
# escape, no whitespace between tokens. A character outside the Basic
# Multilingual Plane is 12 bytes as an escaped pair, and one byte of a file is
# 6 at most (`\u0001`). Whitespace, numbers or ports padded with zeros and
# repeated keys can make a valid body longer still; such a body is refused.
# The test that builds the largest body is `tests/unit/test_api_body_cap.py`.
MAX_BODY_BYTES = 72 * 1024 * 1024


# The most seconds a request's body may take to arrive, in all: the model
# proxy's bound for its own bodies. A body that stops coming is answered 408.
BODY_READ_SECONDS = 30.0


class _TooLarge(Exception):
    """The body went past the limit."""


class _Busy(Exception):
    """The process has reserved its body capacity."""


class BodyLimit:
    """Reads a request's body before the application does, and refuses it past `limit` bytes.

    A `Content-Length` over the limit is refused before any of the body is
    read. A body without one is counted as it comes in. A body that is not in
    within `seconds` is refused with 408. A body within the limit is handed
    to the application whole, as one copy.
    """

    def __init__(
        self,
        app: ASGIApp,
        limit: int = MAX_BODY_BYTES,
        seconds: float | None = None,
        *,
        budget: int = MAX_BODY_BYTES,
    ) -> None:
        self.app = app
        self.remaining = budget
        self.limit = limit
        self.seconds = BODY_READ_SECONDS if seconds is None else seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = dict(scope["headers"]).get(b"content-length")
        # The server refuses a Content-Length that is not a number. A form
        # `int()` takes but the server does not, such as `+11`, is passed over
        # here: the body is counted as it is read.
        if declared is not None and declared.isdigit() and _over(declared, self.limit):
            await _answer(send, 413, f"the request body is over {self.limit} bytes")
            return
        reserved = 0

        def reserve(total: int) -> None:
            nonlocal reserved
            extra = total - reserved
            if extra <= 0:
                return
            if extra > self.remaining:
                raise _Busy
            self.remaining -= extra
            reserved = total

        try:
            try:
                if declared is not None and declared.isdigit():
                    reserve(int(declared.lstrip(b"0") or b"0"))
                async with asyncio.timeout(self.seconds):
                    body = await self._read(receive, reserve)
            except _Busy:
                await _answer(send, 503, "the API request body budget is full")
                return
            except _TooLarge:
                await _answer(send, 413, f"the request body is over {self.limit} bytes")
                return
            except TimeoutError:
                await _answer(send, 408, f"the request body was not in within {self.seconds:g} s")
                return
            if body is None:
                # The client left before its body was in.
                return
            whole: Message | None = {"type": "http.request", "body": body}
            del body

            async def replay() -> Message:
                nonlocal whole
                if whole is not None:
                    message, whole = whole, None
                    return message
                return await receive()

            await self.app(scope, replay, send)
        finally:
            self.remaining += reserved

    async def _read(self, receive: Receive, reserve: Callable[[int], None]) -> bytes | None:
        """The whole body, or None if the client left first.

        The pieces go into one buffer as they come and are not kept.
        """
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return None
            chunk: bytes = message.get("body", b"")
            if len(body) + len(chunk) > self.limit:
                raise _TooLarge
            reserve(len(body) + len(chunk))
            body += chunk
            if not message.get("more_body", False):
                return bytes(body)


def _over(digits: bytes, limit: int) -> bool:
    """True when `digits` name a number over `limit`.

    A number with more digits than `limit`, leading zeros left out, is over
    it and is not converted: `int()` refuses more than 4300 digits.
    """
    significant = digits.lstrip(b"0")
    if len(significant) > len(str(limit)):
        return True
    return int(significant or b"0") > limit


async def _answer(send: Send, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                # The rest of the body is not read: the connection cannot be reused.
                (b"connection", b"close"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
