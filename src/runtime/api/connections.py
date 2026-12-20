"""Connection admission and header deadlines for the API's HTTP server."""

import asyncio

from uvicorn.protocols.http.h11_impl import H11Protocol

MAX_CONNECTIONS = 128
HEADER_SECONDS = 10.0


class APIConnection(H11Protocol):
    refused = False
    deadline: asyncio.TimerHandle | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        if len(self.connections) >= MAX_CONNECTIONS:
            self.refused = True
            transport.close()
            return
        super().connection_made(transport)  # type: ignore[arg-type]
        self._arm()

    def _arm(self) -> None:
        if self.deadline is None:
            self.deadline = self.loop.call_later(HEADER_SECONDS, self.transport.close)

    def _disarm(self) -> None:
        if self.deadline is not None:
            self.deadline.cancel()
            self.deadline = None

    def connection_lost(self, exc: Exception | None) -> None:
        if not self.refused:
            self._disarm()
            super().connection_lost(exc)

    def data_received(self, data: bytes) -> None:
        if self.refused:
            return
        previous = self.cycle
        super().data_received(data)
        if previous is not self.cycle:
            self._disarm()
        elif (
            previous is not None and previous.response_complete and not self.transport.is_closing()
        ):
            self._arm()

    def on_response_complete(self) -> None:
        previous = self.cycle
        super().on_response_complete()
        # h11 can already hold part of the next header when the handler
        # finishes. Its deadline starts when that request can be handled.
        if (
            not self.transport.is_closing()
            and previous is self.cycle
            and self.conn.trailing_data[0]
        ):
            self._unset_keepalive_if_required()
            self._arm()
