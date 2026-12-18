"""A write the database refuses for good fails the job once, without the server's text.

The server's text for a refused row holds the start of each value of the
row, so neither the job's error nor the worker's log may repeat it. Which
refusals are for good goes by the SQLSTATE's class (ADR 0055).
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import asyncpg
import pytest
from sqlalchemy.dialects.postgresql.asyncpg import (
    AsyncAdapt_asyncpg_connection,
    AsyncAdapt_asyncpg_dbapi,
)
from sqlalchemy.exc import (
    DBAPIError,
    IntegrityError,
    InterfaceError,
    NotSupportedError,
    OperationalError,
    StatementError,
)
from sqlalchemy.exc import TimeoutError as PoolTimeout

from runtime.logs import JsonFormatter
from runtime.store import held, roles
from runtime.store.errors import named, refused_for_good
from runtime.store.jobs import Job, PassedOver
from runtime.store.payload import InvalidPayload
from runtime.store.roles import (
    SchemaError,
    check_holds_container_steps,
    check_holds_summaries,
    wait_for_app_role,
)
from runtime.store.status import JobStatus
from runtime.store.steps import StepKind
from runtime.worker.agent import _FailureRefused, _JobFailed, _stored, _StoreUnreachable
from runtime.worker.halt import Halt
from runtime.worker.held_job import StepWriter, run_held
from runtime.worker.lease import Lease

MARKER = "payload-marker"
DETAIL = f'new row for relation "steps" violates check constraint\nDETAIL: ({MARKER}'
JOB = UUID(int=1)


class DriverError(Exception):
    """Stands for the driver's error: the server's text and its SQLSTATE."""

    def __init__(self, sqlstate: Any) -> None:
        super().__init__(DETAIL)
        self.sqlstate = sqlstate


def refused(sqlstate: Any = "23514") -> IntegrityError:
    return IntegrityError("INSERT INTO steps", None, DriverError(sqlstate))


def database_error(sqlstate: Any) -> DBAPIError:
    """A database error that is no IntegrityError, as asyncpg's arrive for most classes."""
    return DBAPIError("INSERT INTO steps", None, DriverError(sqlstate))


async def raising(error: BaseException) -> None:
    raise error


def test_a_refused_step_fails_the_job_without_the_servers_text() -> None:
    assert MARKER in str(refused())

    with pytest.raises(_JobFailed) as failed:
        asyncio.run(_stored(raising(refused()), write=True))

    assert str(failed.value) == (
        "the database refused a write: IntegrityError (DriverError), SQLSTATE 23514"
    )


def test_a_refused_failure_drops_the_job() -> None:
    # The job's failure is itself the refused write: nothing is left to fail into.
    with pytest.raises(_FailureRefused) as dropped:
        asyncio.run(_stored(raising(refused()), write=True, failing=True))

    assert str(dropped.value) == "IntegrityError (DriverError), SQLSTATE 23514"


def test_a_database_error_drops_the_job_without_its_text() -> None:
    error = OperationalError("SELECT 1", None, DriverError("08006"))

    with pytest.raises(_StoreUnreachable) as dropped:
        asyncio.run(_stored(raising(error), write=True))

    assert str(dropped.value) == "OperationalError (DriverError), SQLSTATE 08006"
    assert MARKER not in str(dropped.value)


@pytest.mark.parametrize("error", [ConnectionRefusedError(MARKER), TimeoutError(MARKER)])
def test_a_network_error_is_named_by_its_type(error: BaseException) -> None:
    with pytest.raises(_StoreUnreachable) as dropped:
        asyncio.run(_stored(raising(error), write=True))

    assert str(dropped.value) == type(error).__name__


def test_an_os_error_keeps_its_number_and_the_pools_timeout_its_module() -> None:
    assert named(ConnectionRefusedError(111, MARKER)) == "ConnectionRefusedError, errno 111"
    assert named(PoolTimeout(MARKER)) == "sqlalchemy.exc.TimeoutError"
    assert named(TimeoutError(MARKER)) == "TimeoutError"


@pytest.mark.parametrize("sqlstate", [None, 23514, "2351", "23514; x", MARKER, "23\n14"])
def test_a_sqlstate_that_is_not_five_letters_or_digits_is_left_out(sqlstate: Any) -> None:
    assert named(refused(sqlstate)) == "IntegrityError (DriverError)"


# Which refusals are for good: by the SQLSTATE's class

# One state of each class that fails a job once. 23514 comes as a plain
# database error here, so the class decides and not the error's type.
FOR_GOOD = ["21000", "22001", "23514", "42501", "44000", "54000", "P0001"]
# One state of each class that drops it, and 42P05, which passes in class 42.
FOR_NOW = [
    "08006",
    "25P02",
    "40001",
    "40P01",
    "42P05",
    "53200",
    "55P03",
    "57014",
    "57P01",
    "58030",
    "XX000",
    "0A000",
]


@pytest.mark.parametrize("state", FOR_GOOD)
def test_a_write_refused_for_good_fails_the_job_once(state: str) -> None:
    assert refused_for_good(database_error(state))

    with pytest.raises(_JobFailed) as failed:
        asyncio.run(_stored(raising(database_error(state)), write=True))

    assert str(failed.value) == (
        f"the database refused a write: DBAPIError (DriverError), SQLSTATE {state}"
    )


@pytest.mark.parametrize("state", FOR_NOW)
def test_a_write_refused_for_now_drops_the_job(state: str) -> None:
    assert not refused_for_good(database_error(state))

    with pytest.raises(_StoreUnreachable) as dropped:
        asyncio.run(_stored(raising(database_error(state)), write=True))

    assert str(dropped.value) == f"DBAPIError (DriverError), SQLSTATE {state}"


def test_any_integrity_error_is_for_good_also_without_a_sqlstate() -> None:
    assert refused_for_good(refused(None))


# The adapter's errors, as SQLAlchemy's asyncpg dialect makes them.
ADAPTER: Any = AsyncAdapt_asyncpg_dbapi

NO_SQLSTATE = {
    "no state": database_error(None),
    "bind": StatementError("bind", "INSERT INTO steps", None, TypeError(MARKER)),
    "cached statement": NotSupportedError(
        "SELECT 1", None, ADAPTER.InvalidCachedStatementError(MARKER)
    ),
    "interface": InterfaceError(
        "SELECT 1", None, ADAPTER.InterfaceError(MARKER, ValueError(MARKER))
    ),
    "pool": PoolTimeout(MARKER),
    "os": ConnectionResetError(MARKER),
    "timeout": TimeoutError(MARKER),
}


@pytest.mark.parametrize("error", NO_SQLSTATE.values(), ids=NO_SQLSTATE.keys())
def test_an_error_without_a_sqlstate_drops_the_job(error: Exception) -> None:
    assert not refused_for_good(error)

    with pytest.raises(_StoreUnreachable):
        asyncio.run(_stored(raising(error), write=True))


def test_a_raw_driver_error_goes_through_the_same_split() -> None:
    limit = asyncpg.exceptions.ProgramLimitExceededError(MARKER)
    deadlock = asyncpg.exceptions.DeadlockDetectedError(MARKER)

    with pytest.raises(_JobFailed) as failed:
        asyncio.run(_stored(raising(limit), write=True))
    with pytest.raises(_StoreUnreachable) as dropped:
        asyncio.run(_stored(raising(deadlock), write=True))

    assert str(failed.value) == (
        "the database refused a write: asyncpg.exceptions.ProgramLimitExceededError, SQLSTATE 54000"
    )
    assert str(dropped.value) == "asyncpg.exceptions.DeadlockDetectedError, SQLSTATE 40P01"


def client_side_data_error() -> tuple[asyncpg.exceptions.DataError, DBAPIError]:
    """asyncpg's error for a value it cannot encode, raw and as SQLAlchemy hands it on."""
    raw = asyncpg.exceptions.DataError(f"invalid input for query argument $1: {MARKER}")
    dbapi = ADAPTER(asyncpg)
    with pytest.raises(ADAPTER.Error) as translated:
        AsyncAdapt_asyncpg_connection._handle_exception_no_connection(dbapi, raw)
    return raw, DBAPIError.instance("INSERT INTO steps", None, translated.value, dbapi.Error)


@pytest.mark.parametrize("which", [0, 1], ids=["raw", "wrapped"])
def test_the_drivers_own_data_error_is_refused_for_good(which: int) -> None:
    """Raised before anything is sent, with SQLSTATE 22000: the same value is refused again."""
    error = client_side_data_error()[which]

    with pytest.raises(_JobFailed) as failed:
        asyncio.run(_stored(raising(error), write=True))

    assert str(failed.value).endswith(", SQLSTATE 22000")
    assert MARKER not in str(failed.value)


@pytest.mark.parametrize("make", [refused, lambda: database_error("54000")], ids=["23", "54"])
def test_a_read_drops_the_job_where_a_write_fails_it(make: Any) -> None:
    """A read can come before the job can be failed, so it drops the job for any error."""
    with pytest.raises(_StoreUnreachable) as dropped:
        asyncio.run(_stored(raising(make()), write=False))
    with pytest.raises(_JobFailed):
        asyncio.run(_stored(raising(make()), write=True))

    assert not isinstance(dropped.value, _FailureRefused)


@pytest.mark.parametrize("state", FOR_GOOD)
def test_a_failure_refused_for_good_drops_the_job(state: str) -> None:
    with pytest.raises(_FailureRefused):
        asyncio.run(_stored(raising(database_error(state)), write=True, failing=True))


def test_a_failure_refused_for_now_is_an_unreachable_store() -> None:
    with pytest.raises(_StoreUnreachable) as dropped:
        asyncio.run(_stored(raising(database_error("40P01")), write=True, failing=True))

    assert not isinstance(dropped.value, _FailureRefused)


def test_a_value_refused_before_it_is_sent_passes_through() -> None:
    """Such as a payload `check_json` refuses: the job fails on it as a crash."""
    with pytest.raises(InvalidPayload):
        asyncio.run(_stored(raising(InvalidPayload("a value of type bytes")), write=True))


# The tokens of a refused step


def a_lease() -> Lease:
    return Lease(JOB, 1, timedelta(seconds=30), claimed_at=time.monotonic())


def test_a_refused_step_hands_its_tokens_to_the_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def append_step(*_: Any, **__: Any) -> None:
        raise database_error("54000")

    monkeypatch.setattr(held, "append_step", append_step)
    writer = StepWriter(None, a_lease(), last_seq=2)  # type: ignore[arg-type]

    with pytest.raises(_JobFailed) as failed:
        asyncio.run(writer.append(StepKind.MODEL_RESPONSE, {}, tokens=12))

    assert failed.value.tokens == 12
    assert (writer.tokens_added, writer.last_seq) == (0, 2)


def a_job() -> Job:
    now = datetime.now(UTC)
    return Job(
        id=JOB,
        status=JobStatus.RUNNING,
        spec={},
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


def test_the_failure_adds_the_tokens_no_step_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[tuple[str, int]] = []

    async def fail(engine: Any, *, job_id: UUID, lease_epoch: int, error: str, tokens: int) -> Any:
        written.append((error, tokens))
        return SimpleNamespace(seq=3, kind=StepKind.ERROR)

    async def body(running: Any) -> Any:
        raise _JobFailed("the database refused a write", tokens=7)

    async def read(engine: Any, job_id: UUID) -> list[Any]:
        return []

    async def time_left(engine: Any, deadline: datetime) -> float:
        return 3600.0

    monkeypatch.setattr(held, "fail", fail)
    run = run_held(
        None,  # type: ignore[arg-type]
        a_job(),
        a_lease(),
        asyncio.Event(),
        Halt(JOB),
        body,
        read=read,
        time_left=time_left,
    )

    assert asyncio.run(run) is JobStatus.FAILED
    assert written == [("the database refused a write", 7)]


def run_failing(monkeypatch: pytest.MonkeyPatch, refuse: Any) -> tuple[Any, list[int]]:
    """run_held on a job whose body fails with 12 tokens no step counted, against a store
    whose `held.fail` raises `refuse(tokens)` when that returns an error."""
    sent: list[int] = []

    async def fail(engine: Any, *, job_id: UUID, lease_epoch: int, error: str, tokens: int) -> Any:
        sent.append(tokens)
        if (refusal := refuse(tokens)) is not None:
            raise refusal
        return SimpleNamespace(seq=3, kind=StepKind.ERROR)

    async def body(running: Any) -> Any:
        raise _JobFailed("the database refused a write", tokens=12)

    async def read(engine: Any, job_id: UUID) -> list[Any]:
        return []

    async def time_left(engine: Any, deadline: datetime) -> float:
        return 3600.0

    monkeypatch.setattr(held, "fail", fail)
    run = run_held(
        None,  # type: ignore[arg-type]
        a_job(),
        a_lease(),
        asyncio.Event(),
        Halt(JOB),
        body,
        read=read,
        time_left=time_left,
    )
    try:
        return asyncio.run(run), sent
    except Exception as error:
        return error, sent


def test_a_failure_refused_for_its_tokens_goes_in_without_them(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A store that refuses any change of the count: the job still fails once."""
    caplog.set_level(logging.WARNING, logger="runtime.worker")

    ended, sent = run_failing(monkeypatch, lambda tokens: refused() if tokens else None)

    assert ended is JobStatus.FAILED
    assert sent == [12, 0]
    (record,) = [
        record
        for record in caplog.records
        if record.getMessage() == "failure refused with its tokens: sent again without them"
    ]
    assert record.__dict__["tokens"] == 12
    assert record.__dict__["error"] == "IntegrityError (DriverError), SQLSTATE 23514"
    assert MARKER not in JsonFormatter().format(record)


def test_a_failure_refused_without_tokens_too_drops_the_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ended, sent = run_failing(monkeypatch, lambda tokens: refused())

    assert isinstance(ended, _FailureRefused)
    assert sent == [12, 0]


def test_a_failure_refused_for_now_is_not_sent_again(monkeypatch: pytest.MonkeyPatch) -> None:
    ended, sent = run_failing(monkeypatch, lambda tokens: database_error("40P01"))

    assert isinstance(ended, _StoreUnreachable)
    assert not isinstance(ended, _FailureRefused)
    assert sent == [12]


def test_a_failure_with_negative_tokens_is_refused_before_anything_is_sent() -> None:
    """The engine is None: anything sent would fail otherwise."""
    with pytest.raises(ValueError, match="tokens must not be negative"):
        asyncio.run(
            held.fail(None, job_id=JOB, lease_epoch=1, error="failed", tokens=-1)  # type: ignore[arg-type]
        )


# A job whose ending step is refused: passed over for a while


def test_a_job_is_passed_over_for_the_backoff_and_logged_by_its_sqlstate(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = [100.0]
    passed = PassedOver(timedelta(seconds=30), clock=lambda: now[0])
    caplog.set_level(logging.WARNING, logger="runtime.store")

    passed.add(JOB, refused())

    assert passed.ids() == [JOB]
    now[0] = 129.9
    assert passed.ids() == [JOB]
    now[0] = 130.0
    assert passed.ids() == []
    (record,) = caplog.records
    line = JsonFormatter().format(record)
    assert record.getMessage() == "job passed over: the database refused the step that ends it"
    assert record.__dict__["error"] == "IntegrityError (DriverError), SQLSTATE 23514"
    assert MARKER not in line


# The start check of a worker that summarises

KINDS_0011 = "CHECK ((kind = ANY (ARRAY['model_request'::text, 'notification_sent'::text])))"
KINDS_0012 = KINDS_0011.replace("])))", ", 'summary'::text])))")


class Conn:
    """Answers the one query of the check with a stored definition."""

    def __init__(self, definition: Any) -> None:
        self.definition = definition

    async def execute(self, statement: Any) -> Any:
        assert "steps_kind_valid" in str(statement)
        return self

    def scalar_one_or_none(self) -> Any:
        return self.definition


def test_a_schema_with_the_summary_kind_passes() -> None:
    asyncio.run(check_holds_summaries(Conn(KINDS_0012)))  # type: ignore[arg-type]


@pytest.mark.parametrize("definition", [KINDS_0011, None, ""], ids=["0011", "no-check", "empty"])
def test_a_schema_without_the_summary_kind_is_refused(definition: Any) -> None:
    with pytest.raises(SchemaError) as refusal:
        asyncio.run(check_holds_summaries(Conn(definition)))  # type: ignore[arg-type]

    assert "SUMMARY_TRIGGER" in str(refusal.value)
    assert "0012" in str(refusal.value)


class Engine:
    def __init__(self, definition: Any) -> None:
        self.definition = definition

    @contextlib.asynccontextmanager
    async def connect(self) -> AsyncIterator[Conn]:
        yield Conn(self.definition)


async def no_role_check(conn: Any) -> None:
    return None


def start(definition: Any, *, summaries: bool = False, container_steps: bool = False) -> bool:
    async def run() -> bool:
        # Without the refusal the check passes or tries again: bounded, so
        # that either is a failure of the test and not a hang.
        return await asyncio.wait_for(
            wait_for_app_role(
                Engine(definition),  # type: ignore[arg-type]
                asyncio.Event(),
                retry_seconds=0.01,
                summaries=summaries,
                container_steps=container_steps,
            ),
            5,
        )

    return asyncio.run(run())


def test_a_worker_that_summarises_does_not_start_on_an_older_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(roles, "check_app_role", no_role_check)

    with pytest.raises(SchemaError):
        start(KINDS_0011, summaries=True)


def test_a_worker_without_a_trigger_starts_on_an_older_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(roles, "check_app_role", no_role_check)

    assert start(KINDS_0011, summaries=False) is True
    assert start(KINDS_0012, summaries=True) is True


# The start check of a worker that runs `claude_code` jobs

KINDS_0014 = KINDS_0012.replace("])))", ", 'container_started'::text, 'container_ended'::text])))")
ONE_OF_TWO = KINDS_0012.replace("])))", ", 'container_started'::text])))")


def test_a_schema_with_both_container_kinds_passes() -> None:
    asyncio.run(check_holds_container_steps(Conn(KINDS_0014)))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "definition", [KINDS_0012, ONE_OF_TWO, None, ""], ids=["0013", "one-kind", "no-check", "empty"]
)
def test_a_schema_without_the_container_kinds_is_refused(definition: Any) -> None:
    with pytest.raises(SchemaError) as refusal:
        asyncio.run(check_holds_container_steps(Conn(definition)))  # type: ignore[arg-type]

    assert "WORKER_KINDS includes claude_code" in str(refusal.value)
    assert "0014" in str(refusal.value)


def test_a_worker_that_runs_claude_code_does_not_start_on_an_older_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(roles, "check_app_role", no_role_check)

    with pytest.raises(SchemaError, match="0014"):
        start(KINDS_0012, container_steps=True)


def test_a_worker_that_runs_only_agent_jobs_starts_on_an_older_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(roles, "check_app_role", no_role_check)

    assert start(KINDS_0012, summaries=True) is True
    assert start(KINDS_0014, summaries=True, container_steps=True) is True
