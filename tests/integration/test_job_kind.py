"""A job's kind against a real Postgres: the column, its check, and the claim filter.

A worker claims only the kinds it runs. A job of another kind is left as
it is, also by the branches of the claim that end a job.
"""

import asyncio
import os
import subprocess
import sys
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any
from uuid import UUID

import asyncpg
import httpx2
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from runtime.store.engine import create_engine
from runtime.store.jobs import (
    TAKEOVER_LIMIT,
    Job,
    cancel_job,
    claim_job,
    create_job,
    fail_overdue,
    get_job,
)
from runtime.store.kinds import JobKind
from runtime.store.listing import list_jobs
from runtime.store.roles import SchemaError, wait_for_app_role
from runtime.store.status import JobStatus

from .conftest import (
    REPO_ROOT,
    Connection,
    alembic,
    an_hour_ahead,
    as_owner,
    database_now,
    expire_lease,
    in_transaction,
    on,
)
from .test_api import Api, api_test

AGENT_ONLY = (JobKind.AGENT,)
CLAUDE_CODE_ONLY = (JobKind.CLAUDE_CODE,)


async def job_of(conn: AsyncConnection, kind: JobKind) -> Job:
    return await create_job(
        conn,
        spec={"prompt": "go"},
        token_budget=1000,
        deadline=await an_hour_ahead(conn),
        kind=kind,
    )


# The column


def test_a_job_stored_before_the_kind_existed_reads_as_agent(empty_database_url: str) -> None:
    alembic(empty_database_url, "upgrade", "0012")

    async def insert(conn: Connection) -> UUID:
        job_id: UUID = await conn.fetchval(
            "INSERT INTO jobs (spec, token_budget, deadline)"
            " VALUES ('{}', 1000, now() + interval '1 hour') RETURNING id"
        )
        return job_id

    job_id = on(empty_database_url, insert)
    alembic(empty_database_url, "upgrade", "head")

    async def read(conn: Connection) -> str:
        kind: str = await conn.fetchval("SELECT kind FROM jobs WHERE id = $1", job_id)
        return kind

    assert on(empty_database_url, read) == "agent"


def test_an_insert_that_names_no_kind_stores_agent(database_url: str) -> None:
    async def body(conn: Connection) -> str:
        kind: str = await conn.fetchval(
            "INSERT INTO jobs (spec, token_budget, deadline)"
            " VALUES ('{}', 1000, now() + interval '1 hour') RETURNING kind"
        )
        return kind

    assert on(database_url, body) == "agent"


@pytest.mark.parametrize("kind", ["robot", "Agent", ""])
def test_the_database_refuses_a_kind_it_does_not_know(database_url: str, kind: str) -> None:
    async def body(conn: Connection) -> None:
        await conn.execute(
            "INSERT INTO jobs (spec, token_budget, deadline, kind)"
            " VALUES ('{}', 1000, now() + interval '1 hour', $1)",
            kind,
        )

    with pytest.raises(asyncpg.CheckViolationError, match="jobs_kind_valid"):
        on(database_url, body)


def test_the_app_role_cannot_change_a_job_s_kind(database_url: str) -> None:
    async def body(conn: Connection) -> None:
        job_id = await conn.fetchval(
            "INSERT INTO jobs (spec, token_budget, deadline, kind)"
            " VALUES ('{}', 1000, now() + interval '1 hour', 'claude_code') RETURNING id"
        )
        await conn.execute("UPDATE jobs SET kind = 'agent' WHERE id = $1", job_id)

    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        on(database_url, body)


def test_the_downgrade_refuses_while_a_job_of_another_kind_exists(
    empty_database_url: str,
) -> None:
    alembic(empty_database_url, "upgrade", "head")

    async def insert(conn: Connection) -> UUID:
        job_id: UUID = await conn.fetchval(
            "INSERT INTO jobs (spec, token_budget, deadline, kind)"
            " VALUES ('{}', 1000, now() + interval '1 hour', 'claude_code') RETURNING id"
        )
        return job_id

    job_id = on(empty_database_url, insert)
    # The job is not dropped to fit the older schema, and the refusal says why.
    refused = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "0012"],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": empty_database_url},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert refused.returncode != 0
    assert "cannot downgrade below 0013: 1 jobs are of a kind other than agent" in refused.stderr
    assert on(empty_database_url, lambda c: c.fetchval("SELECT kind FROM jobs")) == "claude_code"

    async def remove(conn: Connection) -> None:
        await conn.execute("DELETE FROM jobs WHERE id = $1", job_id)

    on(empty_database_url, remove)
    alembic(empty_database_url, "downgrade", "0012")


def test_the_downgrade_sees_a_job_stored_while_it_waits(empty_database_url: str) -> None:
    """A job of another kind whose insert ends while the downgrade waits is still counted."""
    alembic(empty_database_url, "upgrade", "head")

    async def body() -> tuple[int, str]:
        writer = await asyncpg.connect(empty_database_url, timeout=5)
        watcher = await asyncpg.connect(empty_database_url, timeout=5)
        try:
            insert = writer.transaction()
            await insert.start()
            await writer.execute(
                "INSERT INTO jobs (spec, token_budget, deadline, kind)"
                " VALUES ('{}', 1000, now() + interval '1 hour', 'claude_code')"
            )
            downgrade = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "alembic",
                "downgrade",
                "0012",
                cwd=REPO_ROOT,
                env={**os.environ, "DATABASE_URL": empty_database_url},
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            # The downgrade waits on the open insert's lock, with or without
            # its own lock; only then does the insert end.
            for _ in range(600):
                waiting = await watcher.fetchval(
                    "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation"
                    " WHERE c.relname = 'jobs' AND NOT l.granted"
                    " AND l.database = (SELECT oid FROM pg_database"
                    " WHERE datname = current_database())"
                )
                if waiting:
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("the downgrade never waited on the open insert")
            await insert.commit()
            _, err = await asyncio.wait_for(downgrade.communicate(), timeout=60)
            assert downgrade.returncode is not None
            return downgrade.returncode, err.decode()
        finally:
            await writer.close()
            await watcher.close()

    code, err = asyncio.run(body())
    assert code != 0
    assert "cannot downgrade below 0013: 1 jobs are of a kind other than agent" in err
    assert on(empty_database_url, lambda c: c.fetchval("SELECT kind FROM jobs")) == "claude_code"


# The claim


def test_a_worker_leaves_a_job_of_a_kind_it_does_not_run_queued(database_url: str) -> None:
    """The older `claude_code` job is passed over; the `agent` job queued after it is claimed."""

    async def body(conn: AsyncConnection) -> tuple[Job, Job, Job | None, Job | None, Job | None]:
        other = await job_of(conn, JobKind.CLAUDE_CODE)
        mine = await job_of(conn, JobKind.AGENT)
        claimed = await claim_job(conn, worker_id="w1", kinds=AGENT_ONLY)
        again = await claim_job(conn, worker_id="w1", kinds=AGENT_ONLY)
        return other, mine, claimed, again, await get_job(conn, other.id)

    other, mine, claimed, again, left = in_transaction(database_url, body)
    assert claimed is not None
    assert (claimed.id, claimed.kind) == (mine.id, JobKind.AGENT)
    assert again is None
    assert left == other
    assert left.status is JobStatus.QUEUED


def test_the_claim_takes_the_kinds_it_is_given(database_url: str) -> None:
    async def body(conn: AsyncConnection) -> tuple[Job, Job | None]:
        await job_of(conn, JobKind.AGENT)
        other = await job_of(conn, JobKind.CLAUDE_CODE)
        return other, await claim_job(conn, worker_id="w1", kinds=CLAUDE_CODE_ONLY)

    other, claimed = in_transaction(database_url, body)
    assert claimed is not None
    assert (claimed.id, claimed.kind, claimed.status) == (
        other.id,
        JobKind.CLAUDE_CODE,
        JobStatus.RUNNING,
    )


async def _cancel_requested(conn: AsyncConnection, job: Job) -> None:
    """Running under a lease that is over, with a cancel requested while it was live."""
    claimed = await claim_job(conn, worker_id="w0", kinds=CLAUDE_CODE_ONLY)
    assert claimed is not None and claimed.id == job.id
    _, done = await cancel_job(conn, job.id)
    assert not done
    await expire_lease(conn, job.id)


async def _past_deadline(conn: AsyncConnection, job: Job) -> None:
    await conn.execute(
        text("UPDATE jobs SET deadline = :at WHERE id = :id"),
        {"at": await database_now(conn) - timedelta(seconds=1), "id": job.id},
    )


async def _at_the_takeover_limit(conn: AsyncConnection, job: Job) -> None:
    claimed = await claim_job(conn, worker_id="w0", kinds=CLAUDE_CODE_ONLY)
    assert claimed is not None and claimed.id == job.id
    await conn.execute(
        text("UPDATE jobs SET takeovers = :limit WHERE id = :id"),
        {"limit": TAKEOVER_LIMIT, "id": job.id},
    )
    await expire_lease(conn, job.id)


ENDINGS: dict[str, tuple[Callable[[AsyncConnection, Job], Awaitable[None]], JobStatus]] = {
    "cancel requested": (_cancel_requested, JobStatus.CANCELLED),
    "past its deadline": (_past_deadline, JobStatus.FAILED),
    "at the takeover limit": (_at_the_takeover_limit, JobStatus.FAILED),
}


@pytest.mark.parametrize("ending", ENDINGS)
def test_the_claim_does_not_end_a_job_of_a_kind_the_worker_does_not_run(
    database_url: str, ending: str
) -> None:
    """Each branch of the claim that ends a job leaves another kind's job to its own workers."""
    prepare, final = ENDINGS[ending]

    async def body(conn: AsyncConnection) -> tuple[Job | None, Job | None, Job | None, Job | None]:
        job = await job_of(conn, JobKind.CLAUDE_CODE)
        await prepare(conn, job)
        before = await get_job(conn, job.id)
        failed: list[Job] = []
        agent_claim = await claim_job(conn, worker_id="w1", kinds=AGENT_ONLY, failed=failed)
        assert failed == []
        after = await get_job(conn, job.id)
        # A worker that runs the kind ends it.
        await claim_job(conn, worker_id="w2", kinds=CLAUDE_CODE_ONLY, failed=failed)
        return agent_claim, before, after, await get_job(conn, job.id)

    agent_claim, before, after, ended = in_transaction(database_url, body)
    assert agent_claim is None
    assert after == before
    assert ended is not None
    assert ended.status is final


def test_the_deadline_check_fails_a_job_of_any_kind(database_url: str) -> None:
    """A job no worker runs does not stay queued past its deadline: the check ends it."""

    async def body(conn: AsyncConnection) -> tuple[list[UUID], Job | None]:
        job = await job_of(conn, JobKind.CLAUDE_CODE)
        await _past_deadline(conn, job)
        ended = await fail_overdue(conn)
        return [one.id for one in ended], await get_job(conn, job.id)

    ended, job = in_transaction(database_url, body)
    assert job is not None
    assert job.id in ended
    assert job.status is JobStatus.FAILED


# The list


def test_the_list_shows_each_job_s_kind(database_url: str) -> None:
    async def body(conn: AsyncConnection) -> list[tuple[UUID, JobKind]]:
        await job_of(conn, JobKind.AGENT)
        await job_of(conn, JobKind.CLAUDE_CODE)
        return [(job.id, job.kind) for job in await list_jobs(conn, limit=10)]

    found = in_transaction(database_url, body)
    assert [kind for _, kind in found] == [JobKind.CLAUDE_CODE, JobKind.AGENT]


# The API


def test_the_api_stores_and_returns_the_kind(database_url: str) -> None:
    async def body(api: Api) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], Job | None]:
        default = (await api.client.post("/jobs", json={"prompt": "go"})).json()
        response = await api.client.post("/jobs", json={"prompt": "go", "kind": "claude_code"})
        assert response.status_code == 201
        created = response.json()
        listed = (await api.client.get("/jobs")).json()
        async with api.engine.connect() as conn:
            stored = await get_job(conn, UUID(created["id"]))
        read = (await api.client.get(f"/jobs/{created['id']}")).json()
        assert read == created
        return default, created, listed, stored

    default, created, listed, stored = api_test(database_url, body)
    assert default["kind"] == "agent"
    assert created["kind"] == "claude_code"
    assert stored is not None
    assert stored.kind is JobKind.CLAUDE_CODE
    # The kind is a column, not part of the spec.
    assert stored.spec == created["spec"] == {"prompt": "go", "files": {}}
    assert [job["kind"] for job in listed["jobs"]] == ["claude_code", "agent"]


@pytest.mark.parametrize(
    ("submission", "named"),
    [
        ({"prompt": "go", "kind": "robot"}, "kind"),
        ({"prompt": "go", "kind": "claude_code", "system": "s"}, "system is refused for kind"),
        (
            {"prompt": "go", "kind": "claude_code", "needs_approval": ["run_shell"]},
            "needs_approval is refused for kind claude_code",
        ),
        (
            {
                "prompt": "go",
                "kind": "claude_code",
                "scope": [{"host": "example.com", "ports": [443]}],
            },
            "scope is refused for kind claude_code",
        ),
        (
            {"prompt": "go", "kind": "claude_code", "files": {".home": "x"}},
            "files may not hold .home or a path under it for kind claude_code",
        ),
        (
            {"prompt": "go", "kind": "claude_code", "files": {".runtime/prompt": "x"}},
            "files may not hold .runtime or a path under it for kind claude_code",
        ),
    ],
)
def test_the_api_refuses_a_kind_or_a_field_with_422_and_stores_nothing(
    database_url: str, submission: dict[str, Any], named: str
) -> None:
    async def body(api: Api) -> tuple[httpx2.Response, list[Any]]:
        response = await api.client.post("/jobs", json=submission)
        async with api.engine.connect() as conn:
            return response, await list_jobs(conn, limit=10)

    response, stored = api_test(database_url, body)
    assert response.status_code == 422
    assert named in str(response.json()["detail"])
    assert stored == []


def test_nothing_here_runs_a_claude_code_job(database_url: str) -> None:
    """A worker with its default kinds leaves a submitted `claude_code` job queued."""

    async def body(api: Api) -> tuple[Job | None, Job | None]:
        response = await api.client.post("/jobs", json={"prompt": "go", "kind": "claude_code"})
        job_id = UUID(response.json()["id"])
        async with api.engine.begin() as conn:
            claimed = await claim_job(conn, worker_id="w1")
        async with api.engine.connect() as conn:
            return claimed, await get_job(conn, job_id)

    claimed, job = api_test(database_url, body)
    assert claimed is None
    assert job is not None
    assert job.status is JobStatus.QUEUED


# The start check of a worker that runs the kind

# The check on a step's kind as migration 0013 left it: no container steps.
KINDS_AT_0013 = (
    "kind IN ('model_request', 'model_response', 'tool_intent', 'tool_result',"
    " 'error', 'approval_requested', 'approval_given', 'approval_denied', 'status_changed',"
    " 'notification_sent', 'summary')"
)


def container_start_check(database_url: str, *, container_steps: bool) -> bool:
    async def run() -> bool:
        engine = create_engine(database_url)
        try:
            # Bounded: a check that tries again instead of refusing fails the test.
            return await asyncio.wait_for(
                wait_for_app_role(
                    engine, asyncio.Event(), retry_seconds=0.1, container_steps=container_steps
                ),
                10,
            )
        finally:
            await engine.dispose()

    return asyncio.run(run())


def test_a_worker_that_runs_claude_code_does_not_start_below_0014(database_url: str) -> None:
    assert container_start_check(database_url, container_steps=True) is True

    async def swap(conn: Connection) -> None:
        # 0014's downgrade of the check, without dropping what later
        # migrations would add.
        async with conn.transaction():
            await conn.execute("ALTER TABLE steps DROP CONSTRAINT steps_kind_valid")
            await conn.execute(
                f"ALTER TABLE steps ADD CONSTRAINT steps_kind_valid CHECK ({KINDS_AT_0013})"
            )

    on(as_owner(database_url), swap)

    with pytest.raises(SchemaError) as refusal:
        container_start_check(database_url, container_steps=True)

    assert "WORKER_KINDS includes claude_code" in str(refusal.value)
    assert "0014" in str(refusal.value)
    # The same database serves a worker that runs only agent jobs.
    assert container_start_check(database_url, container_steps=False) is True
