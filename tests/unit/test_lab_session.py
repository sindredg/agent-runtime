"""How a lab session ends: Gitea stopped, and the default stack back after a setup that worked.

Gitea is published on 127.0.0.1 with an admin login. A setup that fails
before the admin's new password is set must not leave it running, and
neither must a worker log that cannot be read. The lab's fixture runs here
in a pytest process of its own, without the stack: a stand-in for docker
records each command and fails the ones the case names.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

NEEDS_THE_LAB = """
def test_needs_the_lab(lab):
    pass
"""

# The setup needs Gitea's API. What the session does at its end does not.
SET_UP_WORKS = """
from lab import conftest

conftest.Lab.set_up = lambda self: None
"""

FAILS = """

def test_fails(lab):
    raise AssertionError("a case of the demo failed")
"""

DOCKER = """#!/bin/sh
echo "$*" >> "$DOCKER_CALLS"
case "$*" in
  *"ps --status running --quiet worker") echo "$RUNNING_WORKERS"; exit 0 ;;
  "exec default "*) exit 0 ;;
  "exec stale "*) echo gitea; exit 0 ;;
  "exec disappeared "*) exit 1 ;;
esac
[ -n "$DOCKER_FAILS" ] || exit 0
case "$*" in
  *"$DOCKER_FAILS"*) echo "the command failed" >&2; exit 1 ;;
esac
"""

LAB = "compose -f docker-compose.yml -f compose/docker-compose.lab.yml"
DEFAULT_STACK = "compose up --detach --wait --no-build"


def lab_session(tmp_path: Path, tests: str, fails: str, workers: str = "") -> tuple[str, list[str]]:
    """Run `tests` under the lab's conftest. Returns pytest's output and the docker commands.

    The stand-in fails every command that has `fails` in it, and none when
    `fails` is empty. A run that never reached docker gives no commands, so
    that the caller's check of the output is what fails.
    """
    (tmp_path / "test_lab_session_file.py").write_text(tests, encoding="utf-8")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "docker").write_text(DOCKER, encoding="utf-8")
    (tmp_path / "bin" / "docker").chmod(0o755)
    calls = tmp_path / "calls"
    finished = subprocess.run(  # noqa: S603 - fixed command
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(REPO_ROOT / "pyproject.toml"),
            "-p",
            "lab.conftest",
            "-p",
            "no:cacheprovider",
            "-q",
            str(tmp_path / "test_lab_session_file.py"),
        ],
        cwd=REPO_ROOT,
        env={
            **os.environ,
            "DOCKER_CALLS": str(calls),
            "DOCKER_FAILS": fails,
            "RUNNING_WORKERS": workers,
            "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        },
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    ran = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
    return finished.stdout + finished.stderr, ran


@pytest.mark.parametrize("workers", ["", "default", "default stale", "disappeared"])
def test_a_failed_setup_restores_only_for_a_running_lab_worker(
    tmp_path: Path, workers: str
) -> None:
    output, ran = lab_session(tmp_path, NEEDS_THE_LAB, fails="gitea admin user", workers=workers)
    assert "1 error" in output, output
    assert "the command failed" in output
    assert ran.count(DEFAULT_STACK) == int("stale" in workers)
    assert ran == [
        f"{LAB} up --detach --wait gitea",
        f"{LAB} exec -T gitea gitea admin user list",
        f"{LAB} stop gitea",
        f"{LAB} ps --status running --quiet worker",
        *(f'exec {worker} sh -c echo "${{TRACKER_KIND-}}"' for worker in workers.split()),
        *([DEFAULT_STACK] if "stale" in workers else []),
    ]


def test_a_session_whose_setup_worked_ends_on_the_default_stack(tmp_path: Path) -> None:
    output, ran = lab_session(tmp_path, SET_UP_WORKS + NEEDS_THE_LAB, fails="")
    assert "1 passed" in output, output
    assert ran == [f"{LAB} stop gitea", DEFAULT_STACK]


def test_a_worker_log_that_cannot_be_read_still_stops_gitea(tmp_path: Path) -> None:
    """After a failed test the session prints the workers' log before it stops Gitea."""
    output, ran = lab_session(tmp_path, SET_UP_WORKS + FAILS, fails="ps --all --quiet worker")
    assert "1 failed, 1 error" in output, output
    assert ran == [f"{LAB} ps --all --quiet worker", f"{LAB} stop gitea", DEFAULT_STACK]
