"""The API installs the HTTP protocol that bounds connections and headers."""

import asyncio
from collections.abc import Callable
from typing import Any
from unittest.mock import Mock

import pytest
import uvicorn
from starlette.types import Receive, Scope, Send
from uvicorn import Config
from uvicorn.server import ServerState

from runtime.api import __main__ as entry
from runtime.api import connections
from runtime.api.connections import APIConnection
from runtime.config import ApiConfig


def test_entry_point_installs_protocol(monkeypatch: pytest.MonkeyPatch) -> None:
    config = type("Config", (), {"host": "localhost", "port": 8000, "database_url": "unused"})
    monkeypatch.setattr(ApiConfig, "from_env", lambda: config)
    monkeypatch.setattr(entry, "configure_logging", lambda: None)

    async def ready(url: str) -> bool:
        return True

    monkeypatch.setattr(entry, "database_ready", ready)
    monkeypatch.setattr(entry, "create_app", lambda config: object())
    settings: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: settings.update(kwargs))
    entry.main()
    assert settings["http"] is APIConnection
    assert settings["ws"] == "none"
    assert connections.MAX_CONNECTIONS == 128
    assert connections.HEADER_SECONDS == 10


def test_uvicorn_admission_and_deadlines(monkeypatch: pytest.MonkeyPatch) -> None:
    async def exercise() -> None:
        responses = []

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            responses.append(scope["path"])
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        config = Config(app, http=APIConnection, ws="none", lifespan="off", log_config=None)
        config.load()
        state = ServerState()

        def open_connection() -> tuple[APIConnection, Mock]:
            protocol = APIConnection(config, state, {})
            transport = Mock(spec=asyncio.Transport)
            transport.get_extra_info.return_value = None
            transport.is_closing.return_value = False
            protocol.connection_made(transport)
            return protocol, transport

        loop = asyncio.get_running_loop()
        schedule = loop.call_later
        timers: list[tuple[asyncio.TimerHandle, Callable[..., Any]]] = []

        def record(
            seconds: float, callback: Callable[..., Any], *args: Any, **kwargs: Any
        ) -> asyncio.TimerHandle:
            handle = schedule(seconds, callback, *args, **kwargs)
            if seconds == connections.HEADER_SECONDS:
                timers.append((handle, callback))
            return handle

        monkeypatch.setattr(loop, "call_later", record)
        first, transport = open_connection()
        assert first.deadline is not None
        _, extra = open_connection()
        extra.close.assert_called_once()
        assert state.connections == {first}

        first.data_received(b"GET /one HTTP/1.1\r\nHost: localhost\r\n\r\nGET /two ")
        assert first.deadline is None
        await asyncio.gather(*state.tasks)
        assert responses == ["/one"]
        assert first.deadline is not None
        pipeline_deadline = first.deadline
        first.data_received(b"HTTP/1.1\r\nHost: localhost\r\n\r\n")
        assert pipeline_deadline.cancelled()
        await asyncio.gather(*state.tasks)
        assert responses == ["/one", "/two"]
        assert first.deadline is None
        first.data_received(b"GET ")
        assert first.deadline is not None
        deadline = first.deadline
        first.data_received(b"/three ")
        assert first.deadline is deadline
        assert timers[-1][0] is deadline
        timers[-1][1]()
        transport.close.assert_called_once()
        first.connection_lost(None)
        assert not state.connections

        second, other = open_connection()
        assert timers[-1][0] is second.deadline
        timers[-1][1]()
        other.close.assert_called_once()
        second.connection_lost(None)

    monkeypatch.setattr(connections, "MAX_CONNECTIONS", 1)
    asyncio.run(exercise())


def test_admitted_socket_serves_at_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    async def exercise() -> None:
        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        config = Config(app, http=APIConnection, ws="none", lifespan="off", log_config=None)
        config.load()
        state = ServerState()
        loop = asyncio.get_running_loop()
        header_received = asyncio.Event()

        class ObservedConnection(APIConnection):
            def data_received(self, data: bytes) -> None:
                super().data_received(data)
                if self.cycle is None and data:
                    header_received.set()

        server = await loop.create_server(
            lambda: ObservedConnection(config, state, {}), "127.0.0.1", 0
        )
        async with server, asyncio.timeout(5):
            port = server.sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            rejected, excess = await asyncio.open_connection("127.0.0.1", port)
            try:
                assert await rejected.read() == b""
                writer.write(b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                await writer.drain()
                assert (await reader.read()).startswith(b"HTTP/1.1 200 OK")
            finally:
                excess.close()
                writer.close()
                await asyncio.gather(excess.wait_closed(), writer.wait_closed())

            monkeypatch.setattr(connections, "HEADER_SECONDS", 0.25)
            idle, pending = await asyncio.open_connection("127.0.0.1", port)
            try:
                pending.write(b"GET / HTTP/1.1\r\nHost: localhost")
                await pending.drain()
                await header_received.wait()
                assert len(state.connections) == 1
                assert await idle.read() == b""
            finally:
                pending.close()
                await pending.wait_closed()

    monkeypatch.setattr(connections, "MAX_CONNECTIONS", 1)
    asyncio.run(exercise())
