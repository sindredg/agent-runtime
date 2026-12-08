"""The keyed check's session: its settings, the stack's fixtures, and the test's worker.

The stack is the compose stack of `make up`, on the fake provider; only the
test's own worker gets the provider of CLAUDE_CODE_CHECK_PROVIDER
(`settings.py`). The session ends before any test when the settings are
refused. On the fake it also ends unless every stack worker is on the fake.
On the Claude API it ends unless the coding agent's image is already built:
the run with the key builds nothing.
"""

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from claude_code_workers import (
    COMPOSE_FILE,
    FAKE_PROVIDER,
    IMAGE,
    Workers,
    started,
)
from claude_code_workers import real_image as real_image
from integration.conftest import REPO_ROOT
from integration.conftest import fake_provider_url as fake_provider_url
from integration.conftest import stack_database_url as stack_database_url
from runtime.provider.messages import CLAUDE_API_URL

from .settings import Settings, settings

OVERLAY = Path(__file__).with_name("compose.claude.yml")
URLS = {"fake": FAKE_PROVIDER, "claude": CLAUDE_API_URL}
NO_IMAGE = "Build the coding agent's image first: the run on the Claude API builds nothing."


def pytest_sessionstart(session: pytest.Session) -> None:
    try:
        chosen = settings(os.environ)
    except ValueError as refused:
        pytest.exit(str(refused), returncode=pytest.ExitCode.USAGE_ERROR)
    if chosen.provider == "fake":
        check = subprocess.run(  # noqa: S603 - fixed program and script
            [sys.executable, str(REPO_ROOT / "scripts" / "check_fake_provider.py")],
            capture_output=True,
            text=True,
            check=False,
        )
        if check.returncode != 0:
            pytest.exit(check.stderr.strip(), returncode=pytest.ExitCode.USAGE_ERROR)
        return
    inspect = ["docker", "image", "inspect", IMAGE]
    if subprocess.run(inspect, capture_output=True, check=False, timeout=60).returncode != 0:  # noqa: S603
        pytest.exit(NO_IMAGE, returncode=pytest.ExitCode.USAGE_ERROR)


@pytest.fixture(scope="session")
def check_settings() -> Settings:
    return settings(os.environ)


@pytest.fixture(scope="module")
def workers(
    check_settings: Settings, stack_database_url: str, fake_provider_url: str, real_image: str
) -> Iterator[Workers]:
    """One worker of `claude_code` jobs on the check's provider, checked before the job."""
    files = (COMPOSE_FILE, OVERLAY) if check_settings.provider == "claude" else (COMPOSE_FILE,)
    url = URLS[check_settings.provider]
    with started(
        stack_database_url, fake_provider_url, real_image, files=files, provider_url=url
    ) as found:
        yield found
