"""`runtime verify`: recompute the step log's hash chain from the database.

It connects to Postgres, not to the API, so it also checks a stack whose
API is down, or a restored copy of the database (ADR 0016). It only reads,
in a read-only transaction, and the app role is enough.

Exit status: 0 when every chain holds, 1 when a mismatch was found, 2 when a
job could not be checked and no mismatch was found. The database URL is never
printed: it holds a password.
"""

from collections.abc import Sequence
from typing import TextIO
from uuid import UUID

from asyncpg import PostgresError, PostgresWarning
from asyncpg.exceptions import InterfaceError, InternalClientError
from sqlalchemy import text
from sqlalchemy.exc import ArgumentError, DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from runtime.store.chain import ChainCheck, UnknownJob, verify_job
from runtime.store.engine import DatabaseUrlError, create_engine
from runtime.text import one_line

# The stack's development default for the app role, published on localhost.
DEFAULT_DATABASE_URL = "postgresql://runtime_app:runtime-app-dev@127.0.0.1:5432/runtime"

EXIT_HOLDS = 0
EXIT_MISMATCH = 1
EXIT_CANNOT_CHECK = 2

# The most characters of an error's text shown. For a name with an IPv4 and
# an IPv6 address, asyncio joins both connect errors into one of about 125.
TEXT_LIMIT = 200

_ALL_JOBS = text("SELECT id FROM jobs ORDER BY created_at, id")


def _report(job_id: UUID, check: ChainCheck, out: TextIO, *, quiet: bool) -> None:
    if not check.mismatches:
        if not quiet:
            print(f"{job_id}: holds, {check.steps} steps", file=out)
        return
    for mismatch in check.mismatches:
        where = "head" if mismatch.seq is None else f"step {mismatch.seq}"
        print(f"{job_id}: {where}: {mismatch.reason}", file=out)


def _reason(error: BaseException) -> str:
    """One line about a database error, without the URL or the statement.

    A network error and this module's own keep their text, passed through
    `one_line` and cut to TEXT_LIMIT. The driver's other errors, such as a
    refused `command_timeout` or `gsslib`, repeat the value of a query
    parameter, which can be the tail of a password that was not URL-encoded.

    An error the server sent shows its class and SQLSTATE, none of its text:
    that text names the user it refused, which a `user=` parameter sets.
    The SQLSTATE comes from the server too, so it is shown only in its own
    shape, five ASCII letters or digits.
    """
    cause: BaseException = error
    if isinstance(error, DBAPIError) and error.orig is not None:
        # The driver's own error is behind SQLAlchemy's adapter.
        cause = error.orig.__cause__ or error.orig
    name = type(cause).__name__
    if isinstance(cause, (PostgresError, PostgresWarning)):
        state = getattr(cause, "sqlstate", None)
        if isinstance(state, str) and len(state) == 5 and state.isascii() and state.isalnum():
            return f"{name} ({state})"
        return name
    if isinstance(cause, TypeError) and "unexpected keyword argument" in str(cause):
        # asyncpg names the query key it refused.
        return f"{name}: the URL has a query parameter the driver does not take"
    if not isinstance(cause, (OSError, DatabaseUrlError)):
        return f"{name}: its text is not shown, as it can repeat a part of the URL"
    line = one_line(str(cause))
    if len(line) > TEXT_LIMIT:
        line = line[: TEXT_LIMIT - 3] + "..."
    return f"{name}: {line}"


async def _connect(engine: AsyncEngine) -> AsyncConnection:
    try:
        return await engine.connect()
    except AttributeError:
        # asyncpg takes a `loop=` query parameter as its event loop, and
        # fails on the text. Caught here only: elsewhere it is a fault.
        raise DatabaseUrlError("the URL has a query parameter the driver cannot use") from None


async def verify(
    database_url: str, job_ids: Sequence[UUID] | None, out: TextIO, err: TextIO
) -> int:
    """Check the chains of `job_ids`, or of every job when it is None. Returns the exit status."""
    mismatched = unknown = checked = 0
    # Checking every job, only the ones with a mismatch are named.
    quiet = job_ids is None
    try:
        engine = create_engine(database_url, application_name="runtime-verify")
    except ArgumentError, ValueError:
        # Never the error's own text: for a port that is not a number the
        # library repeats that part of the URL, which can be the password.
        print("runtime: cannot check: the database URL cannot be read", file=err)
        return EXIT_CANNOT_CHECK
    try:
        conn = await _connect(engine)
        try:
            await conn.execute(text("SET TRANSACTION READ ONLY"))
            # One statement per job: a by-hand check, not a hot path.
            if job_ids is None:
                job_ids = [row.id for row in await conn.execute(_ALL_JOBS)]
            job_ids = list(dict.fromkeys(job_ids))
            for job_id in job_ids:
                try:
                    check = await verify_job(conn, job_id)
                except UnknownJob:
                    print(f"{job_id}: no such job", file=err)
                    unknown += 1
                    continue
                checked += 1
                mismatched += bool(check.mismatches)
                _report(job_id, check, out, quiet=quiet)
            await conn.rollback()
        finally:
            await conn.close()
    # TypeError: asyncpg refuses a URL parameter it does not know, such as
    # libpq's `sslmode`. ValueError: it refuses the value of one it knows.
    # PostgresWarning: a server error of SQLSTATE class 01 or 02, which
    # asyncpg builds apart from PostgresError. The driver's own errors,
    # PostgresError among them, come unwrapped from reading the streamed log.
    except (
        SQLAlchemyError,
        OSError,
        TypeError,
        ValueError,
        PostgresWarning,
        PostgresError,
        InterfaceError,
        InternalClientError,
    ) as error:
        print(f"runtime: cannot check the database: {_reason(error)}", file=err)
        return EXIT_MISMATCH if mismatched else EXIT_CANNOT_CHECK
    finally:
        await engine.dispose()
    print(f"{checked} jobs checked, {mismatched} with a mismatch", file=out)
    if mismatched:
        return EXIT_MISMATCH
    return EXIT_CANNOT_CHECK if unknown else EXIT_HOLDS
