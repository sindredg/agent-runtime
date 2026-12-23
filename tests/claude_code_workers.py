"""Workers of `claude_code` jobs of a test's own, and the helpers that run one job on them.

The limits test, kill runs, keyed check and delivery run share them.
They use the stack's worker service, claiming only that kind, with the real
image (`tests/integration/compose.claude-code-worker.yml`, and an overlay on
top for another provider). They have a database, a workspace volume and a
skills volume of their own. `make skills-load` fills the skills volume, from
the repository's `skills/` or a directory the test gives.

The pytest setting `pythonpath` puts `tests/` on the path, so all suites
import this module by one name.
"""

import asyncio
import json
import os
import subprocess
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx2
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

import claude_code_project as project
from integration.conftest import (
    DEFAULT_DATABASE_URL,
    REPO_ROOT,
    alembic,
    as_app,
    database_now,
    temporary_database,
)
from integration.test_sandbox import SOCKET
from integration.test_sandbox import docker_cli as fake_docker
from runtime.sandbox.docker import Docker
from runtime.sandbox.runner import JOB_LABEL, LABEL
from runtime.store.engine import sqlalchemy_url
from runtime.store.jobs import Job, cancel_job, create_job, get_job
from runtime.store.kinds import JobKind
from runtime.store.status import FINAL_STATUSES
from runtime.store.steps import Step, StepKind, read_steps
from time_limit import at_most, whole

COMPOSE_FILE = REPO_ROOT / "tests" / "integration" / "compose.claude-code-worker.yml"
PROJECT = project.PROJECT
SERVICE = "coding-worker"
FAKE_PROVIDER = "http://fake-provider:8000"
# The poller's interval, and how long it goes on past the event.
POLL = 0.2
POLL_PAST = 30.0

# The coding agent's image that the workers run: CLAUDE_CODE_TEST_IMAGE, which
# CI builds before the tests. On the fake only, the fixture builds a
# missing tag and removes only a tag it built.
IMAGE = os.environ.get("CLAUDE_CODE_TEST_IMAGE", "agent-runtime-claude-code:test")
# The download is about 185 MB.
BUILD_SECONDS = 900
SKILLS = REPO_ROOT / "skills"


NO_IMAGE = "Build the coding agent's image first: this run builds nothing."


def docker_cli(*args: str) -> str:
    if project.keyed():
        return project.local_docker(*args)
    return fake_docker(*args)


def image_present() -> bool:
    cli = project.LOCAL if project.keyed() else ["docker"]
    return (
        subprocess.run(  # noqa: S603 - inspect the configured test image
            [*cli, "image", "inspect", IMAGE],
            env=project.paths() if project.keyed() else None,
            capture_output=True,
            check=False,
            timeout=60,
        ).returncode
        == 0
    )


@pytest.fixture(scope="session")
def real_image() -> Iterator[str]:
    build = ["docker", "build", "--quiet", "--tag", IMAGE, str(REPO_ROOT / "images/claude-code")]
    # The docker CLI from PATH, as in the other tests; the tag from the environment.
    present = image_present()
    if not present and project.keyed():
        pytest.fail(NO_IMAGE)
    if not present:
        subprocess.run(build, capture_output=True, check=True, timeout=BUILD_SECONDS)  # noqa: S603
    try:
        yield IMAGE
    finally:
        if not present:
            docker_cli("image", "rm", "--force", IMAGE)


class ComposeFailed(Exception):
    """A failed Compose command. Include stderr on the fake only."""

    def __init__(self, command: str, code: int, stderr: str) -> None:
        super().__init__(f"docker compose {command} exited {code}:\n{stderr.strip()}")


@dataclass
class Workers:
    """The test's workers of `claude_code` jobs, and the database they claim from."""

    database_url: str
    # The environment of each compose command. It can hold a key: never shown.
    env: dict[str, str] = field(repr=False)
    fake_provider_url: str
    # The compose files, in order.
    files: Sequence[Path] = (COMPOSE_FILE,)
    # The provider URL every worker must have.
    provider_url: str = FAKE_PROVIDER
    # The skills volume the workers mount.
    skills_volume: str = ""

    def compose(self, *args: str, timeout: float = 300) -> str:
        """Compose output. Only the fake shows diagnostics from Compose."""
        named = [part for path in self.files for part in ("-f", str(path))]
        command = (
            [*project.LOCAL, "compose", "--env-file", "/dev/null"]
            if project.keyed()
            else ["docker", "compose"]
        )
        done = subprocess.run(  # noqa: S603 - fixed command, arguments from the tests
            [*command, "-p", PROJECT, *named, *args],
            cwd=REPO_ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=at_most(timeout),
        )
        if done.returncode != 0:
            reason = "diagnostics withheld" if project.keyed() else done.stderr
            raise ComposeFailed(" ".join(args), done.returncode, reason)
        return done.stdout

    def up(self, count: int = 1) -> None:
        self.compose("up", "--detach", "--wait", "--scale", f"{SERVICE}={count}")
        names = self.names()
        assert len(names) == len(set(names)) == count, f"expected {count} distinct test workers"
        for name in names:
            # Only this variable: on the Claude API the environment holds the key.
            url = docker_cli("exec", name, "printenv", "ANTHROPIC_BASE_URL").strip()
            if url != self.provider_url:
                raise AssertionError("test worker uses the wrong provider")

    def names(self, *, include_exited: bool = False) -> list[str]:
        flags = ["--all"] if include_exited else []
        return sorted(self.compose("ps", *flags, "--format", "{{.Names}}", SERVICE).split())

    def kill(self) -> None:
        """SIGKILL every worker and wait until none runs: `kill` returns before a container
        has exited, and an `up` that sees it running and then exited fails."""
        names = self.names()
        self.compose("kill", SERVICE)
        self.until_stopped(names)

    def kill_one(self, name: str) -> None:
        """SIGKILL one worker and wait until it no longer runs. The containers of its
        claims run on until a later claim removes them."""
        docker_cli("kill", name)
        self.until_stopped([name])

    def until_stopped(self, names: Sequence[str], seconds: float = 30) -> None:
        """Wait until none of the named containers runs."""
        deadline = time.monotonic() + seconds
        for name in names:
            while docker_cli("inspect", "--format", "{{.State.Running}}", name).strip() == "true":
                assert time.monotonic() < deadline, (
                    f"{name} still runs {seconds:.0f} s after its kill"
                )
                time.sleep(0.2)

    def pause(self, name: str) -> None:
        """Freeze every process of one worker, as a stall would. Its containers run on."""
        docker_cli("pause", name)

    def unpause(self, name: str) -> None:
        docker_cli("unpause", name)

    def until_healthy(self, name: str, seconds: float = 60) -> None:
        """Wait until the worker's health check passes again. Probes fail while it is
        paused, and `up --wait` refuses an unhealthy container until the next probe."""
        deadline = time.monotonic() + seconds
        while True:
            health = docker_cli("inspect", "--format", "{{.State.Health.Status}}", name).strip()
            if health == "healthy":
                return
            assert time.monotonic() < deadline, f"{name} is {health} {seconds:.0f} s on"
            time.sleep(1)

    def holding(self, lease_owner: str) -> str:
        """The name of the worker whose id is `lease_owner`: `<hostname>-<pid>`, and a
        container's hostname is the start of its id."""
        hostname = lease_owner.rsplit("-", 1)[0]
        for name in self.names():
            if self.hostname(name) == hostname:
                return name
        raise AssertionError(f"no running worker has the id {lease_owner}")

    def hostname(self, name: str) -> str:
        return docker_cli("inspect", "--format", "{{.Config.Hostname}}", name).strip()

    def addresses(self, name: str) -> set[str]:
        """The worker's address on each of its networks: a peer sees one of them."""
        listed = docker_cli(
            "inspect",
            "--format",
            "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
            name,
        )
        return set(listed.split())

    def log(self) -> list[dict[str, Any]]:
        """Every JSON line the workers logged, in the order of each worker, with its container."""
        lines = []
        # Also a worker that exited: its log holds its part of the job.
        listed = self.names(include_exited=True)
        assert listed, "no test worker listed for logs"
        for name in listed:
            # The worker logs to stderr.
            cli = project.LOCAL if project.keyed() else ["docker"]
            logged = subprocess.run(  # noqa: S603 - fixed command, a name from compose
                [*cli, "logs", name],
                env=project.paths() if project.keyed() else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=True,
                timeout=at_most(60),
            ).stdout
            for line in logged.splitlines():
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    lines.append({**entry, "logged_by": name})
        return lines

    def load_skills(self, source: Path) -> None:
        """Fill the skills volume from `source`, replacing what it held."""
        load_skills(self.skills_volume, source)

    def requests(self) -> list[dict[str, Any]]:
        """The fake provider's request log. Only on the fake."""
        limit, url = at_most(30), f"{self.fake_provider_url}/_fake/requests"
        log: list[dict[str, Any]] = whole(limit, httpx2.get, url, timeout=limit).json()
        return log


def load_skills(volume: str, source: Path) -> None:
    """`make skills-load` into `volume` from `source`."""
    subprocess.run(  # noqa: S603 - fixed command, arguments from the tests
        [  # noqa: S607
            "make",
            "--no-print-directory",
            "skills-load",
            f"SKILLS_VOLUME={volume}",
            f"SKILLS_DIR={source}",
        ],
        cwd=REPO_ROOT,
        env={**project.paths(), "DOCKER_HOST": project.HOST} if project.keyed() else None,
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )


@contextmanager
def started(
    stack_database_url: str,
    fake_provider_url: str,
    image: str,
    *,
    files: Sequence[Path] = (COMPOSE_FILE,),
    provider_url: str = FAKE_PROVIDER,
    skills: Path = SKILLS,
) -> Iterator[Workers]:
    """One worker on a new database and volumes, checked against `provider_url`, its
    skills volume filled from `skills`. Taken down, with the database and the volumes,
    on exit."""
    if project.keyed():
        project.check_settings()
        if stack_database_url != DEFAULT_DATABASE_URL:
            raise ValueError("The Claude API check needs the default local database settings.")
        base = {
            **project.paths(),
            "DOCKER_GID": project.group(),
            "CLAUDE_API_KEY": os.environ.get("CLAUDE_API_KEY", ""),
        }
    else:
        base = dict(os.environ)
        if "DOCKER_GID" not in base:
            base["DOCKER_GID"] = project.group()
    volume = f"test-workspaces-{uuid.uuid4().hex}"
    skills_volume = f"test-skills-{uuid.uuid4().hex}"
    with temporary_database(stack_database_url) as owner_url:
        alembic(owner_url, "upgrade", "head", env=project.paths() if project.keyed() else None)
        env = {
            **base,
            "CLAUDE_CODE_WORKER_DATABASE": owner_url.rsplit("/", 1)[1],
            "CLAUDE_CODE_WORKER_VOLUME": volume,
            "CLAUDE_CODE_SKILLS_VOLUME": skills_volume,
            "CLAUDE_CODE_TEST_IMAGE": image,
        }
        found = Workers(
            as_app(owner_url), env, fake_provider_url, files, provider_url, skills_volume
        )
        # Empty: Docker fills it from the worker image's directory, with its owner.
        try:
            for name in (volume, skills_volume):
                docker_cli("volume", "create", "--label", project.OWNER, name)
            # Filled before the worker starts.
            found.load_skills(skills)
            found.up()
            yield found
        finally:
            try:
                found.compose("down", "--timeout", "90")
            finally:
                project.cleanup(docker_cli)


# One job


@dataclass
class Watch:
    """What the poller saw of one job's containers, by the database clock."""

    # It stops at this monotonic time if the containers are not gone by then.
    until: float
    # The first list that showed both the container and its guard.
    both_at: datetime | None = None
    seen: set[str] = field(default_factory=set)
    # The first list with none, after both were seen.
    gone_at: datetime | None = None


async def watch(docker: Docker, engine: AsyncEngine, job_id: UUID, seen: Watch) -> Watch:
    """List the job's containers every POLL s until none is listed after both were seen,
    or until `seen.until`."""
    prefix = f"agent-runtime-claude-code-{job_id}-"
    async with engine.connect() as conn:
        while True:
            listed = await docker.containers({LABEL: "1", JOB_LABEL: str(job_id)})
            # Read after the list: the containers were gone by this time.
            now = await database_now(conn)
            await conn.rollback()
            names = {name.lstrip("/") for each in listed for name in each.get("Names", [])}
            seen.seen |= names
            ours = {name for name in names if name.startswith(prefix)}
            guards = {name for name in ours if name.endswith("-guard")}
            if seen.both_at is None and guards and ours - guards:
                seen.both_at = now
            if not names and seen.both_at is not None:
                seen.gone_at = now
                return seen
            if time.monotonic() >= seen.until:
                return seen
            await asyncio.sleep(POLL)


@dataclass
class Run:
    job: Job
    steps: list[Step]
    # The fake's log of the job's sessions.
    requests: list[dict[str, Any]]

    def of(self, kind: StepKind) -> list[Step]:
        return [step for step in self.steps if step.kind is kind]

    @property
    def answered(self) -> list[dict[str, Any]]:
        """The fake's answers to the job's calls."""
        return [entry for entry in self.requests if entry.get("status") == 200]


@asynccontextmanager
async def connected(workers: Workers) -> AsyncIterator[tuple[AsyncEngine, Docker]]:
    engine = create_async_engine(sqlalchemy_url(workers.database_url), pool_size=3)
    docker = Docker(project.SOCKET if project.keyed() else SOCKET)
    try:
        yield engine, docker
    finally:
        await docker.aclose()
        await engine.dispose()


def on_workers[T](workers: Workers, body: Callable[[AsyncEngine, Docker], Awaitable[T]]) -> T:
    async def go() -> T:
        async with connected(workers) as (engine, docker):
            return await body(engine, docker)

    return asyncio.run(go())


async def submit(
    engine: AsyncEngine,
    prompt: str,
    model: str,
    budget: int,
    deadline_in: float,
    **more: Any,
) -> Job:
    """A `claude_code` job of `prompt` on `model`, with `more` in its spec."""
    async with engine.begin() as conn:
        now = await database_now(conn)
        return await create_job(
            conn,
            spec={"prompt": prompt, "model": model, **more},
            token_budget=budget,
            deadline=now + timedelta(seconds=deadline_in),
            kind=JobKind.CLAUDE_CODE,
        )


async def read(engine: AsyncEngine, job_id: UUID) -> tuple[Job, list[Step]]:
    async with engine.connect() as conn:
        job = await get_job(conn, job_id)
        assert job is not None
        return job, await read_steps(conn, job_id)


async def until_steps(
    engine: AsyncEngine, job_id: UUID, check: Callable[[list[Step]], bool], seconds: float
) -> list[Step]:
    deadline = time.monotonic() + seconds
    while True:
        _, steps = await read(engine, job_id)
        if check(steps):
            return steps
        assert time.monotonic() < deadline, f"no such steps within {seconds:g} s"
        await asyncio.sleep(0.5)


async def until_final(engine: AsyncEngine, job_id: UUID, seconds: float) -> Job:
    deadline = time.monotonic() + seconds
    while True:
        job, _ = await read(engine, job_id)
        if job.status in FINAL_STATUSES:
            return job
        assert time.monotonic() < deadline, f"job still {job.status} after {seconds:g} s"
        await asyncio.sleep(0.5)


async def finish(workers: Workers, engine: AsyncEngine, job_id: UUID) -> Run:
    """Read back the job, its steps and the fake's log of its sessions."""
    job, steps = await read(engine, job_id)
    sessions = {s.payload["session_id"] for s in steps if s.kind is StepKind.CONTAINER_STARTED}
    log = [entry for entry in workers.requests() if entry.get("session_id") in sessions]
    return Run(job, steps, log)


async def cancel_and_clear(engine: AsyncEngine, job_id: UUID) -> None:
    """End a job a failed run left, so that the worker takes the next one."""
    job, _ = await read(engine, job_id)
    if job.status not in FINAL_STATUSES:
        async with engine.begin() as conn:
            await cancel_job(conn, job_id)
        await until_final(engine, job_id, 120)
    project.remove_job(docker_cli, job_id)


def tokens(entry: dict[str, Any]) -> int:
    """A call's tokens by the fake's count: input, both cache counts and output."""
    usage = entry["usage"]
    return sum(
        usage[name]
        for name in (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
            "output_tokens",
        )
    )
