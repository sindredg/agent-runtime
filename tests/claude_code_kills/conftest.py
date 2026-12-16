"""The kill and stale-container runs of `claude_code` jobs: their settings and the stack's fixtures.

The stack is the compose stack of `make up`, on the fake provider and the
fake forge. The workers are the test's own (`claude_code_workers`), with
the coding agent's real image. The session ends before any test unless
every stack worker is on the fake provider.

The run counts and the seed (`settings.py`) are printed in the header.
"""

import subprocess
import sys

import pytest

from claude_code_workers import real_image as real_image
from integration.conftest import REPO_ROOT
from integration.conftest import fake_forge_url as fake_forge_url
from integration.conftest import fake_provider_url as fake_provider_url
from integration.conftest import stack_database_url as stack_database_url

from .settings import POINT_RUNS, RUNS, SEED, STALE_RUNS


def pytest_report_header() -> str:
    return (
        f"claude_code kills: seed {SEED}, random kills {RUNS},"
        f" builds per failpoint {POINT_RUNS}, paused workers {STALE_RUNS}"
    )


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
