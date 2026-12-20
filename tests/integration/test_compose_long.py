"""The long stack's workers get neither the Docker socket nor its group.

They run no sandbox, and whoever controls a worker with the socket controls
the host (ADR 0008). Read from the configuration Docker Compose merges, which
is what it starts.
"""

import json
import os
import subprocess
from typing import Any

import pytest

from .conftest import REPO_ROOT

BASE = ["docker-compose.yml"]
LONG = [*BASE, "compose/docker-compose.long.yml"]
LONG_CLAUDE = [*LONG, "compose/docker-compose.claude.yml"]
SOCKET = "/var/run/docker.sock"


def worker(files: list[str]) -> dict[str, Any]:
    """The worker service as Compose merges it from `files`."""
    arguments = [argument for name in files for argument in ("-f", name)]
    env = {
        **os.environ,
        "DOCKER_GID": os.environ.get("DOCKER_GID", "999"),
        "CLAUDE_API_KEY": "not-a-real-key",
        "CLAUDE_MODEL": "not-a-model",
    }
    merged = subprocess.run(  # noqa: S603 - fixed program, file names from this module
        ["docker", "compose", *arguments, "config", "--format", "json"],  # noqa: S607
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    service: dict[str, Any] = json.loads(merged.stdout)["services"]["worker"]
    return service


def sockets(service: dict[str, Any]) -> list[str]:
    return [
        mount["source"] for mount in service.get("volumes", []) if "docker.sock" in mount["source"]
    ]


def test_the_normal_stack_gives_a_worker_the_socket_and_its_group() -> None:
    """The base the long stack takes them out of: without it the next test proves nothing."""
    service = worker(BASE)

    assert sockets(service) == [SOCKET]
    assert service.get("group_add")
    assert service["environment"]["SANDBOX_IMAGE"]


@pytest.mark.parametrize("files", [LONG, LONG_CLAUDE], ids=["long", "long-claude"])
def test_the_long_stack_gives_a_worker_neither(files: list[str]) -> None:
    service = worker(files)

    assert sockets(service) == []
    assert not service.get("group_add")
    assert service["environment"]["SANDBOX_IMAGE"] == ""
    # The workspace volume stays: a taken-over job keeps its files.
    assert [mount["source"] for mount in service["volumes"]] == ["workspaces"]
