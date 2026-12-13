"""The API holds at most a configured number of open event streams.

Each request runs on the application as the server runs it. A stream stays
open until its client leaves. Its place is freed however it ends.
"""

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from starlette.types import Message

from runtime.api import app as api_app
from runtime.api.app import create_app
from runtime.config import (
    API_POOL_OVERFLOW,
    API_POOL_SIZE,
    DEFAULT_MAX_EVENT_STREAMS,
    MAX_EVENT_STREAMS_CEILING,
    ApiConfig,
    ConfigError,
)
from runtime.store import engine as store_engine
from runtime.store.status import JobStatus

LIMIT = 2
KNOWN = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947906")
UNKNOWN = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947907")
# Makes the store raise a database error.
BROKEN = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947908")
CONFIG = ApiConfig(
    database_url="postgresql+asyncpg://unused/unused",
    default_token_budget=1000,
    default_timeout_seconds=60,
    host="127.0.0.1",
    port=8000,
    allowed_hosts=("localhost", "127.0.0.1"),
    max_event_streams=LIMIT,
)


class Engine:
    """Hands out connections that are never used: the store call is replaced."""

    @contextlib.asynccontextmanager
    async def connect(self) -> AsyncIterator[None]:
        yield None

    async def dispose(self) -> None:
        return None


async def read_progress(
    conn: Any, job_id: uuid.UUID, **kwargs: Any
) -> tuple[JobStatus, list[Any]] | None:
    """A job that runs and writes nothing, so its stream stays open."""
    if job_id == BROKEN:
        raise IntegrityError("SELECT", None, Exception("refused"))
    return (JobStatus.RUNNING, []) if job_id == KNOWN else None


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    monkeypatch.setattr(api_app, "read_progress", read_progress)
    served = create_app(CONFIG, poll_interval=0.01)
    # The lifespan, which connects to the database, does not run.
    served.state.config = CONFIG
    served.state.engine = Engine()
    return served


class Stream:
    """One `GET /jobs/{id}/events`, open until `leave` is called."""

    def __init__(self, app: FastAPI, job_id: uuid.UUID) -> None:
        self.gone = asyncio.Event()
        self.started = asyncio.Event()
        self.status = 0
        self.body = b""
        self.sent_request = False
        path = f"/jobs/{job_id}/events"
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"127.0.0.1:8000")],
            "client": ("127.0.0.1", 50000),
            "server": ("127.0.0.1", 8000),
        }
        self.task = asyncio.create_task(app(scope, self.receive, self.send))

    async def receive(self) -> Message:
        if not self.sent_request:
            self.sent_request = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await self.gone.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.started.set()
        elif message["type"] == "http.response.body":
            self.body += message.get("body", b"")

    async def opened(self) -> int:
        await asyncio.wait_for(self.started.wait(), 5)
        return self.status

    async def leave(self) -> None:
        self.gone.set()
        await asyncio.wait_for(self.task, 5)

    async def answer(self) -> int:
        """The status, and the client leaves: a stream that opened does not stay open."""
        status = await self.opened()
        await self.leave()
        return status

    async def finished(self) -> int:
        await asyncio.wait_for(self.task, 5)
        return self.status


def test_the_limit_defaults_to_ten_and_is_read_from_the_environment() -> None:
    env = {"DATABASE_URL": "postgresql://unused/unused"}
    assert DEFAULT_MAX_EVENT_STREAMS == 10
    assert ApiConfig.from_env(env).max_event_streams == 10
    assert ApiConfig.from_env({**env, "API_MAX_EVENT_STREAMS": "3"}).max_event_streams == 3


def test_a_limit_that_leaves_the_other_routes_fewer_than_five_connections_is_refused() -> None:
    env = {"DATABASE_URL": "postgresql://unused/unused"}
    assert MAX_EVENT_STREAMS_CEILING == API_POOL_SIZE + API_POOL_OVERFLOW - 5 == 10
    at = ApiConfig.from_env({**env, "API_MAX_EVENT_STREAMS": "10"})
    assert at.max_event_streams == 10
    with pytest.raises(ConfigError, match="API_MAX_EVENT_STREAMS must be at most 10, got 11"):
        ApiConfig.from_env({**env, "API_MAX_EVENT_STREAMS": "11"})


def test_the_api_sets_its_pool_where_it_makes_its_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """5 kept and 10 on demand, set by the API, not left to the library's defaults."""
    made: list[dict[str, Any]] = []

    def create_engine(url: str, **options: Any) -> Engine:
        made.append(options)
        return Engine()

    async def check_app_role(conn: Any) -> None:
        return None

    monkeypatch.setattr(api_app, "create_engine", create_engine)
    monkeypatch.setattr(api_app, "check_app_role", check_app_role)
    with TestClient(create_app(CONFIG)):
        pass
    assert [(m["pool_size"], m["max_overflow"]) for m in made] == [(5, 10)]
    assert (API_POOL_SIZE, API_POOL_OVERFLOW) == (5, 10)


def test_the_engine_takes_the_pool_it_is_given() -> None:
    """Values other than the library's 5 and 10, so a pool left to its defaults fails here.

    Making the engine opens no connection.
    """
    engine = store_engine.create_engine(
        "postgresql://unused:unused@127.0.0.1:1/unused", pool_size=2, max_overflow=3
    )
    pool = engine.sync_engine.pool
    # SQLAlchemy's queue pool keeps the overflow bound in `_max_overflow`, with no public reader.
    assert (pool.size(), pool._max_overflow) == (2, 3)  # type: ignore[attr-defined]


def test_streams_up_to_the_limit_open_and_the_next_is_429(app: FastAPI) -> None:
    async def run() -> tuple[list[int], int, bytes]:
        streams = [Stream(app, KNOWN) for _ in range(LIMIT)]
        opened = [await stream.opened() for stream in streams]
        past = Stream(app, KNOWN)
        status = await past.answer()
        for stream in streams:
            await stream.leave()
        return opened, status, past.body

    opened, status, body = asyncio.run(run())
    assert opened == [200] * LIMIT
    assert status == 429
    detail = json.loads(body)["detail"]
    assert detail == f"{LIMIT} event streams are open, the most the API serves at once"


def test_a_stream_whose_client_left_frees_its_place(app: FastAPI) -> None:
    async def run() -> list[int]:
        first, second = Stream(app, KNOWN), Stream(app, KNOWN)
        statuses = [await first.opened(), await second.opened()]
        await first.leave()
        third = Stream(app, KNOWN)
        statuses.append(await third.opened())
        await second.leave()
        await third.leave()
        return statuses

    assert asyncio.run(run()) == [200, 200, 200]


@pytest.mark.parametrize(("job_id", "refused"), [(UNKNOWN, 404), (BROKEN, 500)])
def test_a_stream_refused_after_it_was_counted_frees_its_place(
    app: FastAPI, job_id: uuid.UUID, refused: int
) -> None:
    async def run() -> list[int]:
        statuses = [await Stream(app, job_id).finished() for _ in range(LIMIT + 1)]
        streams = [Stream(app, KNOWN) for _ in range(LIMIT)]
        statuses += [await stream.opened() for stream in streams]
        for stream in streams:
            await stream.leave()
        return statuses

    assert asyncio.run(run()) == [refused] * (LIMIT + 1) + [200] * LIMIT


def test_a_stream_that_ends_with_its_job_frees_its_place(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def final(*args: Any, **kwargs: Any) -> tuple[JobStatus, list[Any]]:
        return JobStatus.SUCCEEDED, []

    async def run() -> list[int]:
        monkeypatch.setattr(api_app, "read_progress", final)
        statuses = [await Stream(app, KNOWN).finished() for _ in range(LIMIT + 1)]
        monkeypatch.setattr(api_app, "read_progress", read_progress)
        streams = [Stream(app, KNOWN) for _ in range(LIMIT)]
        statuses += [await stream.opened() for stream in streams]
        for stream in streams:
            await stream.leave()
        return statuses

    assert asyncio.run(run()) == [200] * (2 * LIMIT + 1)


def test_another_limit_is_taken_from_the_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_app, "read_progress", read_progress)
    config = replace(CONFIG, max_event_streams=1)
    served = create_app(config, poll_interval=0.01)
    served.state.config = config
    served.state.engine = Engine()

    async def run() -> list[int]:
        first = Stream(served, KNOWN)
        statuses = [await first.opened(), await Stream(served, KNOWN).answer()]
        await first.leave()
        return statuses

    assert asyncio.run(run()) == [200, 429]
