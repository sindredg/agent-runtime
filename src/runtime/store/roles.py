"""The two database roles, and the check that the services use the right one.

The owner runs the migrations and owns the tables. The app role, used by the
API and the worker, may read and add steps but not change them, and cannot
switch a trigger off (ADR 0013). Migrations 0006 and 0007 grant its rights.

The same start check refuses either service on a schema without a job's
kind (migration 0013), and a worker that would write summaries (ADR 0033),
or run `claude_code` jobs, on a schema that cannot hold their steps.
"""

import asyncio
import contextlib
import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from runtime.store.engine import DatabaseUrlError
from runtime.store.errors import named

# The name migration 0006 grants to.
APP_ROLE = "runtime_app"

# Seconds between two tries of the start check while the database cannot be reached.
RETRY_SECONDS = 2.0

log = logging.getLogger(__name__)


class RoleError(Exception):
    """The service's database role could change the step log or switch its protection off."""


# One row: what the connection's role may do that the app role may not.
_RIGHTS = text(
    """
    SELECT r.rolname AS name,
           r.rolsuper AS superuser,
           -- A member of the owner can alter the tables, and disable or drop
           -- their triggers.
           pg_has_role(r.oid, s.relowner, 'MEMBER')
               OR pg_has_role(r.oid, j.relowner, 'MEMBER') AS owner,
           has_any_column_privilege(r.oid, s.oid, 'UPDATE')
               OR has_table_privilege(r.oid, s.oid, 'DELETE, TRUNCATE, TRIGGER')
               AS changes_steps,
           has_column_privilege(r.oid, j.oid, 'head_seq', 'INSERT, UPDATE')
               OR has_column_privilege(r.oid, j.oid, 'head_hash', 'INSERT, UPDATE')
               AS writes_head,
           -- The id ties a job to its steps; the kind picks its runner.
           has_column_privilege(r.oid, j.oid, 'id', 'UPDATE') AS updates_id,
           has_column_privilege(r.oid, j.oid, 'kind', 'UPDATE') AS updates_kind,
           has_function_privilege(r.oid, 'public.steps_chain()', 'EXECUTE') AS runs_chain,
           has_schema_privilege(r.oid, 'public', 'CREATE') AS creates
      FROM pg_roles r,
           pg_class s,
           pg_class j
     WHERE r.rolname = current_user
       AND s.oid = 'public.steps'::regclass
       AND j.oid = 'public.jobs'::regclass
    """
)


class SchemaError(Exception):
    """The database's schema is older than a setting of the service needs."""


# The check on a step's kind, as the database holds it. The app role cannot
# read the migration's revision, and the question is what a step may be.
_STEP_KINDS = text(
    """
    SELECT pg_get_constraintdef(c.oid)
      FROM pg_constraint c
     WHERE c.conrelid = 'public.steps'::regclass
       AND c.conname = 'steps_kind_valid'
    """
)


async def check_holds_summaries(conn: AsyncConnection) -> None:
    """Raise SchemaError unless the step log takes a `summary` step (migration 0012).

    A worker that summarises on an older schema pays for each summary and
    cannot store it. Asked only of a worker with a trigger of its own: one
    that takes over a job with a logged trigger is not asked, and is refused
    the step instead, which fails the job.
    """
    definition = (await conn.execute(_STEP_KINDS)).scalar_one_or_none()
    if not isinstance(definition, str) or "'summary'" not in definition:
        raise SchemaError(
            "SUMMARY_TRIGGER is set and the database cannot hold a summary step."
            " Run the migrations to 0012 or later, or unset SUMMARY_TRIGGER (ADR 0033)."
        )


async def check_holds_container_steps(conn: AsyncConnection) -> None:
    """Raise SchemaError unless the step log takes both container steps (migration 0014).

    A worker that runs `claude_code` jobs logs each start and end of a job's
    container. On an older schema it could start a container and not record it.
    """
    definition = (await conn.execute(_STEP_KINDS)).scalar_one_or_none()
    if not isinstance(definition, str) or not all(
        f"'{kind}'" in definition for kind in ("container_started", "container_ended")
    ):
        raise SchemaError(
            "WORKER_KINDS includes claude_code and the database cannot hold a container step."
            " Run the migrations to 0014 or later, or leave claude_code out of WORKER_KINDS."
        )


# Whether `jobs` has the column migration 0013 adds. Read from the catalog,
# which shows a column the role has no right on.
_HAS_KIND = text(
    """
    SELECT EXISTS (
        SELECT FROM pg_attribute
         WHERE attrelid = 'public.jobs'::regclass
           AND attname = 'kind'
           AND NOT attisdropped
    )
    """
)


async def check_app_role(conn: AsyncConnection) -> None:
    """Raise RoleError unless the connection's role is limited like the app role.

    Connected as the owner, the API and the worker would run, and nothing in
    the database would stop them changing a step.

    Raises SchemaError first when `jobs` has no `kind` (migration 0013): each
    claim and each job route would fail on it, and the rights check names it.
    """
    if not (await conn.execute(_HAS_KIND)).scalar_one():
        raise SchemaError(
            "the database's jobs table has no kind column. Run the migrations to 0013 or later."
        )
    row = (await conn.execute(_RIGHTS)).one()
    problems = [
        problem
        for found, problem in [
            (row.superuser, "is a superuser"),
            (row.owner, "owns the tables"),
            (row.changes_steps, "may change or delete steps, or add a trigger to them"),
            (row.writes_head, "may write the head of the step log"),
            (row.updates_id, "may update jobs.id"),
            (row.updates_kind, "may update jobs.kind"),
            (row.runs_chain, "may hang the chain's trigger on a table of its own"),
            (row.creates, "may create objects in the schema"),
        ]
        if found
    ]
    if problems:
        raise RoleError(
            f"the database role {row.name!r} {' and '.join(problems)}."
            f" Connect as {APP_ROLE!r}: DATABASE_URL names the role (ADR 0013)."
        )


async def wait_for_app_role(
    engine: AsyncEngine,
    stop: asyncio.Event,
    retry_seconds: float = RETRY_SECONDS,
    *,
    summaries: bool = False,
    container_steps: bool = False,
) -> bool:
    """Run the start check once the database answers. False if `stop` was set first.

    The API and the worker call this before they start. A database that
    cannot be reached yet is tried again, as the worker's loop does. A role
    with too many rights raises RoleError at once: waiting does not fix it.
    A schema without a job's kind raises SchemaError the same way.
    With `summaries`, a schema that cannot hold a summary step raises
    SchemaError the same way; with `container_steps`, one that cannot hold
    the steps of a `claude_code` job's container.

    A URL the driver refuses before it connects raises DatabaseUrlError at
    once. A failed try is logged by `named`, without its text: the driver's
    text can repeat a query value of the URL, and the server's can name a
    role.
    """
    while not stop.is_set():
        connected = False
        try:
            async with engine.connect() as conn:
                connected = True
                await check_app_role(conn)
                if summaries:
                    await check_holds_summaries(conn)
                if container_steps:
                    await check_holds_container_steps(conn)
        except RoleError, SchemaError:
            raise
        except Exception as error:
            if not connected:
                _refuse_url(error)
            log.warning(
                "the database role could not be checked; trying again",
                extra={"error": named(error)},
            )
        else:
            return True
        # The pause before the next try ends early when the service is stopped.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), retry_seconds)
    return False


def _refuse_url(error: Exception) -> None:
    """Raise DatabaseUrlError when the driver refused the URL itself, before it connected.

    Trying again does not help, and the key or the value it names may be
    the tail of a password that was not URL-encoded.
    """
    if isinstance(error, TypeError) and "unexpected keyword argument" in str(error):
        # asyncpg refuses a query key it does not know.
        raise DatabaseUrlError(
            "the database URL has a query parameter the driver does not take;"
            " its password must be URL-safe"
        ) from None
    if isinstance(error, ValueError):
        # asyncpg refuses a value it cannot use, such as `command_timeout`.
        raise DatabaseUrlError(
            "the database URL has a query value the driver cannot use;"
            " its password must be URL-safe"
        ) from None


async def allow_login(conn: AsyncConnection, password: str, role: str = APP_ROLE) -> None:
    """Let `role` log in with `password`. Run as the owner, after the migrations.

    `ALTER ROLE` takes no bind parameters. The role and the password go in as
    settings local to the transaction, and `format` quotes both in the
    server, so nothing is quoted here.
    """
    if not password:
        raise ValueError("the app role's password is empty")
    await conn.execute(
        text(
            "SELECT set_config('runtime.login_role', :role, true),"
            " set_config('runtime.login_password', :password, true)"
        ),
        {"role": role, "password": password},
    )
    await conn.execute(
        text(
            """
            DO $$
            BEGIN
                EXECUTE format(
                    'ALTER ROLE %I LOGIN PASSWORD %L',
                    current_setting('runtime.login_role'),
                    current_setting('runtime.login_password')
                );
            END
            $$
            """
        )
    )
