"""The migrations apply to an empty database and downgrade cleanly.

Each test runs against a real Postgres server and its own new database.
"""

import asyncio
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from .conftest import REPO_ROOT, Connection, alembic, on

JOB_COLUMNS = {
    "id",
    "status",
    "spec",
    "token_budget",
    "tokens_used",
    "deadline",
    "not_before",
    "lease_owner",
    "lease_expires_at",
    "lease_epoch",
    "takeovers",
    "cancel_requested",
    "error",
    "created_at",
    "head_seq",
    "head_hash",
    "kind",
}
STEP_COLUMNS = {"job_id", "seq", "kind", "payload", "lease_epoch", "created_at", "hash"}

JOB_STATUSES = [
    "queued",
    "running",
    "waiting",
    "needs_approval",
    "succeeded",
    "failed",
    "cancelled",
]
STEP_KINDS = [
    "model_request",
    "model_response",
    "tool_intent",
    "tool_result",
    "error",
    "approval_requested",
    "approval_given",
    "approval_denied",
    "summary",
    "container_started",
    "container_ended",
]

DEADLINE = datetime.now(UTC) + timedelta(hours=1)

INSERT_JOB = "INSERT INTO jobs (spec, token_budget, deadline) VALUES ('{}', 1000, $1) RETURNING id"
INSERT_STEP = (
    "INSERT INTO steps (job_id, seq, kind, payload, lease_epoch) VALUES ($1, $2, $3, '{}', 1)"
)


async def public_objects(conn: Connection) -> set[tuple[str, str]]:
    """Every table, index, sequence, view, type and function in the public schema.

    Alembic's own version table is left out; it stays after a downgrade.
    """
    rows = await conn.fetch(
        """
        SELECT 'relation' AS catalog, relname AS name FROM pg_class
         WHERE relnamespace = 'public'::regnamespace
        UNION ALL
        SELECT 'type', typname FROM pg_type WHERE typnamespace = 'public'::regnamespace
        UNION ALL
        SELECT 'function', proname FROM pg_proc WHERE pronamespace = 'public'::regnamespace
        """
    )
    return {(r["catalog"], r["name"]) for r in rows if "alembic_version" not in r["name"]}


async def columns(conn: Connection, table: str) -> set[str]:
    rows = await conn.fetch(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = $1",
        table,
    )
    return {r["column_name"] for r in rows}


async def current_revision(conn: Connection) -> str | None:
    revision: str | None = await conn.fetchval("SELECT version_num FROM alembic_version")
    return revision


def head_revision() -> str | None:
    """The newest revision in the migrations directory."""
    config = Config(toml_file=REPO_ROOT / "pyproject.toml")
    return ScriptDirectory.from_config(config).get_current_head()


def test_upgrade_then_downgrade_then_upgrade(empty_database_url: str) -> None:
    url = empty_database_url
    assert on(url, public_objects) == set()

    alembic(url, "upgrade", "head")
    assert on(url, lambda c: columns(c, "jobs")) == JOB_COLUMNS
    assert on(url, lambda c: columns(c, "steps")) == STEP_COLUMNS
    assert on(url, current_revision) == head_revision()

    # Downgrading removes everything the migrations created.
    alembic(url, "downgrade", "base")
    assert on(url, public_objects) == set()
    assert on(url, current_revision) is None

    # What the downgrade leaves behind accepts the migrations again.
    alembic(url, "upgrade", "head")
    assert on(url, current_revision) == head_revision()


def test_stack_database_is_at_head(stack_database_url: str) -> None:
    """The migrate service brought the stack's own database to the newest revision."""
    assert on(stack_database_url, current_revision) == head_revision()


def test_table_definitions_match_the_migrations(migrated_owner_url: str) -> None:
    """`alembic check` exits non-zero when runtime.store.schema and the database differ."""
    alembic(migrated_owner_url, "check")


def test_new_job_gets_defaults(migrated_owner_url: str) -> None:
    async def body(conn: Connection) -> asyncpg.Record | None:
        job_id = await conn.fetchval(INSERT_JOB, DEADLINE)
        return await conn.fetchrow("SELECT * FROM jobs WHERE id = $1", job_id)

    job = on(migrated_owner_url, body)
    assert job is not None
    assert job["id"].version == 7
    assert job["status"] == "queued"
    assert job["tokens_used"] == 0
    assert job["lease_epoch"] == 0
    assert job["takeovers"] == 0
    assert job["cancel_requested"] is False
    assert job["lease_owner"] is None
    assert job["lease_expires_at"] is None
    assert job["not_before"] is None
    assert job["error"] is None
    assert job["created_at"] is not None


def test_every_job_status_and_step_kind_is_accepted(migrated_owner_url: str) -> None:
    async def body(conn: Connection) -> None:
        job_id = await conn.fetchval(INSERT_JOB, DEADLINE)
        # A running job needs a lease (ADR 0023). Any other status may keep one.
        await conn.execute(
            "UPDATE jobs SET lease_owner = 'worker-1', lease_expires_at = now() WHERE id = $1",
            job_id,
        )
        for status in JOB_STATUSES:
            await conn.execute("UPDATE jobs SET status = $1 WHERE id = $2", status, job_id)
        for seq, kind in enumerate(STEP_KINDS, start=1):
            await conn.execute(INSERT_STEP, job_id, seq, kind)

    on(migrated_owner_url, body)


@pytest.mark.parametrize(
    "change",
    [
        "status = 'paused'",
        "tokens_used = -1",
        "token_budget = -1",
        "lease_epoch = -1",
        "takeovers = -1",
        "takeovers = NULL",
        "lease_owner = 'worker-1'",
        "lease_expires_at = now()",
        # A running job without a lease: nothing would ever end it (ADR 0023).
        "status = 'running'",
        "token_budget = NULL",
        "deadline = NULL",
        "spec = NULL",
    ],
)
def test_job_rejects(migrated_owner_url: str, change: str) -> None:
    async def body(conn: Connection) -> None:
        job_id = await conn.fetchval(INSERT_JOB, DEADLINE)
        await conn.execute(f"UPDATE jobs SET {change} WHERE id = $1", job_id)  # noqa: S608

    with pytest.raises(asyncpg.IntegrityConstraintViolationError):
        on(migrated_owner_url, body)


def test_lease_owner_and_expiry_are_accepted_together(migrated_owner_url: str) -> None:
    async def body(conn: Connection) -> None:
        job_id = await conn.fetchval(INSERT_JOB, DEADLINE)
        await conn.execute(
            "UPDATE jobs SET lease_owner = 'worker-1', lease_expires_at = now() WHERE id = $1",
            job_id,
        )

    on(migrated_owner_url, body)


def test_duplicate_step_seq_is_rejected(migrated_owner_url: str) -> None:
    async def body(conn: Connection) -> None:
        job_id = await conn.fetchval(INSERT_JOB, DEADLINE)
        await conn.execute(INSERT_STEP, job_id, 1, "model_request")
        await conn.execute(INSERT_STEP, job_id, 1, "model_response")

    with pytest.raises(asyncpg.UniqueViolationError):
        on(migrated_owner_url, body)


def test_same_seq_in_two_jobs_is_accepted(migrated_owner_url: str) -> None:
    async def body(conn: Connection) -> None:
        for _ in range(2):
            job_id = await conn.fetchval(INSERT_JOB, DEADLINE)
            await conn.execute(INSERT_STEP, job_id, 1, "model_request")

    on(migrated_owner_url, body)


def test_step_for_unknown_job_is_rejected(migrated_owner_url: str) -> None:
    async def body(conn: Connection) -> None:
        await conn.execute(INSERT_STEP, "00000000-0000-7000-8000-000000000000", 1, "model_request")

    with pytest.raises(asyncpg.ForeignKeyViolationError):
        on(migrated_owner_url, body)


def test_job_with_steps_cannot_be_deleted(migrated_owner_url: str) -> None:
    async def body(conn: Connection) -> None:
        job_id = await conn.fetchval(INSERT_JOB, DEADLINE)
        await conn.execute(INSERT_STEP, job_id, 1, "model_request")
        await conn.execute("DELETE FROM jobs WHERE id = $1", job_id)

    with pytest.raises(asyncpg.ForeignKeyViolationError):
        on(migrated_owner_url, body)


@pytest.mark.parametrize(("seq", "kind"), [(0, "model_request"), (1, "thought")])
def test_step_rejects(migrated_owner_url: str, seq: int, kind: str) -> None:
    async def body(conn: Connection) -> None:
        job_id = await conn.fetchval(INSERT_JOB, DEADLINE)
        await conn.execute(INSERT_STEP, job_id, seq, kind)

    with pytest.raises(asyncpg.CheckViolationError):
        on(migrated_owner_url, body)


def test_the_denial_step_kind_arrives_with_its_migration_and_leaves_with_it(
    empty_database_url: str,
) -> None:
    url = empty_database_url

    async def add(conn: Connection, kind: str) -> None:
        job_id = await conn.fetchval(INSERT_JOB, DEADLINE)
        await conn.execute(INSERT_STEP, job_id, 1, kind)

    alembic(url, "upgrade", "0004")
    with pytest.raises(asyncpg.CheckViolationError):
        on(url, lambda c: add(c, "approval_denied"))

    alembic(url, "upgrade", "0005")
    on(url, lambda c: add(c, "approval_given"))
    on(url, lambda c: add(c, "approval_denied"))
    # A kind that never existed is still refused.
    with pytest.raises(asyncpg.CheckViolationError):
        on(url, lambda c: add(c, "thought"))

    # A log that holds a denial is not cut to fit the older schema.
    with pytest.raises(subprocess.CalledProcessError):
        alembic(url, "downgrade", "0004")
    assert on(url, current_revision) == "0005"

    async def forget(conn: Connection) -> None:
        await conn.execute("DELETE FROM steps WHERE kind = 'approval_denied'")

    on(url, forget)
    alembic(url, "downgrade", "0004")
    with pytest.raises(asyncpg.CheckViolationError):
        on(url, lambda c: add(c, "approval_denied"))


def test_the_summary_step_kind_arrives_with_0012_and_a_summary_blocks_the_downgrade(
    empty_database_url: str,
) -> None:
    """ADR 0033: the downgrade refuses while the log holds a summary."""
    url = empty_database_url

    async def add(conn: Connection, kind: str) -> None:
        job_id = await conn.fetchval(INSERT_JOB, DEADLINE)
        await conn.execute(INSERT_STEP, job_id, 1, kind)

    alembic(url, "upgrade", "0011")
    with pytest.raises(asyncpg.CheckViolationError):
        on(url, lambda c: add(c, "summary"))

    # Up and down with no summary in the table.
    alembic(url, "upgrade", "0012")
    alembic(url, "downgrade", "0011")
    assert on(url, current_revision) == "0011"
    alembic(url, "upgrade", "0012")

    on(url, lambda c: add(c, "summary"))
    # A log that holds a summary is not cut to fit the older schema.
    with pytest.raises(subprocess.CalledProcessError):
        alembic(url, "downgrade", "0011")
    assert on(url, current_revision) == "0012"
    count = "SELECT count(*) FROM steps WHERE kind = 'summary'"
    assert on(url, lambda c: c.fetchval(count)) == 1


def downgrade(url: str, revision: str) -> subprocess.CompletedProcess[str]:
    """Run an alembic downgrade that may be refused, and keep what it said."""
    return subprocess.run(  # noqa: S603 - fixed command, arguments come from the tests
        [sys.executable, "-m", "alembic", "downgrade", revision],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


@pytest.mark.parametrize("kind", ["container_started", "container_ended"])
def test_the_container_step_kinds_arrive_with_0014_and_block_the_downgrade(
    empty_database_url: str, kind: str
) -> None:
    url = empty_database_url

    async def add(conn: Connection, kind: str) -> None:
        job_id = await conn.fetchval(INSERT_JOB, DEADLINE)
        await conn.execute(INSERT_STEP, job_id, 1, kind)

    alembic(url, "upgrade", "0013")
    with pytest.raises(asyncpg.CheckViolationError):
        on(url, lambda c: add(c, kind))

    # Up and down with no container step in the table.
    alembic(url, "upgrade", "0014")
    alembic(url, "downgrade", "0013")
    assert on(url, current_revision) == "0013"
    alembic(url, "upgrade", "0014")

    on(url, lambda c: add(c, kind))
    # A log that holds one is not cut to fit the older schema, and the
    # refusal says why.
    refused = downgrade(url, "0013")
    assert refused.returncode != 0
    assert "cannot downgrade below 0014: the step log holds 1 container steps" in refused.stderr
    assert on(url, current_revision) == "0014"
    count = "SELECT count(*) FROM steps WHERE kind = $1"
    assert on(url, lambda c: c.fetchval(count, kind)) == 1


def test_the_0014_downgrade_sees_a_container_step_stored_while_it_waits(
    empty_database_url: str,
) -> None:
    """A container step whose insert ends while the downgrade waits is still counted."""
    url = empty_database_url
    alembic(url, "upgrade", "head")

    async def body() -> tuple[int, str]:
        writer = await asyncpg.connect(url, timeout=5)
        watcher = await asyncpg.connect(url, timeout=5)
        try:
            job_id = await writer.fetchval(INSERT_JOB, DEADLINE)
            insert = writer.transaction()
            await insert.start()
            await writer.execute(INSERT_STEP, job_id, 1, "container_started")
            refused = asyncio.create_task(asyncio.to_thread(downgrade, url, "0013"))
            # The downgrade waits on the open insert's lock, with or without
            # its own lock; only then does the insert end.
            for _ in range(600):
                waiting = await watcher.fetchval(
                    "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation"
                    " WHERE c.relname = 'steps' AND NOT l.granted"
                    " AND l.database = (SELECT oid FROM pg_database"
                    " WHERE datname = current_database())"
                )
                if waiting:
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("the downgrade never waited on the open insert")
            await insert.commit()
            done = await asyncio.wait_for(refused, timeout=60)
            return done.returncode, done.stderr
        finally:
            await writer.close()
            await watcher.close()

    code, err = asyncio.run(body())
    assert code != 0
    assert "cannot downgrade below 0014: the step log holds 1 container steps" in err
    count = "SELECT count(*) FROM steps WHERE kind = 'container_started'"
    assert on(url, lambda c: c.fetchval(count)) == 1


def test_a_running_job_without_a_lease_gets_one_that_is_over_and_then_is_refused(
    empty_database_url: str,
) -> None:
    """ADR 0023: the migration repairs such a row, then the constraint refuses a new one."""
    url = empty_database_url
    alembic(url, "upgrade", "0008")

    async def jobs_before(conn: Connection) -> dict[str, object]:
        ids = {}
        for name, change in [
            ("bare", "status = 'running'"),
            ("held", "status = 'running', lease_owner = 'worker-1',"
                     " lease_expires_at = now() + interval '1 hour'"),
            ("queued", "status = 'queued'"),
        ]:  # fmt: skip
            job_id = await conn.fetchval(INSERT_JOB, DEADLINE)
            await conn.execute(f"UPDATE jobs SET {change} WHERE id = $1", job_id)  # noqa: S608
            ids[name] = job_id
        return ids

    ids = on(url, jobs_before)
    alembic(url, "upgrade", "0009")

    async def leases(conn: Connection) -> dict[str, tuple[object, bool | None]]:
        found = {}
        for name, job_id in ids.items():
            row = await conn.fetchrow(
                "SELECT lease_owner, lease_expires_at < clock_timestamp() AS over"
                " FROM jobs WHERE id = $1",
                job_id,
            )
            assert row is not None
            found[name] = (row["lease_owner"], row["over"])
        return found

    # The bare row has a lease that is over, so a claim takes it. The others are as they were.
    assert on(url, leases) == {
        "bare": ("migration 0009", True),
        "held": ("worker-1", False),
        "queued": (None, None),
    }

    async def bare_again(conn: Connection) -> None:
        job_id = await conn.fetchval(INSERT_JOB, DEADLINE)
        await conn.execute("UPDATE jobs SET status = 'running' WHERE id = $1", job_id)

    with pytest.raises(asyncpg.CheckViolationError, match="jobs_running_has_lease"):
        on(url, bare_again)

    alembic(url, "downgrade", "0008")
    on(url, bare_again)
