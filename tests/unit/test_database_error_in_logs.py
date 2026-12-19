"""A database error in a worker's log line or a job's error is named, never quoted.

The server's text for a refused row holds the start of each of its values.
The claim and the lease renewal write the `jobs` row, so theirs would hold
the start of the job's spec. Each line is read as the worker writes it.
"""

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from asyncpg.exceptions import CheckViolationError, PostgresError
from sqlalchemy.exc import (
    ArgumentError,
    DisconnectionError,
    IntegrityError,
    InvalidatePoolError,
    InvalidRequestError,
    NoResultFound,
    PendingRollbackError,
    ResourceClosedError,
    StatementError,
)
from sqlalchemy.exc import TimeoutError as PoolTimeout

from runtime.logs import JsonFormatter
from runtime.store import held
from runtime.store.errors import database_error, described, log_failure, named
from runtime.store.held import LeaseLost
from runtime.store.jobs import Job
from runtime.store.kinds import JobKind
from runtime.store.status import JobStatus
from runtime.store.steps import StepKind
from runtime.tools.base import ToolRegistry
from runtime.worker import agent, halt, loop, notify, sweep
from runtime.worker.agent import AgentSettings
from runtime.worker.lease import Lease, keep_renewing

MARKER = "spec-marker"
TEXT = f'new row for relation "jobs" violates check constraint\nDETAIL: Failing row ({MARKER}'
NAMED = "IntegrityError (DriverError), SQLSTATE 23514"
JOB = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947906")
SETTINGS = AgentSettings(default_model="m", max_tokens=10, workspace_root=Path("unused"))


class DriverError(Exception):
    """Stands for the driver's error: the server's text and its SQLSTATE."""

    sqlstate = "23514"

    def __init__(self) -> None:
        super().__init__(TEXT)


def refused() -> IntegrityError:
    return IntegrityError("UPDATE jobs", None, DriverError())


class Engine:
    """Hands out connections that are never used: the store calls are replaced."""

    @contextlib.asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        yield None

    @contextlib.asynccontextmanager
    async def connect(self) -> AsyncIterator[None]:
        yield None


def written(caplog: pytest.LogCaptureFixture, message: str) -> dict[str, Any]:
    """The one record with this message, as the worker writes it. No record holds the marker."""
    formatter = JsonFormatter()
    for record in caplog.records:
        assert MARKER not in formatter.format(record), record.getMessage()
    (record,) = [r for r in caplog.records if r.getMessage() == message]
    entry: dict[str, Any] = json.loads(formatter.format(record))
    assert "exception" not in entry
    return entry


def run(work: Callable[[], Any]) -> Any:
    """Run a worker loop. One that does not end is a failure of the test, not a hang."""

    async def bounded() -> Any:
        return await asyncio.wait_for(work(), 5)

    return asyncio.run(bounded())


# What a traceback shows, and what is logged instead


class Kept(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def logged(write: Callable[[logging.Logger], None]) -> str:
    """The one record `write` logs, as the worker writes it."""
    log = logging.getLogger("test.database_error_in_logs")
    kept = Kept()
    log.addHandler(kept)
    try:
        write(log)
    finally:
        log.removeHandler(kept)
    (record,) = kept.records
    return JsonFormatter().format(record)


def failure_of(error: BaseException) -> dict[str, Any]:
    entry: dict[str, Any] = json.loads(
        logged(lambda log: log_failure(log, "failed", error, job_id=JOB))
    )
    return entry


def test_a_traceback_prints_the_servers_text() -> None:
    """Why a database error is logged without one."""

    def write(log: logging.Logger) -> None:
        try:
            raise refused()
        except IntegrityError:
            log.exception("failed")

    assert MARKER in logged(write)


def test_a_database_error_is_logged_by_its_name_alone() -> None:
    entry = failure_of(refused())

    assert entry["error"] == NAMED
    assert entry["job_id"] == str(JOB)
    assert "exception" not in entry
    assert MARKER not in json.dumps(entry)


def test_a_database_error_behind_another_error_is_named_with_it() -> None:
    """Raised from a database error, an error is named with it. Neither text is kept."""
    caused = RuntimeError(MARKER)
    caused.__cause__ = refused()

    assert described(caused) == f"RuntimeError, from {NAMED}"
    entry = failure_of(caused)
    assert entry["error"] == f"RuntimeError, from {NAMED}"
    assert "exception" not in entry
    assert MARKER not in json.dumps(entry)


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


def test_an_error_raised_while_a_database_error_was_handled_keeps_its_own_traceback() -> None:
    """The database error is cut out of the chain and named in its place."""
    handling = raised_while_handling()

    assert database_error(handling) is None
    assert described(handling) == "KeyError"
    entry = failure_of(handling)
    assert MARKER not in json.dumps(entry)
    assert "error" not in entry
    shown = entry["exception"]
    assert "in raised_while_handling" in shown
    assert 'raise KeyError("job")' in shown
    assert shown.endswith("KeyError: 'job'")
    assert f"{NAMED} (a database error: its text is not logged)" in shown
    assert "During handling of the above exception" in shown


def test_a_database_error_deeper_in_the_chain_is_cut_out_too() -> None:
    """Behind an error that is itself chained: the cut is where the database error is."""
    outer = RuntimeError("outer")
    outer.__cause__ = raised_while_handling()

    entry = failure_of(outer)
    assert MARKER not in json.dumps(entry)
    assert "KeyError: 'job'" in entry["exception"]
    assert NAMED in entry["exception"]
    assert entry["exception"].endswith("RuntimeError: outer")


# Each kind of database error, with the marker where its text would hold the server's

DATABASE_ERRORS = {
    "server error": PostgresError.new({"S": "ERROR", "C": "23514", "M": TEXT}),
    # SQLSTATE class 01: asyncpg builds it apart from PostgresError.
    "server warning": PostgresError.new({"S": "ERROR", "C": "01000", "M": TEXT}),
    "value not bound": StatementError(TEXT, "INSERT INTO steps", {"payload": MARKER}, None),
    "pool timeout": PoolTimeout(TEXT),
    "disconnection": DisconnectionError(TEXT),
    "pool invalidated": InvalidatePoolError(TEXT),
    "pending rollback": PendingRollbackError(f"rolled back. Original exception was: {TEXT}"),
}


@pytest.mark.parametrize("error", DATABASE_ERRORS.values(), ids=DATABASE_ERRORS.keys())
def test_each_kind_of_database_error_is_logged_by_its_name_alone(error: Exception) -> None:
    entry = failure_of(error)

    assert MARKER not in json.dumps(entry)
    assert "exception" not in entry
    assert entry["error"] == named(error)
    assert database_error(error) is error


def test_a_server_warning_is_named_by_its_class_and_sqlstate() -> None:
    warning = DATABASE_ERRORS["server warning"]

    assert named(warning) == "asyncpg.exceptions.PostgresWarning, SQLSTATE 01000"


MISUSES = {
    "invalid request": InvalidRequestError("a bug"),
    "resource closed": ResourceClosedError("a bug"),
    "no result": NoResultFound("a bug"),
    "argument": ArgumentError("a bug"),
}


@pytest.mark.parametrize("error", MISUSES.values(), ids=MISUSES.keys())
def test_a_misuse_of_the_library_is_a_bug_and_keeps_its_traceback(error: Exception) -> None:
    try:
        raise error
    except Exception as raised:
        entry = failure_of(raised)

    assert database_error(error) is None
    assert f"{type(error).__name__}: a bug" in entry["exception"]
    assert "error" not in entry


def test_a_database_error_in_a_group_is_found() -> None:
    group = ExceptionGroup("several", [ValueError("a"), refused()])

    assert isinstance(database_error(group), IntegrityError)
    assert "exception" not in failure_of(group)


def test_an_error_of_the_driver_alone_is_named_with_its_sqlstate() -> None:
    error = CheckViolationError(TEXT)

    assert named(error) == "asyncpg.exceptions.CheckViolationError, SQLSTATE 23514"
    assert "exception" not in failure_of(error)


def test_any_other_error_keeps_its_traceback() -> None:
    try:
        raise ValueError("a bug")
    except ValueError as error:
        entry = failure_of(error)

    assert "ValueError: a bug" in entry["exception"]
    assert "error" not in entry


# Each line of the worker


def test_a_failed_lease_renewal_names_the_database_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    renewals = 0

    async def renew(engine: Any, *, job_id: uuid.UUID, lease_epoch: int, lease: Any) -> None:
        nonlocal renewals
        renewals += 1
        if renewals == 1:
            raise refused()
        raise LeaseLost(job_id, lease_epoch)

    monkeypatch.setattr(held, "renew_lease", renew)
    lease = Lease(JOB, 1, timedelta(seconds=30), claimed_at=time.monotonic())

    run(lambda: keep_renewing(Engine(), lease, 0.01))  # type: ignore[arg-type]

    assert written(caplog, "lease renewal failed")["error"] == NAMED


def run_work(stop: asyncio.Event) -> None:
    run(
        lambda: loop.work(
            Engine(),  # type: ignore[arg-type]
            provider=None,  # type: ignore[arg-type]
            tools=ToolRegistry(),
            settings=SETTINGS,
            worker_id="w",
            poll_interval=0.01,
            stop=stop,
        )
    )


def test_a_failed_claim_names_the_database_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stop = asyncio.Event()

    async def claim(conn: Any, **_: Any) -> None:
        stop.set()
        raise refused()

    monkeypatch.setattr(loop, "claim_job", claim)

    run_work(stop)

    assert written(caplog, "claim failed")["error"] == NAMED


def test_a_job_that_could_not_be_finished_names_the_database_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stop = asyncio.Event()

    async def claim(conn: Any, **named: Any) -> SimpleNamespace:
        stop.set()
        named["sent_at"].append(named["clock"]())
        return SimpleNamespace(id=JOB, lease_epoch=1, takeovers=0, kind=JobKind.AGENT)

    async def run_job(*_: Any, **__: Any) -> None:
        raise refused()

    monkeypatch.setattr(loop, "claim_job", claim)
    monkeypatch.setattr(loop, "run_job", run_job)

    run_work(stop)

    entry = written(caplog, "job could not be finished")
    assert (entry["error"], entry["job_id"]) == (NAMED, str(JOB))


def test_a_failed_round_of_overdue_jobs_names_the_database_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stop = asyncio.Event()

    async def fail_overdue(conn: Any, passed_over: Any) -> None:
        stop.set()
        raise refused()

    monkeypatch.setattr(loop, "fail_overdue", fail_overdue)

    run(lambda: loop.keep_failing_overdue(Engine(), stop, 0.01))  # type: ignore[arg-type]

    assert written(caplog, "failing overdue jobs failed")["error"] == NAMED


def test_a_failed_cancel_check_names_the_database_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    checks = 0

    async def cancel_wanted(conn: Any, job_id: uuid.UUID) -> bool:
        nonlocal checks
        checks += 1
        if checks == 1:
            raise refused()
        return True

    monkeypatch.setattr(halt, "cancel_wanted", cancel_wanted)

    run(lambda: halt.watch_cancel(Engine(), JOB, halt.Halt(JOB), 0.01))  # type: ignore[arg-type]

    assert written(caplog, "cancel check failed")["error"] == NAMED


def test_a_failed_workspace_sweep_names_the_database_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stop = asyncio.Event()

    async def sweep_workspaces(engine: Any, root: Path, claude_code: Any = None) -> int:
        stop.set()
        raise refused()

    monkeypatch.setattr(sweep, "sweep_workspaces", sweep_workspaces)

    run(lambda: sweep.keep_sweeping(Engine(), Path("unused"), stop, 0.01))  # type: ignore[arg-type]

    assert written(caplog, "workspace sweep failed")["error"] == NAMED


def test_a_failed_notification_round_names_the_database_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stop = asyncio.Event()

    async def deliver_due(*_: Any) -> int:
        stop.set()
        raise refused()

    monkeypatch.setattr(notify, "deliver_due", deliver_due)

    run(lambda: notify.keep_notifying(Engine(), "http://r/", stop, 0.01))  # type: ignore[arg-type]

    assert written(caplog, "notification round failed")["error"] == NAMED


# A job that crashed on a database error


def a_job() -> Job:
    now = datetime.now(UTC)
    return Job(
        id=JOB,
        status=JobStatus.RUNNING,
        spec={"prompt": "go"},
        token_budget=1000,
        tokens_used=0,
        deadline=now + timedelta(hours=1),
        not_before=None,
        lease_owner="w",
        lease_expires_at=None,
        lease_epoch=1,
        takeovers=0,
        cancel_requested=False,
        error=None,
        created_at=now,
    )


def crash(monkeypatch: pytest.MonkeyPatch, error: Exception) -> tuple[JobStatus, list[str]]:
    """Run a job whose workspace cannot be made, as a store call that is not wrapped fails."""
    stored: list[str] = []

    async def read_log(engine: Any, job_id: uuid.UUID) -> list[Any]:
        return []

    async def until(engine: Any, when: datetime) -> float:
        return 3600.0

    def prepare_workspace(*_: Any) -> Path:
        raise error

    async def fail(
        engine: Any, *, job_id: uuid.UUID, lease_epoch: int, error: str, tokens: int
    ) -> Any:
        stored.append(error)
        return SimpleNamespace(seq=1, kind=StepKind.ERROR)

    monkeypatch.setattr(agent, "_read_log", read_log)
    monkeypatch.setattr(agent, "seconds_until", until)
    monkeypatch.setattr(agent, "prepare_workspace", prepare_workspace)
    monkeypatch.setattr(held, "fail", fail)
    lease = Lease(JOB, 1, timedelta(seconds=30), claimed_at=time.monotonic())

    status = run(
        lambda: agent._run(
            Engine(),  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            ToolRegistry(),
            a_job(),
            SETTINGS,
            lease,
            asyncio.Event(),
            halt.Halt(JOB),
        )
    )
    return status, stored


def test_a_crash_on_a_database_error_is_logged_by_its_name(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    status, _ = crash(monkeypatch, refused())

    assert status is JobStatus.FAILED
    assert written(caplog, "job crashed")["error"] == NAMED


def test_a_crash_on_a_database_error_fails_the_job_with_its_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status, stored = crash(monkeypatch, refused())

    assert status is JobStatus.FAILED
    assert stored == [NAMED]


def test_a_crash_on_a_server_warning_keeps_its_text_out_of_the_log_and_the_job(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """SQLSTATE class 01, which asyncpg does not build as a PostgresError."""
    warning = PostgresError.new({"S": "ERROR", "C": "01000", "M": TEXT})
    status, stored = crash(monkeypatch, warning)

    shown = "asyncpg.exceptions.PostgresWarning, SQLSTATE 01000"
    assert status is JobStatus.FAILED
    assert written(caplog, "job crashed")["error"] == shown
    assert stored == [shown]


def test_a_crash_on_a_bug_while_handling_a_database_error_keeps_the_bugs_traceback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    status, stored = crash(monkeypatch, raised_while_handling())

    assert status is JobStatus.FAILED
    assert stored == ["KeyError: 'job'"]
    (record,) = [r for r in caplog.records if r.getMessage() == "job crashed"]
    shown = JsonFormatter().format(record)
    assert MARKER not in shown
    assert "in raised_while_handling" in json.loads(shown)["exception"]


def test_a_crash_on_another_error_keeps_its_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _, stored = crash(monkeypatch, ValueError("a bug"))

    assert stored == ["ValueError: a bug"]
    (record,) = [r for r in caplog.records if r.getMessage() == "job crashed"]
    assert "ValueError: a bug" in json.loads(JsonFormatter().format(record))["exception"]
