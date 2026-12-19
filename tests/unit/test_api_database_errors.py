"""A database error in an API request is named in the log, never quoted.

The server's text for a refused row holds the start of each of its values.
Each record is read as the API writes it, with its traceback if it has one.
"""

import contextlib
import json
import logging
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError, InvalidRequestError
from starlette.types import Receive, Scope, Send

from runtime.api import app as api_app
from runtime.api.app import create_app
from runtime.api.errors import DATABASE_ERROR_BODY
from runtime.config import ApiConfig
from runtime.logs import JsonFormatter
from runtime.store.status import JobStatus

MARKER = "submitted-marker"
TEXT = f'new row for relation "jobs" violates check constraint\nDETAIL: Failing row ({MARKER}'
NAMED = "IntegrityError (DriverError), SQLSTATE 23514"
MESSAGE = "a request failed on a database error"
JOB = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947906")
CONFIG = ApiConfig(
    database_url="postgresql+asyncpg://unused/unused",
    default_token_budget=1000,
    default_timeout_seconds=60,
    host="127.0.0.1",
    port=8000,
    allowed_hosts=("localhost", "127.0.0.1"),
)


class DriverError(Exception):
    """Stands for the driver's error: the server's text and its SQLSTATE."""

    sqlstate = "23514"

    def __init__(self) -> None:
        super().__init__(TEXT)


def refused() -> IntegrityError:
    return IntegrityError("INSERT INTO jobs", None, DriverError())


class Engine:
    """Fails every connection with `error`, or hands out unused ones when it is None."""

    def __init__(self, error: Exception | None) -> None:
        self.error = error

    @contextlib.asynccontextmanager
    async def connect(self) -> AsyncIterator[None]:
        if self.error is not None:
            raise self.error
        yield None

    begin = connect


def served(engine: Engine) -> FastAPI:
    app = create_app(CONFIG, poll_interval=0.01)
    # The lifespan, which connects to the database, does not run.
    app.state.config = CONFIG
    app.state.engine = engine
    return app


def client(engine: Engine) -> TestClient:
    """The API behind what uvicorn does with an error: log it with its traceback."""
    app = served(engine)

    async def as_uvicorn(scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await app(scope, receive, send)
        except Exception as error:
            logging.getLogger("uvicorn.error").error(
                "Exception in ASGI application\n", exc_info=error
            )
            raise

    return TestClient(as_uvicorn, base_url="http://127.0.0.1:8000", raise_server_exceptions=False)


def written(caplog: pytest.LogCaptureFixture) -> dict[str, Any]:
    """The one record of the failure, as the API writes it. No record holds the marker."""
    formatter = JsonFormatter()
    records = caplog.records
    for record in records:
        assert MARKER not in formatter.format(record), record.getMessage()
    (record,) = [r for r in records if r.getMessage() == MESSAGE]
    entry: dict[str, Any] = json.loads(formatter.format(record))
    assert "exception" not in entry
    return entry


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/jobs", {"prompt": MARKER}),
        ("GET", f"/jobs/{JOB}", None),
        ("POST", f"/jobs/{JOB}/approve", {"question": 2}),
        ("POST", f"/jobs/{JOB}/cancel", None),
        ("GET", "/jobs", None),
        ("GET", f"/jobs/{JOB}/events", None),
    ],
)
def test_a_database_error_is_named_in_the_log_and_answered_with_fixed_text(
    caplog: pytest.LogCaptureFixture, method: str, path: str, body: Any
) -> None:
    response = client(Engine(refused())).request(method, path, json=body)

    entry = written(caplog)
    assert (entry["level"], entry["error"]) == ("error", NAMED)
    assert (entry["method"], entry["path"]) == (method, path)
    assert response.status_code == 500
    assert response.content == DATABASE_ERROR_BODY


def test_a_database_error_in_an_open_event_stream_ends_it_and_is_named(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stream has started: the answer cannot change to a 500, so it ends unfinished."""
    reads: Iterator[tuple[JobStatus, list[Any]]] = iter([(JobStatus.RUNNING, [])] * 2)

    async def read_progress(*args: Any, **kwargs: Any) -> tuple[JobStatus, list[Any]]:
        found = next(reads, None)
        if found is None:
            raise refused()
        return found

    monkeypatch.setattr(api_app, "read_progress", read_progress)
    response = client(Engine(None)).get(f"/jobs/{JOB}/events")

    assert written(caplog)["error"] == NAMED
    assert response.status_code == 200
    assert MARKER not in response.text
    assert "event: end" not in response.text


def test_an_error_raised_from_a_database_error_is_answered_as_one(
    caplog: pytest.LogCaptureFixture,
) -> None:
    error = RuntimeError(MARKER)
    error.__cause__ = refused()

    response = client(Engine(error)).get(f"/jobs/{JOB}")

    assert written(caplog)["error"] == f"RuntimeError, from {NAMED}"
    assert response.content == DATABASE_ERROR_BODY


@pytest.mark.parametrize("kind", [RuntimeError, InvalidRequestError])
def test_an_error_that_is_not_a_database_error_passes_on_unchanged(
    kind: type[Exception],
) -> None:
    """A misuse of SQLAlchemy, such as an InvalidRequestError, is a bug like any other."""
    strict = TestClient(served(Engine(kind(MARKER))), base_url="http://127.0.0.1:8000")
    with pytest.raises(kind, match=MARKER):
        strict.get(f"/jobs/{JOB}")


def raised_while_handling() -> KeyError:
    """A bug: a KeyError raised in the handler of a database error."""
    try:
        try:
            raise refused()
        except IntegrityError:
            raise KeyError("job")  # noqa: B904 - the context is the case tested
    except KeyError as raised:
        return raised
    raise AssertionError("not raised")


def test_a_bug_while_handling_a_database_error_keeps_its_traceback_and_not_the_servers_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The answer is the plain 500: the request failed on a bug, not on the database."""
    response = client(Engine(raised_while_handling())).get(f"/jobs/{JOB}")

    formatter = JsonFormatter()
    for record in caplog.records:
        assert MARKER not in formatter.format(record), record.getMessage()
    (record,) = [r for r in caplog.records if r.getMessage() == "a request failed"]
    entry = json.loads(formatter.format(record))
    assert "in raised_while_handling" in entry["exception"]
    assert entry["exception"].endswith("KeyError: 'job'")
    assert (entry["method"], entry["path"]) == ("GET", f"/jobs/{JOB}")
    assert response.status_code == 500
    assert response.content == b"Internal Server Error"
