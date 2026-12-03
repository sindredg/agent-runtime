"""A write the database refuses fails the job once, and no error text of the server is kept.

The server's text for a refused row holds the start of each value of the
row, so neither the job's error nor the worker's log may repeat it.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from runtime.store import roles
from runtime.store.errors import named
from runtime.store.roles import (
    SchemaError,
    check_holds_container_steps,
    check_holds_summaries,
    wait_for_app_role,
)
from runtime.worker.agent import _FailureRefused, _JobFailed, _stored, _StoreUnreachable

MARKER = "payload-marker"
DETAIL = f'new row for relation "steps" violates check constraint\nDETAIL: ({MARKER}'


class DriverError(Exception):
    """Stands for the driver's error: the server's text and its SQLSTATE."""

    def __init__(self, sqlstate: Any) -> None:
        super().__init__(DETAIL)
        self.sqlstate = sqlstate


def refused(sqlstate: Any = "23514") -> IntegrityError:
    return IntegrityError("INSERT INTO steps", None, DriverError(sqlstate))


async def raising(error: BaseException) -> None:
    raise error


def test_a_refused_step_fails_the_job_without_the_servers_text() -> None:
    assert MARKER in str(refused())

    with pytest.raises(_JobFailed) as failed:
        asyncio.run(_stored(raising(refused())))

    assert str(failed.value) == (
        "the database refused a write: IntegrityError (DriverError), SQLSTATE 23514"
    )


def test_a_refused_failure_drops_the_job() -> None:
    # The job's failure is itself the refused write: nothing is left to fail into.
    with pytest.raises(_FailureRefused) as dropped:
        asyncio.run(_stored(raising(refused()), failing=True))

    assert str(dropped.value) == "IntegrityError (DriverError), SQLSTATE 23514"


def test_a_database_error_drops_the_job_without_its_text() -> None:
    error = OperationalError("SELECT 1", None, DriverError("08006"))

    with pytest.raises(_StoreUnreachable) as dropped:
        asyncio.run(_stored(raising(error)))

    assert str(dropped.value) == "OperationalError (DriverError), SQLSTATE 08006"
    assert MARKER not in str(dropped.value)


@pytest.mark.parametrize("error", [ConnectionRefusedError(MARKER), TimeoutError(MARKER)])
def test_a_network_error_is_named_by_its_type(error: BaseException) -> None:
    with pytest.raises(_StoreUnreachable) as dropped:
        asyncio.run(_stored(raising(error)))

    assert str(dropped.value) == type(error).__name__


def test_an_os_error_keeps_its_number_and_the_pools_timeout_its_module() -> None:
    assert named(ConnectionRefusedError(111, MARKER)) == "ConnectionRefusedError, errno 111"
    assert named(PoolTimeout(MARKER)) == "sqlalchemy.exc.TimeoutError"
    assert named(TimeoutError(MARKER)) == "TimeoutError"


@pytest.mark.parametrize("sqlstate", [None, 23514, "2351", "23514; x", MARKER, "23\n14"])
def test_a_sqlstate_that_is_not_five_letters_or_digits_is_left_out(sqlstate: Any) -> None:
    assert named(refused(sqlstate)) == "IntegrityError (DriverError)"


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
