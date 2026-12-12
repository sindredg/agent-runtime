"""A request that fails on a database error is logged by type and SQLSTATE, never by its text.

The server's text for a refused row holds the start of each of its values,
which can be what a client submitted or another row a constraint names. A
traceback in the server's log would print it.
"""

import logging

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from runtime.store.errors import database_error, log_failure

log = logging.getLogger("runtime.api")

# The whole answer to a request that failed on a database error.
DATABASE_ERROR_BODY = b'{"detail":"the request failed on a database error"}'


class DatabaseErrors:
    """Logs a request's database error by `log_failure` and answers 500 with fixed text.

    An error with a database error in its chain counts. One that comes after
    the answer started, in an event stream, ends the stream unfinished. Every
    other error passes on unchanged.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def watched(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, watched)
        except Exception as error:
            if database_error(error) is None:
                raise
            log_failure(
                log,
                "a request failed on a database error",
                error,
                method=scope["method"],
                path=scope["path"],
            )
            if started:
                return
            await send(
                {
                    "type": "http.response.start",
                    "status": 500,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(DATABASE_ERROR_BODY)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": DATABASE_ERROR_BODY})
