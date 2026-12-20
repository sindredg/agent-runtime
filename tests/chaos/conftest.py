"""The chaos tests' view of the stack: workers to kill, and three records to read.

The stack is the compose stack with compose/docker-compose.chaos.yml on top: three
workers, a short lease, failpoints and the crash tool. `make chaos` starts it
and runs these tests.

A test never trusts the step log alone. What happened is read from the fake
provider's request log, the fake tracker's list of issues, and the crash
tool's own log file.

Every kill, pause and stop goes through `Chaos`, which records it
(`chaos_record`). After each test the workers' `lease renewal failed` lines
are counted by cause and printed with the test's result.
"""

import json
import os
import platform
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest

import chaos_record
import database_cut
import stack_helpers
from chaos_record import Act, Failure
from runtime.logs import json_safe, text_safe
from stack_helpers import FINAL, REPO_ROOT, commit, docker

COMPOSE = [
    "docker",
    "compose",
    "-f",
    "docker-compose.yml",
    "-f",
    "compose/docker-compose.chaos.yml",
]
CHAOS_DIR = REPO_ROOT / ".chaos"
WORKERS = 3
# The lease of the chaos stack and of the default stack, in seconds.
SHORT_LEASE, DEFAULT_LEASE = 2.0, 30.0
# The lease of the tests that stop a worker at a failpoint, renewed every 2 s.
# The first worker has to reach the failpoint, and a 2 s lease can run out on a
# loaded machine before it does. These tests do not need a takeover within
# seconds of a kill; the random kills do, and keep the short lease.
FAILPOINT_LEASE = 6.0
# The heartbeat of the short lease.
SHORT_HEARTBEAT = 0.5
# Seconds a stop grace period needs beyond the sandbox timeout: a call's
# start and removal bounds (`call_within`, 40 s) and the 5 s of steps around it.
STOP_GRACE_MARGIN = 50
# What `commit()` adds to a changed checkout, as a switched-off run's is.
EDITED_MARK = " (uncommitted changes)"
# What a worker logs when it loses a lease.
LEASE_TROUBLE = ("lease renewal failed", "lease lost", "job dropped: the lease is gone")
# The job the kill tests run: the CI triage workload with every answer half a
# second late, so that there is a middle to be stopped in.
WORKLOAD = "ci-triage-slow"
EXAMPLE = json.loads((REPO_ROOT / "examples" / "ci-triage.json").read_text())


def heartbeat_of(lease: float) -> float:
    """The heartbeat `workers_up` gives a lease: a third of it, 0.5 s for the short one."""
    return lease / 3 if lease > SHORT_LEASE else SHORT_HEARTBEAT


def normalized(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A conversation with the issue number taken out.

    Every job gets its own issue, so the number in the tool result differs
    from run to run. Nothing else in the conversation may.
    """
    text = re.sub(r"created issue \d+:", "created issue N:", json.dumps(messages))
    found: list[dict[str, Any]] = json.loads(text)
    return found


@dataclass
class Run:
    """One job and everything the three records say about it."""

    job: dict[str, Any]
    steps: list[dict[str, Any]]
    # The fake provider's log of the requests that carried this job's id.
    requests: list[dict[str, Any]]
    # The fake tracker's issues, by operation id.
    issues: dict[str, list[int]]
    # Approvals this runner gave, by operation id.
    approvals: dict[str, int] = field(default_factory=dict)
    note: str = ""

    @property
    def last_conversation(self) -> list[dict[str, Any]]:
        answered = [r for r in self.requests if r.get("status") == 200]
        return normalized(answered[-1]["body"]["messages"]) if answered else []

    @property
    def turns(self) -> list[int]:
        """The turn each answered request asked for, in the order the provider got them."""
        return [r["turn"] for r in self.requests if r.get("status") == 200]

    def duplicates(self) -> dict[str, list[int]]:
        """Operation ids with more issues than one plus the approved reruns."""
        return {
            operation: ids
            for operation, ids in self.issues.items()
            if len(ids) > 1 + self.approvals.get(operation, 0)
        }

    def summary(self) -> str:
        job = self.job
        issues = ", ".join(f"{op.split(':')[1]}={ids}" for op, ids in self.issues.items()) or "-"
        return (
            f"{job['id']} {job['status']:<10} takeovers={job['takeovers']}"
            f" epoch={job['lease_epoch']}"
            f" steps={len(self.steps)} approvals={sum(self.approvals.values())}"
            f" issues: {issues} {self.note}"
        )


class Chaos:
    def __init__(self) -> None:
        self.api = httpx2.Client(
            base_url=os.environ.get("RUNTIME_API_URL", "http://127.0.0.1:8000"), timeout=10
        )
        self.provider = httpx2.Client(
            base_url=os.environ.get("FAKE_PROVIDER_URL", "http://127.0.0.1:8001"), timeout=10
        )
        self.tracker = httpx2.Client(
            base_url=os.environ.get("FAKE_TRACKER_URL", "http://127.0.0.1:8002"), timeout=10
        )
        # Where the workers post a parked job's question (ADR 0029).
        self.receiver = httpx2.Client(
            base_url=os.environ.get("FAKE_RECEIVER_URL", "http://127.0.0.1:8003"), timeout=10
        )
        self.lease = SHORT_LEASE
        self.failpoint = ""
        # Runs a docker command. A unit test puts a stand-in here.
        self.run: Callable[..., str] = docker
        # Everything this session did to a container, in order.
        self.acts: list[Act] = []
        # The last log saved of each worker, by container: a recreated one's
        # log is gone from Docker.
        self.saved_logs: dict[str, str] = {}

    # What is done to containers, each act recorded

    def act(self, action: str, container: str, *command: str, check: bool = True) -> str:
        """Record the act, then run its docker command."""
        self.acts.append(Act(action, container, datetime.now(UTC), heartbeat_of(self.lease)))
        return self.run(*command, check=check)

    def kill(self, container: str, *, check: bool = True) -> None:
        self.act(chaos_record.KILL, container, "docker", "kill", container, check=check)

    def start(self, container: str, *, check: bool = True) -> None:
        self.act(chaos_record.START, container, "docker", "start", container, check=check)

    def stop(self, container: str, *, grace: int) -> None:
        """`docker stop`: SIGTERM, and SIGKILL after `grace` seconds."""
        self.act(chaos_record.STOP, container, "docker", "stop", "--time", str(grace), container)

    def pause(self, container: str) -> None:
        self.act(chaos_record.PAUSE, container, "docker", "pause", container)

    def unpause(self, container: str, *, check: bool = True) -> None:
        self.act(chaos_record.UNPAUSE, container, "docker", "unpause", container, check=check)

    def database(self) -> str:
        """The Postgres container's id."""
        return database_cut.postgres(self.run)

    @contextmanager
    def cut_database(self, form: str) -> Iterator[database_cut.Cut]:
        """Cut the database for the body (`database_cut.cut`), the cut and the restore recorded."""
        container = self.database()

        def acted(action: str, at: datetime) -> None:
            self.acts.append(Act(action, container, at, heartbeat_of(self.lease)))

        with database_cut.cut(container, form, self.run, acted) as done:
            yield done

    # Workers

    def save_logs(self) -> None:
        """Append every worker's log to a file under .chaos/logs, named by container.

        Changing the workers' settings recreates the containers, and their
        logs go with them. A failure has to keep its logs.
        """
        directory = CHAOS_DIR / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        for container in self.workers():
            text = self.run("docker", "logs", "--timestamps", container, check=False, both=True)
            (directory / f"worker-{container[:12]}.log").write_text(text, encoding="utf-8")
            self.saved_logs[container] = text

    def workers_up(
        self,
        *,
        lease: float = SHORT_LEASE,
        failpoint: str = "",
        failpoint_tool: str = "",
        sandbox_timeout: int | None = None,
    ) -> None:
        """Bring all workers up with these settings. Containers that already match are kept.

        A worker that is replaced is recorded as recreated, until the
        command returned. `sandbox_timeout` sets the sandbox's timeout and
        a stop grace period it fits in; unset, the chaos stack's own.
        """
        self.save_logs()
        before = set(self.workers())
        began = datetime.now(UTC)
        env = {
            "CHAOS_LEASE_SECONDS": f"{lease:g}",
            "CHAOS_HEARTBEAT_SECONDS": f"{heartbeat_of(lease):g}",
            "FAILPOINT": failpoint,
            "FAILPOINT_TOOL": failpoint_tool,
        }
        if sandbox_timeout is not None:
            env["CHAOS_SANDBOX_TIMEOUT_SECONDS"] = str(sandbox_timeout)
            env["STOP_GRACE_SECONDS"] = str(sandbox_timeout + STOP_GRACE_MARGIN)
        self.run(
            *COMPOSE,
            "up",
            "--detach",
            "--wait",
            "--no-deps",
            "--no-build",
            "--scale",
            f"worker={WORKERS}",
            "worker",
            env=env,
        )
        ended = datetime.now(UTC)
        heartbeat = heartbeat_of(self.lease)
        for container in sorted(before - set(self.workers())):
            self.acts.append(Act(chaos_record.RECREATE, container, began, heartbeat, until=ended))
        self.lease, self.failpoint = lease, failpoint

    def workers(self) -> dict[str, str]:
        """Container id -> state, for every worker container, running or not."""
        out = self.run(*COMPOSE, "ps", "--all", "--format", "{{.ID}} {{.State}}", "worker")
        return dict(line.split() for line in out.splitlines() if line.strip())

    def start_stopped_workers(self) -> None:
        for container, state in self.workers().items():
            if state != "running":
                self.start(container, check=False)

    def holder(self, job_id: str) -> str | None:
        """The container that holds the job's lease, or None."""
        return stack_helpers.holder(self.job(job_id)["lease_owner"], self.workers)

    def logs(self, container: str, since: datetime) -> str:
        # The services log to standard error, and `docker logs` passes that on as its own.
        return docker(
            "docker", "logs", "--since", since.isoformat(), container, check=False, both=True
        )

    def worker_logs(self, since: datetime) -> str:
        return "".join(self.logs(container, since) for container in self.workers())

    def logs_by_worker(self, since: datetime) -> dict[str, str]:
        """Each worker's log from `since` on, by container, a recreated one's from its saved log."""
        found = dict(self.saved_logs)
        for container in self.workers():
            found[container] = self.logs(container, since)
        return found

    def renewal_failures(self, since: datetime, *, switched_off: bool) -> list[tuple[Failure, str]]:
        """The workers' `lease renewal failed` lines from `since` on, each with its cause."""
        texts = self.logs_by_worker(since)
        acts = list(self.acts)
        heartbeat = heartbeat_of(self.lease)
        lines: list[Failure] = []
        for container, text in texts.items():
            lines += chaos_record.failures(container, text, since=since)
            acts += chaos_record.failpoint_exits(container, text, heartbeat, since=since)
        lines.sort(key=lambda line: line.at)
        return chaos_record.causes(lines, acts, switched_off=switched_off)

    # The API

    def submit(self, model: str, **changes: Any) -> str:
        response = self.api.post("/jobs", json={**EXAMPLE, "model": model, **changes})
        response.raise_for_status()
        job_id: str = response.json()["id"]
        return job_id

    def job(self, job_id: str) -> dict[str, Any]:
        return stack_helpers.job(self.api, job_id)

    def steps(self, job_id: str) -> list[dict[str, Any]]:
        return stack_helpers.steps(self.api, job_id)

    def question(self, job_id: str) -> dict[str, Any]:
        """The job's last `approval_requested` step: the question it waits on."""
        return [s for s in self.steps(job_id) if s["kind"] == "approval_requested"][-1]

    def answer(self, job_id: str, answer: str, asked: dict[str, Any] | None = None) -> int:
        """Send `approve` or `deny` for the question, by its number. Returns the status code.

        Without `asked`, the job's last question is answered.
        """
        asked = asked if asked is not None else self.question(job_id)
        response = self.api.post(f"/jobs/{job_id}/{answer}", json={"question": asked["seq"]})
        return response.status_code

    def wait_for(self, job_id: str, reached: Any, *, timeout: float, what: str) -> dict[str, Any]:
        """Poll the job until `reached(job)` is true."""
        deadline = time.monotonic() + timeout
        while True:
            job = self.job(job_id)
            if reached(job):
                return job
            if time.monotonic() > deadline:
                raise AssertionError(
                    text_safe(f"job {job_id} did not reach {what} in {timeout:g} s: {job}")
                )
            time.sleep(0.05)

    def finish(self, job_id: str, *, timeout: float = 90.0, note: str = "") -> Run:
        """Wait for a final status. A job that asks for approval gets it, and it is counted."""
        approvals: dict[str, int] = {}
        deadline = time.monotonic() + timeout
        while True:
            job = self.job(job_id)
            if job["status"] in FINAL:
                break
            if job["status"] == "needs_approval":
                asked = self.question(job_id)
                operation = asked["payload"]["operation_id"]
                if self.answer(job_id, "approve", asked) == 200:
                    approvals[operation] = approvals.get(operation, 0) + 1
            if time.monotonic() > deadline:
                raise AssertionError(
                    text_safe(f"job {job_id} was not final after {timeout:g} s: {job}")
                )
            time.sleep(0.1)
        return self.read(job_id, approvals=approvals, note=note)

    def read(self, job_id: str, *, approvals: dict[str, int] | None = None, note: str = "") -> Run:
        issues: dict[str, list[int]] = {}
        for issue in self.tracker.get("/issues").raise_for_status().json():
            if issue["operation_id"].startswith(f"{job_id}:"):
                issues.setdefault(issue["operation_id"], []).append(issue["id"])
        requests = (
            self.provider.get("/_fake/requests", params={"user_id": job_id})
            .raise_for_status()
            .json()
        )
        return Run(self.job(job_id), self.steps(job_id), requests, issues, approvals or {}, note)


def lease_trouble(logs: str, job_id: str) -> list[str]:
    """The workers' log lines about losing this job's lease: time, message, error type."""
    found = []
    for line in logs.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("job_id") != job_id:
            continue
        if entry.get("message") not in LEASE_TROUBLE:
            continue
        # A database error has no traceback: `error` names it.
        error = str(entry.get("exception") or entry.get("error") or "").strip().splitlines()
        line = " ".join(filter(None, [entry.get("time"), entry["message"], *error[-1:]]))
        found.append(text_safe(line))
    return found


def failpoint_missed(fired: int, job: dict[str, Any], logs: str) -> str:
    """Why a run did not stop its worker at the failpoint exactly once.

    The failpoint fires only while the job has no takeover. A run in which
    the first worker lost its lease before it got there is a failure, and
    this says so: the takeovers, and the lease lines of the workers' logs.
    """
    lines = lease_trouble(logs, str(job["id"]))
    return (
        f"the failpoint stopped a worker {fired} times, not once."
        f" The job had {job['takeovers']} takeovers; the failpoint fires only before the first."
        f" Lease lines in the workers' logs: {'; '.join(lines) if lines else 'none'}"
    )


# The results of the test that is running. They are written when it is over.
_pending: list[dict[str, Any]] = []
# How the body of a test ended, kept on the test for the fixture below.
_PASSED = pytest.StashKey[bool]()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Any:
    report = yield
    if report.when == "call":
        item.stash[_PASSED] = report.passed
    return report


def record(name: str, result: dict[str, Any]) -> None:
    """Keep a result with what is needed to judge and repeat it.

    It is written to the results file when the test is over, with how the
    test ended in `verdict`: `passed`, `failed`, or `void` when the clock
    was set. A result may not use that field, or `void`, for its own data.
    """
    for taken in ("verdict", "void"):
        if taken in result:
            raise ValueError(f"a result may not have a field called {taken!r}")
    entry = {
        "test": name,
        "commit": commit(),
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "workers": WORKERS,
        "provider": "fake provider",
        "machine": f"{platform.system()} {platform.machine()}, {os.cpu_count()} CPUs",
        "where": "GitHub Actions" if os.environ.get("GITHUB_ACTIONS") else "local Docker Compose",
        **result,
    }
    _pending.append(entry)


def _write_results(verdict: str, void: str | None = None) -> None:
    """Append the finished test's results to the results file, each with its verdict."""
    CHAOS_DIR.mkdir(exist_ok=True)
    with (CHAOS_DIR / "results.jsonl").open("a", encoding="utf-8") as file:
        for entry in _pending:
            entry["verdict"] = verdict
            if void is not None:
                entry["void"] = void
            line = json_safe(json.dumps(entry))
            file.write(line + "\n")
            print(f"\nRESULT {line}")
    _pending.clear()


def count_renewal_failures(chaos: Chaos, since: datetime) -> dict[str, int]:
    """Count the workers' `lease renewal failed` lines since the test began, by cause.

    The counts go into each of the test's results and are printed, with the
    lines nothing explains.
    """
    assigned = chaos.renewal_failures(since, switched_off=commit().endswith(EDITED_MARK))
    counted = chaos_record.counts(assigned)
    print(f"\nRENEWAL FAILURES {json.dumps(counted)}")
    for failure, cause in assigned:
        if cause == chaos_record.UNEXPLAINED:
            print(
                text_safe(
                    f"  unexplained: {failure.at.isoformat()} worker {failure.container[:12]}"
                    f" job {failure.job_id} {failure.error}"
                )
            )
    for entry in _pending:
        entry["renewal_failures"] = counted
    return counted


@pytest.fixture(autouse=True)
def steady_clock(request: pytest.FixtureRequest) -> Iterator[None]:
    """Void a run during which the machine's clock was set.

    A lease ends by the database's wall clock. If that clock is set forward
    while a test runs, for example when a virtual machine resumes, a live
    lease is over at once and the job is taken over. That is a known limit of
    the design, not what these tests are about, and a run it happens in
    proves nothing either way. The check is `stack_helpers.clock_moved`.

    The test's results are written here, after that check, so that a line in
    the results file never reads like a pass when the run was void or failed.
    A test on the stack first gets its count of renewal failures.
    """
    _pending.clear()
    started = stack_helpers.read_clocks()
    since = datetime.now(UTC)
    yield
    if "chaos" in request.fixturenames:
        try:
            count_renewal_failures(request.getfixturevalue("chaos"), since)
        except (RuntimeError, OSError) as error:
            # A stack that cannot be read keeps the test's result unwritten otherwise.
            print(text_safe(f"\nRENEWAL FAILURES not counted: {error!r}"))
    moved = stack_helpers.clock_moved(started)
    if moved is not None:
        _write_results("void", void=moved)
        pytest.fail(
            f"void run: {moved} during this test."
            " Leases run on the wall clock, so the result does not count."
        )
    _write_results("passed" if request.node.stash.get(_PASSED, False) else "failed")


def host_can_write(directory: Path) -> bool:
    """True if the tests can write to `directory`, or can still create it."""
    return not directory.exists() or os.access(directory, os.W_OK)


def worker_can_write(container: str, run: Callable[..., str] = docker) -> bool:
    """True if the worker in `container` can write to the crash tool's log directory."""
    test = 'test -w "$CHAOS_LOG_DIR" && echo writable'
    return run("docker", "exec", container, "sh", "-c", test, check=False).strip() == "writable"


def stop_unless(writable: bool) -> None:
    """End the test session with what to do about a `.chaos` that cannot be written to.

    The crash tool logs each run there before it ends its worker, and the
    tests keep the workers' logs there. It is a bind mount of `.chaos` on
    the host. Docker creates that directory as root when it is missing at
    the start of the stack, and then neither the workers nor the tests can
    write to it. The crash tool would fail and its worker would live, and
    the crash loop test would fail for a reason it does not name.
    """
    if writable:
        return
    pytest.exit(
        "The workers or the tests cannot write to .chaos, the directory the crash tool"
        " logs to. Docker creates it as root when it is missing at the start of the"
        " stack. Run `make chaos`, which creates it first, or make it writable by hand"
        " (`sudo chmod 777 .chaos`) and run the tests again.",
        returncode=1,
    )


@pytest.fixture(scope="session")
def chaos() -> Iterator[Chaos]:
    stack = Chaos()
    # Before the workers are brought up: that step saves their logs to .chaos.
    stop_unless(host_can_write(CHAOS_DIR))
    stack.workers_up()
    running = [container for container, state in stack.workers().items() if state == "running"]
    stop_unless(worker_can_write(running[0]))
    try:
        yield stack
    finally:
        for client in (stack.api, stack.provider, stack.tracker, stack.receiver):
            client.close()


@pytest.fixture(scope="session")
def uninterrupted(chaos: Chaos) -> list[dict[str, Any]]:
    """The last conversation of the workload job when nobody interrupts it.

    The same scenario as the interrupted runs: the provider's ids for tool
    calls carry the scenario's name.
    """
    run = chaos.finish(chaos.submit(WORKLOAD))
    assert run.job["status"] == "succeeded", run.summary()
    assert run.job["takeovers"] == 0
    assert [len(ids) for ids in run.issues.values()] == [1]
    return run.last_conversation


def pytest_sessionstart(session: pytest.Session) -> None:
    """End the session before any test unless every worker is on the fake provider."""
    check = subprocess.run(  # noqa: S603 - fixed program and script
        [sys.executable, str(REPO_ROOT / "scripts" / "check_fake_provider.py")],
        capture_output=True,
        text=True,
        check=False,
    )
    if check.returncode != 0:
        pytest.exit(check.stderr.strip(), returncode=pytest.ExitCode.USAGE_ERROR)
