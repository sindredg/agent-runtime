"""What a worker checks before it connects to the database."""

import asyncio
import dataclasses
from pathlib import Path
from typing import Any

import pytest

from runtime.config import WorkerConfig
from runtime.sandbox.docker import SandboxError
from runtime.store.kinds import JobKind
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


class Engine:
    async def dispose(self) -> None:
        return None


@pytest.mark.parametrize(("trigger", "asked"), [("3000", True), ("", False)])
def test_a_worker_asks_for_the_summary_schema_only_with_a_trigger(
    monkeypatch: pytest.MonkeyPatch, trigger: str, asked: bool
) -> None:
    seen: list[bool] = []

    async def start_check(engine: Any, stop: Any, **flags: bool) -> bool:
        seen.append(flags["summaries"])
        # As when the worker is stopped before the database answers.
        return False

    monkeypatch.setattr(worker_main, "worker_engine", lambda url: Engine())
    monkeypatch.setattr(worker_main, "wait_for_app_role", start_check)
    asyncio.run(worker_main.run(WorkerConfig.from_env({**ENV, "SUMMARY_TRIGGER": trigger})))

    assert seen == [asked]


@pytest.mark.parametrize(
    ("kinds", "asked"),
    [
        ((JobKind.AGENT,), False),
        ((JobKind.CLAUDE_CODE,), True),
        ((JobKind.AGENT, JobKind.CLAUDE_CODE), True),
    ],
)
def test_a_worker_asks_for_the_container_steps_only_when_it_runs_claude_code(
    monkeypatch: pytest.MonkeyPatch, kinds: tuple[JobKind, ...], asked: bool
) -> None:
    """Built directly: WORKER_KINDS does not take `claude_code` yet."""
    seen: list[bool] = []

    async def start_check(engine: Any, stop: Any, **flags: bool) -> bool:
        seen.append(flags["container_steps"])
        return False

    monkeypatch.setattr(worker_main, "worker_engine", lambda url: Engine())
    monkeypatch.setattr(worker_main, "wait_for_app_role", start_check)
    config = dataclasses.replace(WorkerConfig.from_env(ENV), kinds=kinds)
    asyncio.run(worker_main.run(config))

    assert seen == [asked]
