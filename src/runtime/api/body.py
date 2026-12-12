"""A request body over a fixed size is refused with 413 before it is parsed."""

import json

from starlette.types import ASGIApp, Message, Receive, Scope, Send

# 72 MiB. The largest valid `POST /jobs` body is about 71.3 MiB: an agent job
# with `prompt` and `system` at 1,000,000 characters each, 8 MiB of `files`
# (ADR 0032) and every other field at its limit, each character sent as its
# longest JSON escape and no whitespace between tokens. A character outside
# the Basic Multilingual Plane is 12 bytes as an escaped pair, and one byte of
# a file is 6 at most (`\u0001`). The test that builds this body is
# `tests/unit/test_api_body_cap.py`.
MAX_BODY_BYTES = 72 * 1024 * 1024


def _refusal(limit: int) -> bytes:
    return json.dumps({"detail": f"the request body is over {limit} bytes"}).encode()


class BodyLimit:
    """Reads a request's body before the application does, and refuses it past `limit` bytes.

    A `Content-Length` over the limit is refused before any of the body is
    read. A body without one is counted as it comes in. A body within the
    limit is handed to the application whole.
    """

    def __init__(self, app: ASGIApp, limit: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = dict(scope["headers"]).get(b"content-length")
        # The server refuses a Content-Length that is not a number.
        if declared is not None and declared.isdigit() and int(declared) > self.limit:
            await self._refuse(send)
            return
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                # The client left before its body was in.
                return
            chunk: bytes = message.get("body", b"")
            size += len(chunk)
            if size > self.limit:
                await self._refuse(send)
                return
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        whole: Message | None = {"type": "http.request", "body": b"".join(chunks)}

        async def replay() -> Message:
            nonlocal whole
            if whole is not None:
                message, whole = whole, None
                return message
            return await receive()

        await self.app(scope, replay, send)

    async def _refuse(self, send: Send) -> None:
        body = _refusal(self.limit)
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    # The rest of the body is not read: the connection cannot be reused.
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
