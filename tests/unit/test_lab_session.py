"""The lab session stops Gitea when its setup fails.

Gitea is published on 127.0.0.1 with an admin login. A setup that fails
before the admin's new password is set must not leave it running. The lab's
fixture runs here in a pytest process of its own, without the stack: a
stand-in for docker records each command and fails the first user command.
"""

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

TESTS = """
def test_needs_the_lab(lab):
    pass
"""

DOCKER = """#!/bin/sh
echo "$*" >> "$DOCKER_CALLS"
case "$*" in
  *"gitea admin user"*) echo "the user table cannot be read" >&2; exit 1 ;;
esac
"""

LAB = "compose -f docker-compose.yml -f docker-compose.lab.yml"


def test_a_failed_setup_stops_gitea_and_starts_nothing_else(tmp_path: Path) -> None:
    (tmp_path / "test_lab_session_file.py").write_text(TESTS, encoding="utf-8")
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
            "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        },
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert "1 error" in finished.stdout, finished.stdout + finished.stderr
    assert "the user table cannot be read" in finished.stdout

    ran = calls.read_text(encoding="utf-8").splitlines()
    assert ran == [
        f"{LAB} up --detach --wait gitea",
        f"{LAB} exec -T gitea gitea admin user list",
        f"{LAB} stop gitea",
    ]
