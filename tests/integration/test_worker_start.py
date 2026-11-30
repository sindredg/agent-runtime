"""A worker that is slow to write its first heartbeat is not reported unhealthy.

The worker touches its liveness file only after its start-up checks. On a
loaded host those took longer than the health check allowed, and
`docker compose up --wait` failed before the first heartbeat (issue 192).

The test starts the stack's worker service in a project of its own (see
compose.slow-start.yml), with the stack's health check and a command that
writes the first heartbeat late.
"""

import os
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = Path(__file__).with_name("compose.slow-start.yml")
# Seconds before the first heartbeat. Past the window of the old start
# period of 10 s, when 5 failed probes 5 s apart made the worker unhealthy
# after about 35 s, or about 48 s if every probe ran to its 3 s timeout.
# Well inside the window of the 60 s start period: about 85 s.
SLOW_START_SECONDS = 50


def _run(*args: str, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    # Compose reads the whole stack file, and the worker service needs this.
    env.setdefault("DOCKER_GID", str(Path("/var/run/docker.sock").stat().st_gid))
    env["SLOW_START_SECONDS"] = str(SLOW_START_SECONDS)
    return subprocess.run(  # noqa: S603 - fixed program, arguments come from the test
        args, cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False, timeout=timeout
    )


@pytest.fixture
def compose() -> Iterator[list[str]]:
    """The compose command of a throwaway project, removed afterwards."""
    command = [
        "docker",
        "compose",
        "-f",
        str(COMPOSE_FILE),
        "-p",
        f"agent-runtime-slow-start-{uuid.uuid4().hex[:8]}",
    ]
    try:
        yield command
    finally:
        # Not checked: a failed cleanup must not hide the test's own result.
        _run(*command, "down", "--volumes", "--timeout", "0")


def test_a_worker_slow_to_write_its_first_heartbeat_is_not_reported_unhealthy(
    compose: list[str],
) -> None:
    started = time.monotonic()
    done = _run(*compose, "up", "--wait", "--no-build", timeout=SLOW_START_SECONDS + 120)
    took = time.monotonic() - started

    assert done.returncode == 0, done.stdout + done.stderr
    # Not healthy before the late heartbeat: the check waited for it.
    assert took >= SLOW_START_SECONDS
