"""The coding tests' Docker project. Cleanup works without Compose files or keys."""

import os
import signal
import subprocess
import sys
from collections.abc import Callable
from uuid import UUID

from integration.conftest import DEFAULT_APP_DATABASE_URL, DEFAULT_DATABASE_URL, REPO_ROOT
from runtime.sandbox.runner import JOB_LABEL, LABEL

PROJECT = "agent-runtime-claude-code-worker"
OWNER = f"agent-runtime.test-project={PROJECT}"
SOCKET = "/var/run/docker.sock"
HOST = f"unix://{SOCKET}"
LOCAL = ["docker", "--host", HOST]


def keyed() -> bool:
    return os.environ.get("CLAUDE_CODE_CHECK_PROVIDER") == "claude"


def paths() -> dict[str, str]:
    return {name: os.environ[name] for name in ("PATH", "HOME") if name in os.environ}


def group() -> str:
    return str(os.stat(SOCKET).st_gid)


def check_settings() -> None:
    """The keyed fixture always uses the default local stack."""
    if "CLAUDE_CODE_WORKER_IMAGE" in os.environ:
        raise ValueError("Unset CLAUDE_CODE_WORKER_IMAGE for the Claude API check.")
    defaults = {
        "DATABASE_URL": DEFAULT_DATABASE_URL,
        "APP_DATABASE_URL": DEFAULT_APP_DATABASE_URL,
        "POSTGRES_PASSWORD": "runtime-dev",
        "APP_DATABASE_PASSWORD": "runtime-app-dev",
        "POSTGRES_PORT": "5432",
    }
    if any(os.environ.get(name, value) != value for name, value in defaults.items()):
        raise ValueError("The Claude API check needs the default local database settings.")


def precheck() -> int:
    """Count unfinished jobs without the key, on the same daemon as the test."""
    env = {**paths(), "DOCKER_HOST": HOST, "DOCKER_GID": group(), "COMPOSE_DISABLE_ENV_FILE": "1"}
    return subprocess.run(
        [sys.executable, "scripts/switched_off.py", "unfinished"],
        cwd=REPO_ROOT,
        env=env,
        check=False,
    ).returncode


def local_docker(*args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed commands
        [*LOCAL, *args], env=paths(), capture_output=True, text=True, check=True, timeout=90
    ).stdout


def remove_job(docker: Callable[..., str], job_id: UUID) -> None:
    """The job's sandbox and guard, including exited containers."""
    ids = docker(
        "ps",
        "--all",
        "--quiet",
        "--no-trunc",
        "--filter",
        f"label={LABEL}=1",
        "--filter",
        f"label={JOB_LABEL}={job_id}",
    ).split()
    if ids:
        docker("rm", "--force", *ids)


def cleanup(docker: Callable[..., str]) -> None:
    """Remove the key holders first, including orphans from older Compose files.

    Both networks are shared. Only labelled volumes are disposable, even if
    an unlabelled one has the same prefix. A guard mounts neither volume.
    """
    workers = docker(
        "ps",
        "--all",
        "--quiet",
        "--no-trunc",
        "--filter",
        f"label=com.docker.compose.project={PROJECT}",
    ).split()
    if workers:
        docker("rm", "--force", *workers)
    volumes = docker("volume", "ls", "--quiet", "--filter", f"label={OWNER}").split()
    jobs: set[UUID] = set()
    for volume in volumes:
        # Exact named volume mount and sandbox label prove the job belongs here.
        listed = docker(
            "ps",
            "--all",
            "--filter",
            f"label={LABEL}=1",
            "--filter",
            f"volume={volume}",
            "--format",
            '{{.Label "' + JOB_LABEL + '"}}',
        )
        for value in listed.splitlines():
            job = UUID(value)
            if str(job) != value:
                raise ValueError("unexpected test sandbox job label")
            jobs.add(job)
    for job in sorted(jobs):
        remove_job(docker, job)
    if volumes:
        docker("volume", "rm", *volumes)


def main(args: list[str]) -> int:
    if args == ["check"]:
        try:
            check_settings()
        except ValueError as error:
            print(str(error), file=sys.stderr)
            return 2
        return precheck()
    if args == ["cleanup"]:
        try:
            cleanup(local_docker)
        except OSError, ValueError, subprocess.SubprocessError:
            print("Could not remove the coding test project.", file=sys.stderr)
            return 1
        return 0
    return 2


if __name__ == "__main__":
    # The limit in the Makefile ends a slow cleanup with SIGTERM. As an exception it
    # also ends the Docker client that runs: subprocess.run kills its child then.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    sys.exit(main(sys.argv[1:]))
