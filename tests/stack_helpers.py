"""What the suites that run Docker share: commands, the job and its steps, the clock check.

Most suites drive the compose stack with their own file on top. The helpers
here take what they act on as arguments, so that a unit test can stand in
for the API or for docker in the conftest that calls them.

The pytest setting `pythonpath` puts `tests/` on the path, so the conftests
import this module by one name however pytest loads them.
"""

import os
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2

REPO_ROOT = Path(__file__).resolve().parents[1]
FINAL = ("succeeded", "failed", "cancelled")
# What a worker logs when it stops at a failpoint.
FIRED = "failpoint reached, stopping the worker"
# The most steps one `GET /jobs/{id}/steps` returns (MAX_PAGE in the API).
PAGE = 1000
# Seconds the wall clock may drift from the monotonic clock during one test
# before the run is void. A clock that is only being disciplined stays far below.
CLOCK_STEP_LIMIT = 1.0
# How many of a failed command's arguments its error names. The lab passes a
# password further on, and pytest prints the error.
SHOWN_ARGUMENTS = 8


def docker(
    *args: str, env: dict[str, str] | None = None, check: bool = True, both: bool = False
) -> str:
    """Run a command in the repository and return its standard output.

    With `both`, standard error follows it. `docker logs` passes the
    services' log on as its own standard error, so a log is read with `both`.
    """
    done = subprocess.run(  # noqa: S603 - fixed program, arguments come from the tests
        args,
        cwd=REPO_ROOT,
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    if check and done.returncode != 0:
        shown = " ".join(args[:SHOWN_ARGUMENTS])
        raise RuntimeError(
            f"{shown} ... failed with {done.returncode}:\n{done.stdout}\n{done.stderr}"
        )
    return done.stdout + done.stderr if both else done.stdout


def commit() -> str:
    """The commit the run is at, marked when the tree has changes."""
    head = docker("git", "rev-parse", "--short", "HEAD").strip()
    dirty = docker("git", "status", "--porcelain").strip()
    return f"{head}{' (uncommitted changes)' if dirty else ''}"


def job(api: httpx2.Client, job_id: str) -> dict[str, Any]:
    found: dict[str, Any] = api.get(f"/jobs/{job_id}").raise_for_status().json()
    return found


def steps(api: httpx2.Client, job_id: str) -> list[dict[str, Any]]:
    """Every step of the job, read page by page until a page is not full."""
    found: list[dict[str, Any]] = []
    after = 0
    while True:
        page = api.get(f"/jobs/{job_id}/steps", params={"after": after, "limit": PAGE})
        read: list[dict[str, Any]] = page.raise_for_status().json()["steps"]
        found += read
        if len(read) < PAGE:
            return found
        after = read[-1]["seq"]


def holder(owner: str | None, containers: Callable[[], Iterable[str]]) -> str | None:
    """The container whose worker is `owner`, the lease owner of a job, or None.

    A worker's id is its host name, which is the start of its container's
    id, and its pid. `containers` lists the worker containers. It is called
    only when the job has an owner: listing them is a docker command.
    """
    if not owner:
        return None
    return next((c for c in containers() if owner.startswith(c[:12])), None)


def host_wall_clock() -> float:
    """The host's wall clock, looked up on each call."""
    return time.time()


# The wall clock the check reads. A nested pytest run of the suites' fixtures
# sets one of its own, so that a step of the host's clock cannot void its tests.
wall_clock: Callable[[], float] = host_wall_clock


@dataclass(frozen=True)
class Clocks:
    wall: float
    monotonic: float


def read_clocks() -> Clocks:
    return Clocks(wall_clock(), time.monotonic())


def clock_moved(since: Clocks) -> str | None:
    """Why a test that started at `since` is void, or None.

    A lease ends by the database's wall clock. If that clock is set forward
    while a test runs, for example when a virtual machine resumes, a live
    lease is over at once and the job is taken over. A run it happens in
    shows nothing either way. The monotonic clock is never set.
    """
    step = (wall_clock() - since.wall) - (time.monotonic() - since.monotonic)
    if abs(step) > CLOCK_STEP_LIMIT:
        return f"the wall clock moved {step:+.1f} s against the monotonic clock"
    return None
