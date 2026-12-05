"""What a worker checks before it connects to the database."""

import asyncio
import dataclasses
import os
from pathlib import Path
from typing import Any

import pytest

from runtime.config import WorkerConfig
from runtime.sandbox.docker import SandboxError
from runtime.store.kinds import JobKind
from runtime.worker import __main__ as worker_main
from runtime.worker.claude_code import ClaudeCode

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
    """Built directly, without the image and the sandbox that WORKER_KINDS asks for."""
    seen: list[bool] = []

    async def start_check(engine: Any, stop: Any, **flags: bool) -> bool:
        seen.append(flags["container_steps"])
        return False

    monkeypatch.setattr(worker_main, "worker_engine", lambda url: Engine())
    monkeypatch.setattr(worker_main, "wait_for_app_role", start_check)
    config = dataclasses.replace(WorkerConfig.from_env(ENV), kinds=kinds)
    asyncio.run(worker_main.run(config))

    assert seen == [asked]


# A worker that runs `claude_code` jobs replaces what the coding agent leaves
# in its workspace, as the owner of those files.

CLAUDE_CODE = {
    "WORKER_KINDS": "claude_code",
    "CLAUDE_CODE_IMAGE": "claude-code:dev",
    "SANDBOX_IMAGE": "sandbox:dev",
    "SANDBOX_VOLUME": "v",
}


def test_a_claude_code_worker_whose_uid_is_not_the_containers_stops_before_the_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_main, "check_socket", lambda path: None)
    monkeypatch.setattr(os, "getuid", lambda: 4242)

    with pytest.raises(SandboxError, match="sandbox user 10001:10001 is not the worker's uid 4242"):
        start(monkeypatch, CLAUDE_CODE)


def test_a_claude_code_worker_with_the_containers_uid_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_main, "check_socket", lambda path: None)
    monkeypatch.setattr(os, "getuid", lambda: 10001)

    with pytest.raises(Reached):
        start(monkeypatch, CLAUDE_CODE)


def test_an_agent_worker_does_not_compare_the_uids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_main, "check_socket", lambda path: None)
    monkeypatch.setattr(os, "getuid", lambda: 4242)

    with pytest.raises(Reached):
        start(monkeypatch, {**CLAUDE_CODE, "WORKER_KINDS": "agent"})


@pytest.mark.parametrize("kinds", ["agent", "claude_code"])
def test_a_sandbox_worker_on_a_host_that_fails_its_check_stops_before_the_database(
    monkeypatch: pytest.MonkeyPatch, kinds: str
) -> None:
    """A host where ptrace could stop `timeout` runs no worker with the sandbox, of either kind."""

    def refused() -> None:
        raise SandboxError("kernel.yama.ptrace_scope is 0")

    def engine(url: str) -> Any:
        raise Reached

    monkeypatch.setattr(worker_main, "check_host", refused)
    monkeypatch.setattr(worker_main, "check_socket", lambda path: None)
    monkeypatch.setattr(os, "getuid", lambda: 10001)
    monkeypatch.setattr(worker_main, "worker_engine", engine)

    config = WorkerConfig.from_env({**ENV, **CLAUDE_CODE, "WORKER_KINDS": kinds})
    with pytest.raises(SandboxError, match="ptrace_scope"):
        asyncio.run(worker_main.run(config))


def test_a_claude_code_worker_hands_its_runner_to_the_container_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same runner as the work loop's: without it no container of the kind is removed."""
    seen: dict[str, object] = {}

    async def ready(engine: Any, stop: Any, **flags: bool) -> bool:
        return True

    async def sweeping(
        engine: Any, root: Any, stop: Any, interval: float, claude_code: Any = None
    ) -> None:
        seen["sweep"] = claude_code

    async def working(*args: Any, claude_code: Any = None, **named: Any) -> None:
        seen["work"] = claude_code

    async def idle(*args: Any, **named: Any) -> None:
        return None

    monkeypatch.setattr(worker_main, "check_host", lambda: None)
    monkeypatch.setattr(worker_main, "check_socket", lambda path: None)
    monkeypatch.setattr(os, "getuid", lambda: 10001)
    monkeypatch.setattr(worker_main, "worker_engine", lambda url: Engine())
    monkeypatch.setattr(worker_main, "wait_for_app_role", ready)
    monkeypatch.setattr(worker_main, "keep_sweeping", sweeping)
    monkeypatch.setattr(worker_main, "work", working)
    monkeypatch.setattr(worker_main, "keep_alive", idle)
    monkeypatch.setattr(worker_main, "keep_failing_overdue", idle)

    asyncio.run(worker_main.run(WorkerConfig.from_env({**ENV, **CLAUDE_CODE})))

    assert isinstance(seen["sweep"], ClaudeCode)
    assert seen["sweep"] is seen["work"]
