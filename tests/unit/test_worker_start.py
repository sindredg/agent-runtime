"""What a worker checks before it connects to the database."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from runtime.config import WorkerConfig
from runtime.sandbox.docker import SandboxError
from runtime.worker import __main__ as worker_main

ENV = {"DATABASE_URL": "postgresql://u:p@127.0.0.1:9/none", "MODEL": "m", "ANTHROPIC_API_KEY": "k"}


class Reached(Exception):
    """The start got as far as the database."""


def start(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    def engine(url: str) -> Any:
        raise Reached

    # The host's ptrace setting is not what these tests are about.
    monkeypatch.setattr(worker_main, "check_host", lambda: None)
    monkeypatch.setattr(worker_main, "worker_engine", engine)
    asyncio.run(worker_main.run(WorkerConfig.from_env({**ENV, **env})))


def test_a_sandbox_worker_without_the_docker_socket_stops_before_the_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    missing = str(tmp_path / "docker.sock")

    with pytest.raises(SandboxError) as refused:
        start(
            monkeypatch,
            {"SANDBOX_IMAGE": "sandbox:dev", "SANDBOX_VOLUME": "v", "DOCKER_SOCKET": missing},
        )

    assert f"the Docker socket {missing}" in str(refused.value)


def test_a_worker_without_a_sandbox_needs_no_docker_socket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(Reached):
        start(monkeypatch, {"SANDBOX_IMAGE": "", "DOCKER_SOCKET": str(tmp_path / "docker.sock")})
