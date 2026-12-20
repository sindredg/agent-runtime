"""Back up a database of the stack's Postgres with `scripts/backup.py`, and restore it.

The source is a migrated database of the test, filled by the worker code and
quiet before the backup. Each copy is checked as the services use it: the
chain verified as the app role, the role's limits and the refusal triggers in
place, a new step chained, every table equal to the source's row by row, and
the same schema. A restore onto a server that never had the app role runs on
the stack's postgres service in a throwaway project (compose.restore.yml).

Each refused restore leaves its target as it was.
"""

import asyncio
import base64
import io
import os
import socket
import subprocess
import sys
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import asyncpg
import pytest
from sqlalchemy import make_url
from sqlalchemy.ext.asyncio import AsyncConnection

from runtime.cli import main as cli
from runtime.store.jobs import create_job
from runtime.store.roles import check_app_role
from runtime.store.status import JobStatus
from runtime.store.steps import StepKind, append_step

from .conftest import (
    HELLO,
    REPO_ROOT,
    Connection,
    Stack,
    an_hour_ahead,
    as_app,
    as_owner,
    in_transaction,
    on,
    temporary_database,
)
from .test_step_log_chain import make_job

SCRIPT = REPO_ROOT / "scripts" / "backup.py"
THROWAWAY = Path(__file__).with_name("compose.restore.yml")
# pg_dump's `\restrict` key, fixed so that two schema dumps compare as text.
# Letters and digits only.
KEY = "backuptest"
# Text a step's hash covers that JSON writers and Postgres can print apart.
ODD = {
    "text": "Blåbær, 日本語, \U0001f642, e\u0301",
    "escapes": 'tab\t line\n quote" backslash\\ slash/ bell\u0007 \u2028',
    "large": 123456789012345678901234567890,
    "small": -1.5e-300,
}
# Random text that compresses little: a dump far larger than a pipe's buffer.
LARGE = base64.b64encode(os.urandom(1_536_000)).decode()
PRIMARY_KEY = """
SELECT a.attname
  FROM pg_index i
  JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
 WHERE i.indrelid = format('public.%I', $1::text)::regclass AND i.indisprimary
 ORDER BY array_position(i.indkey::int2[], a.attnum)
"""


def environment(**extra: str) -> dict[str, str]:
    env = dict(os.environ)
    # Compose reads the whole stack file, and the worker service needs this.
    env.setdefault("DOCKER_GID", str(Path("/var/run/docker.sock").stat().st_gid))
    env.update(extra)
    return env


def script(
    command: str, database: str, folder: Path, compose: dict[str, str] | None = None, **extra: str
) -> subprocess.CompletedProcess[str]:
    env = environment(DATABASE=database, BACKUP_DIR=str(folder), **(compose or {}), **extra)
    return subprocess.run(  # noqa: S603 - fixed program and script
        [sys.executable, str(SCRIPT), command],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )


def name_of(url: str) -> str:
    name = make_url(url).database
    assert name is not None
    return name


def quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


async def _rows(conn: Connection) -> dict[str, list[str]]:
    """Every table of `public`, each row as text, in primary-key order."""
    await conn.execute("SET TIME ZONE 'UTC'")
    tables = await conn.fetch(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
    )
    found: dict[str, list[str]] = {}
    for table in (row["tablename"] for row in tables):
        key = [row["attname"] for row in await conn.fetch(PRIMARY_KEY, table)]
        assert key, f"{table} has no primary key"
        rows = await conn.fetch(
            f"SELECT t::text FROM public.{quoted(table)} t"  # noqa: S608 - names from the catalog
            f" ORDER BY {', '.join(map(quoted, key))}"
        )
        found[table] = [row[0] for row in rows]
    return found


def schema(database: str, compose: dict[str, str] | None = None) -> str:
    done = subprocess.run(  # noqa: S603 - fixed program
        [
            *("docker", "compose", "exec", "-T", "postgres", "pg_dump", "--schema-only"),
            f"--restrict-key={KEY}",
            "--username=runtime",
            f"--dbname={database}",
        ],
        cwd=REPO_ROOT,
        env=environment(**(compose or {})),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


@dataclass(frozen=True)
class State:
    rows: dict[str, list[str]]
    schema: str


def state(owner_url: str, compose: dict[str, str] | None = None) -> State:
    return State(on(owner_url, _rows), schema(name_of(owner_url), compose))


def verify(app_url: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    status = cli(["verify", "--all", "--database-url", app_url], out=out, err=err)
    return status, out.getvalue(), err.getvalue()


def mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


# The source


async def every_kind(conn: AsyncConnection) -> UUID:
    """A job with a step of every kind, and one with ODD text and a LARGE step."""
    deadline = await an_hour_ahead(conn)
    odd = await create_job(
        conn, spec={"prompt": ODD["text"], "odd": ODD}, token_budget=1000, deadline=deadline
    )
    await append_step(
        conn, job_id=odd.id, seq=1, kind=StepKind.TOOL_RESULT, payload=ODD, lease_epoch=1
    )
    await append_step(
        conn,
        job_id=odd.id,
        seq=2,
        kind=StepKind.TOOL_RESULT,
        payload={"large": LARGE},
        lease_epoch=1,
    )
    job = await create_job(
        conn, spec={"prompt": "every kind"}, token_budget=1000, deadline=deadline
    )
    for seq, kind in enumerate(StepKind, start=1):
        payload = {"kind": str(kind), "seq": seq}
        await append_step(conn, job_id=job.id, seq=seq, kind=kind, payload=payload, lease_epoch=1)
    return job.id


@dataclass(frozen=True)
class Source:
    owner_url: str
    open_job: UUID
    steps: int


def fill(stack: Stack) -> Source:
    """Three jobs run by the worker code, one with a step of every kind, and one of ODD text."""
    ran = [
        stack.run_one(HELLO),
        stack.run_one({"prompt": "go", "model": "no-such-scenario"}),
        stack.run_one({**HELLO, "needs_approval": ["read_file"]}),
    ]
    assert [r.job.status for r in ran] == [
        JobStatus.SUCCEEDED,
        JobStatus.FAILED,
        JobStatus.NEEDS_APPROVAL,
    ]
    open_job = in_transaction(stack.database_url, every_kind)
    return Source(as_owner(stack.database_url), open_job, len(StepKind))


def backed_up(owner_url: str, folder: Path) -> Path:
    done = script("backup", name_of(owner_url), folder)
    assert done.returncode == 0, done.stderr
    return Path(done.stdout.strip())


# What a copy must be


def assert_copy(
    source: Source,
    before: State,
    copy_owner_url: str,
    copy_app_url: str,
    compose: dict[str, str] | None = None,
) -> None:
    assert name_of(copy_owner_url) != name_of(source.owner_url)
    after = state(copy_owner_url, compose)
    assert {"alembic_version", "jobs", "notifications", "steps"} <= set(before.rows)
    assert before.rows["notifications"] != []
    for table, rows in before.rows.items():
        assert after.rows.get(table) == rows, table
    assert set(after.rows) == set(before.rows)
    assert after.schema == before.schema

    jobs = len(before.rows["jobs"])
    assert jobs >= 5
    assert verify(copy_app_url) == (0, f"{jobs} jobs checked, 0 with a mismatch\n", "")
    in_transaction(copy_app_url, check_app_role)

    async def change(conn: Connection) -> None:
        for statement in (
            "UPDATE steps SET payload = payload WHERE job_id = $1 AND seq = 1",
            "DELETE FROM steps WHERE job_id = $1 AND seq = 1",
        ):
            with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="append-only"):
                await conn.execute(statement, source.open_job)

    on(copy_owner_url, change)

    async def append(conn: AsyncConnection) -> None:
        await append_step(
            conn,
            job_id=source.open_job,
            seq=source.steps + 1,
            kind=StepKind.MODEL_REQUEST,
            payload={"after": "the restore"},
            lease_epoch=2,
        )

    in_transaction(copy_app_url, append)

    async def head(conn: Connection) -> Any:
        return await conn.fetchval("SELECT head_seq FROM jobs WHERE id = $1", source.open_job)

    assert on(copy_owner_url, head) == source.steps + 1
    assert verify(copy_app_url) == (0, f"{jobs} jobs checked, 0 with a mismatch\n", "")


# Backup and restore on the stack's server


def test_a_backup_restored_into_an_empty_database_is_the_source(
    stack: Stack, stack_database_url: str, tmp_path: Path
) -> None:
    source = fill(stack)
    before = state(source.owner_url)

    dump = backed_up(source.owner_url, tmp_path / "backups")

    assert (mode(dump), mode(dump.parent)) == (0o600, 0o700)
    assert dump.stat().st_size > 1_000_000
    assert dump.name.startswith(f"runtime-{name_of(source.owner_url)}-")
    assert sorted(p.name for p in dump.parent.iterdir()) == [dump.name]
    assert state(source.owner_url) == before
    with temporary_database(stack_database_url) as target:
        done = script("restore", name_of(target), tmp_path, BACKUP=str(dump))
        assert done.returncode == 0, done.stderr
        assert_copy(source, before, target, as_app(target))


@pytest.fixture
def dump(database_url: str, tmp_path: Path) -> Path:
    """A backup of a database with one job of three steps."""
    make_job(database_url)
    return backed_up(as_owner(database_url), tmp_path / "backups")


# What a restore into a database with a relation in `public` says.
# The refusal names every kind of object the target holds; this one first.
NOT_EMPTY = "relations in the schema public"


def refused(target: str, dump: Path, said: str = NOT_EMPTY) -> None:
    """The restore into `target` is refused with `said`, and the target is as it was."""
    before = state(target)
    done = script("restore", name_of(target), dump.parent, BACKUP=str(dump))
    assert (done.returncode, said in done.stderr) == (1, True), done.stderr
    assert state(target) == before


def test_a_database_with_jobs_is_refused(database_url: str, dump: Path) -> None:
    refused(as_owner(database_url), dump)


def test_a_migrated_database_without_jobs_is_refused(
    stack_database_url: str, _migrated_template: str, dump: Path
) -> None:
    with temporary_database(stack_database_url, template=_migrated_template) as target:
        refused(target, dump)


def test_a_second_restore_into_the_same_database_is_refused(
    stack_database_url: str, dump: Path
) -> None:
    with temporary_database(stack_database_url) as target:
        first = script("restore", name_of(target), dump.parent, BACKUP=str(dump))
        assert first.returncode == 0, first.stderr
        refused(target, dump)


def test_a_database_with_another_session_is_refused(stack_database_url: str, dump: Path) -> None:
    with temporary_database(stack_database_url) as target:

        async def hold() -> None:
            other = await asyncpg.connect(target, timeout=5)
            try:
                await asyncio.to_thread(refused, target, dump, "1 other sessions are connected to")
            finally:
                await other.close()

        asyncio.run(hold())


def test_a_database_with_another_schema_is_refused(stack_database_url: str, dump: Path) -> None:
    """A schema named after the app role would come first in the role's search path."""
    with temporary_database(stack_database_url) as target:
        on(target, lambda conn: conn.execute("CREATE SCHEMA runtime_app"))
        refused(target, dump, "holds 1 schemas besides public")


def test_a_database_with_default_privileges_is_refused(stack_database_url: str, dump: Path) -> None:
    """They would add grants to each table the restore makes."""
    with temporary_database(stack_database_url) as target:
        on(
            target,
            lambda conn: conn.execute("ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO PUBLIC"),
        )
        refused(target, dump, "holds 1 default privileges")


def test_a_database_with_a_function_in_public_is_refused(
    stack_database_url: str, dump: Path
) -> None:
    """A function of the dump's name would make its CREATE fail, or be called in its place."""
    with temporary_database(stack_database_url) as target:
        on(
            target,
            lambda conn: conn.execute(
                "CREATE FUNCTION public.answer() RETURNS integer LANGUAGE sql RETURN 42"
            ),
        )
        refused(target, dump, "holds 1 functions in the schema public:")


def test_a_database_with_a_type_in_public_is_refused(stack_database_url: str, dump: Path) -> None:
    """An enum, and the array type Postgres makes with it."""
    with temporary_database(stack_database_url) as target:
        on(target, lambda conn: conn.execute("CREATE TYPE public.mood AS ENUM ('calm')"))
        refused(target, dump, "holds 2 types in the schema public:")


def test_a_database_with_an_event_trigger_is_refused(stack_database_url: str, dump: Path) -> None:
    """It would run on each statement of the restore, as the owner."""
    with temporary_database(stack_database_url) as target:
        on(
            target,
            lambda conn: conn.execute(
                "CREATE FUNCTION public.noted() RETURNS event_trigger LANGUAGE plpgsql"
                " AS $$ BEGIN END $$;"
                " CREATE EVENT TRIGGER noted ON ddl_command_start EXECUTE FUNCTION public.noted()"
            ),
        )
        refused(target, dump, "holds 1 functions in the schema public, 1 event triggers:")


def test_a_database_with_settings_of_its_own_is_refused(
    stack_database_url: str, dump: Path
) -> None:
    """One such as session_replication_role would switch the chain's trigger off."""
    with temporary_database(stack_database_url) as target:
        on(
            target,
            lambda conn: conn.execute(
                f"ALTER DATABASE {quoted(name_of(target))} SET session_replication_role = replica"
            ),
        )
        refused(target, dump, "holds 1 settings for the database")


def test_a_restore_that_fails_partway_leaves_the_database_empty(
    stack_database_url: str, dump: Path
) -> None:
    """The archive cut in its last data block: the tables are made, then the read fails."""
    cut = dump.with_name("cut.dump")
    cut.write_bytes(dump.read_bytes()[:-8])
    cut.chmod(0o600)
    with temporary_database(stack_database_url) as target:
        done = script("restore", name_of(target), dump.parent, BACKUP=str(cut))

        assert done.returncode == 1
        # Read again after the failure, the target is as empty as before.
        said = f"pg_restore exited 1: rolled back, {name_of(target)} is as it was"
        assert said in done.stderr, done.stderr
        assert state(target).rows == {}


# A server that never had the app role


@dataclass(frozen=True)
class Server:
    compose: dict[str, str]
    owner_url: str


def compose(env: dict[str, str], *args: str, check: bool = True) -> str:
    done = subprocess.run(  # noqa: S603 - fixed program, arguments come from the test
        ["docker", "compose", *args],  # noqa: S607 - docker from PATH
        cwd=REPO_ROOT,
        env=environment(**env),
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    if check and done.returncode != 0:
        raise RuntimeError(f"docker compose {' '.join(args)} failed:\n{done.stderr}")
    return done.stdout


async def _answers(url: str) -> None:
    """Wait until the server answers over TCP: the image's set-up server has no TCP port."""
    end = asyncio.get_running_loop().time() + 90
    while True:
        try:
            conn = await asyncpg.connect(url, timeout=5)
        except OSError, asyncpg.PostgresError:
            if asyncio.get_running_loop().time() > end:
                raise
            await asyncio.sleep(0.25)
            continue
        await conn.close()
        return


@pytest.fixture
def new_server() -> Iterator[Server]:
    env = {
        "COMPOSE_FILE": str(THROWAWAY),
        "COMPOSE_PROJECT_NAME": f"agent-runtime-restore-{uuid.uuid4().hex[:8]}",
        "POSTGRES_PASSWORD": uuid.uuid4().hex,
    }
    # Docker can publish a different random port on restart. Pin a free
    # localhost port so a client keeps the same database URL across it.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        env["RESTORE_HOST_PORT"] = str(listener.getsockname()[1])
    try:
        compose(env, "up", "--detach", "--wait", "postgres")
        port = compose(env, "port", "postgres", "5432").strip().rsplit(":", 1)[1]
        url = f"postgresql://runtime:{env['POSTGRES_PASSWORD']}@127.0.0.1:{port}/runtime"
        asyncio.run(_answers(url))
        yield Server(env, url)
    finally:
        # Not checked: a failed cleanup must not hide the test's own result.
        compose(env, "down", "--volumes", "--timeout", "10", check=False)


def test_a_restore_onto_a_server_that_never_had_the_app_role_is_the_source(
    stack: Stack, new_server: Server, tmp_path: Path
) -> None:
    async def roles(conn: Connection) -> Any:
        return await conn.fetchval("SELECT count(*) FROM pg_roles WHERE rolname = 'runtime_app'")

    assert on(new_server.owner_url, roles) == 0
    source = fill(stack)
    before = state(source.owner_url)
    dump = backed_up(source.owner_url, tmp_path / "backups")

    done = script("restore", "runtime", tmp_path, new_server.compose, BACKUP=str(dump))
    assert done.returncode == 0, done.stderr
    # What the next `make up` does: migrate finds the schema at head and sets the login.
    password = uuid.uuid4().hex
    subprocess.run(
        [sys.executable, "-m", "runtime.store.migrate"],
        cwd=REPO_ROOT,
        env=environment(DATABASE_URL=new_server.owner_url, APP_DATABASE_PASSWORD=password),
        capture_output=True,
        check=True,
        timeout=120,
    )

    app = make_url(new_server.owner_url).set(username="runtime_app", password=password)
    assert_copy(
        source,
        before,
        new_server.owner_url,
        app.render_as_string(hide_password=False),
        new_server.compose,
    )
