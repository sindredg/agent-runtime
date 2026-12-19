"""What a worker checks before it connects to the database."""

import asyncio
import dataclasses
import ipaddress
import os
import signal
import socket
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from runtime.config import CLAUDE_CODE_STOP_SECONDS, STOP_MARGIN_SECONDS, ConfigError, WorkerConfig
from runtime.sandbox.docker import SandboxError
from runtime.scope import FIXED_DENY
from runtime.store.jobs import Job, PassedOver
from runtime.store.kinds import JobKind
from runtime.store.status import JobStatus
from runtime.store.steps import Step
from runtime.tools.base import Tool, ToolResult
from runtime.tools.registration import ToolsRefused
from runtime.worker import __main__ as worker_main
from runtime.worker import model_proxy
from runtime.worker.claude_code import ClaudeCode, ModelPath
from runtime.worker.halt import Halt
from runtime.worker.held_job import HeldJob
from runtime.worker.lease import Lease

ENV = {"DATABASE_URL": "postgresql://u:p@127.0.0.1:9/none", "MODEL": "m", "ANTHROPIC_API_KEY": "k"}


class Reached(Exception):
    """The start got as far as the database."""


async def no_networks(docker: Any, networks: Any) -> tuple[Any, ...]:
    return FIXED_DENY


async def enough_cpus(docker: Any, cpus: float) -> None:
    """The CPU check of a host with enough: these starts reach no Docker."""


def start(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    def engine(url: str) -> Any:
        raise Reached

    # The host's ptrace setting is not what these tests are about.
    monkeypatch.setattr(worker_main, "check_host", lambda: None)
    monkeypatch.setattr(worker_main, "scoped_deny_list", no_networks)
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


def local_port(address: Any, port: int) -> socket.socket:
    """The proxy's socket on a free local port, in place of the models address."""
    return socket.create_server(("127.0.0.1", 0))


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


def test_a_worker_hands_one_passed_over_set_to_its_claims_and_its_deadline_timer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job the claim passes over, `fail_overdue` passes over too, for a lease length."""
    seen: dict[str, Any] = {}

    async def ready(engine: Any, stop: Any, **flags: bool) -> bool:
        return True

    async def idle(*args: Any, **kwargs: Any) -> None:
        return None

    async def failing_overdue(engine: Any, stop: Any, *, passed_over: Any) -> None:
        seen["overdue"] = passed_over

    async def working(*args: Any, passed_over: Any, **kwargs: Any) -> None:
        seen["claims"] = passed_over

    monkeypatch.setattr(worker_main, "worker_engine", lambda url: Engine())
    monkeypatch.setattr(worker_main, "wait_for_app_role", ready)
    monkeypatch.setattr(worker_main, "keep_alive", idle)
    monkeypatch.setattr(worker_main, "keep_sweeping", idle)
    monkeypatch.setattr(worker_main, "keep_failing_overdue", failing_overdue)
    monkeypatch.setattr(worker_main, "work", working)
    asyncio.run(worker_main.run(WorkerConfig.from_env({**ENV, "LEASE_SECONDS": "45"})))

    assert isinstance(seen["claims"], PassedOver)
    assert seen["overdue"] is seen["claims"]
    assert seen["claims"].backoff == timedelta(seconds=45)


# A worker that runs `claude_code` jobs replaces what the coding agent leaves
# in its workspace, as the owner of those files.

CLAUDE_CODE = {
    "WORKER_KINDS": "claude_code",
    "CLAUDE_CODE_IMAGE": "claude-code:dev",
    "SANDBOX_IMAGE": "sandbox:dev",
    "SANDBOX_VOLUME": "v",
    "GUARD_IMAGE": "guard:dev",
    "SANDBOX_NETWORK": "guards",
    "SANDBOX_DENY_NETWORKS": "default,models",
    "MODEL_PROXY_NETWORK": "models",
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

    async def path(docker: Any, **named: Any) -> ModelPath:
        seen["path"] = named
        return ModelPath("guard:dev", "models", ipaddress.IPv4Address("10.9.0.2"), 8081, FIXED_DENY)

    monkeypatch.setattr(worker_main, "check_host", lambda: None)
    monkeypatch.setattr(worker_main, "check_socket", lambda path: None)
    monkeypatch.setattr(os, "getuid", lambda: 10001)
    monkeypatch.setattr(worker_main, "worker_engine", lambda url: Engine())
    monkeypatch.setattr(worker_main, "wait_for_app_role", ready)
    monkeypatch.setattr(worker_main, "scoped_deny_list", no_networks)
    monkeypatch.setattr(worker_main, "check_cpus", enough_cpus)
    monkeypatch.setattr(worker_main, "model_path", path)
    monkeypatch.setattr(worker_main, "bind", local_port)
    monkeypatch.setattr(worker_main, "keep_sweeping", sweeping)
    monkeypatch.setattr(worker_main, "work", working)
    monkeypatch.setattr(worker_main, "keep_alive", idle)
    monkeypatch.setattr(worker_main, "keep_failing_overdue", idle)

    asyncio.run(worker_main.run(WorkerConfig.from_env({**ENV, **CLAUDE_CODE})))

    assert isinstance(seen["sweep"], ClaudeCode)
    assert seen["sweep"] is seen["work"]
    assert seen["sweep"].path.address == ipaddress.IPv4Address("10.9.0.2")
    # Its own container, on the network named, with the runtime's networks to deny.
    assert seen["path"] == {
        "guard_image": "guard:dev",
        "network": "models",
        "port": 8081,
        "hostname": socket.gethostname(),
        "denied_networks": ("guards", "default", "models"),
    }


def test_a_worker_with_a_guard_denies_every_labelled_models_network_to_scoped_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of any kind, and also one SANDBOX_DENY_NETWORKS does not name (ADR 0049)."""
    seen: dict[str, Any] = {}
    subnets = {
        "guards": ["172.20.0.0/16"],
        "default": ["172.21.0.0/16"],
        "models": ["172.22.0.0/16"],
        "other-models": ["172.23.0.0/16"],
    }

    class Labelled:
        """Answers like a daemon with two models networks; never reaches a real socket."""

        def __init__(self, socket_path: str) -> None:
            pass

        async def network_subnets(self, name: str) -> list[str]:
            return subnets[name]

        async def networks(self, labels: dict[str, str]) -> list[str]:
            seen["labels"] = labels
            return ["models", "other-models"]

        async def aclose(self) -> None:
            return None

    class Recorded:
        def __init__(self, docker: Any, settings: Any) -> None:
            seen["deny"] = settings.deny

    async def ready(engine: Any, stop: Any, **flags: bool) -> bool:
        return True

    async def idle(*args: Any, **named: Any) -> None:
        return None

    monkeypatch.setattr(worker_main, "check_host", lambda: None)
    monkeypatch.setattr(worker_main, "check_socket", lambda path: None)
    monkeypatch.setattr(worker_main, "worker_engine", lambda url: Engine())
    monkeypatch.setattr(worker_main, "wait_for_app_role", ready)
    monkeypatch.setattr(worker_main, "Docker", Labelled)
    monkeypatch.setattr(worker_main, "Sandbox", Recorded)
    monkeypatch.setattr(worker_main, "default_tools", lambda **named: [])
    for name in ("keep_sweeping", "work", "keep_alive", "keep_failing_overdue"):
        monkeypatch.setattr(worker_main, name, idle)

    asyncio.run(
        worker_main.run(WorkerConfig.from_env({**ENV, **CLAUDE_CODE, "WORKER_KINDS": "agent"}))
    )

    assert seen["labels"] == {"agent-runtime.models": "true"}
    assert seen["deny"] == (
        *FIXED_DENY,
        *(ipaddress.ip_network(subnets[name][0]) for name in ("guards", "default", "models")),
        ipaddress.ip_network("172.23.0.0/16"),
    )


def test_a_claude_code_worker_not_on_the_models_network_does_not_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its containers would have no worker to reach: it stops, and says which network."""

    async def ready(engine: Any, stop: Any, **flags: bool) -> bool:
        return True

    class Inspected:
        def __init__(self, socket_path: str) -> None:
            pass

        async def inspect(self, name: str) -> dict[str, Any]:
            return {"NetworkSettings": {"Networks": {"default": {"IPAddress": "10.0.0.5"}}}}

        async def network_subnets(self, name: str) -> list[str]:
            return []

        async def info(self) -> dict[str, Any]:
            return {"NCPU": 8}

        async def network(self, name: str) -> dict[str, Any]:
            return {"Labels": {"agent-runtime.models": "true"}, "Internal": True}

        async def networks(self, labels: dict[str, str]) -> list[str]:
            return ["models"]

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(worker_main, "check_host", lambda: None)
    monkeypatch.setattr(worker_main, "check_socket", lambda path: None)
    monkeypatch.setattr(os, "getuid", lambda: 10001)
    monkeypatch.setattr(worker_main, "worker_engine", lambda url: Engine())
    monkeypatch.setattr(worker_main, "wait_for_app_role", ready)
    monkeypatch.setattr(worker_main, "Docker", Inspected)

    # Bounded: a worker that starts anyway runs until it is stopped.
    started = worker_main.run(WorkerConfig.from_env({**ENV, **CLAUDE_CODE}))
    with pytest.raises(SandboxError, match="no IPv4 address on the network models"):
        asyncio.run(asyncio.wait_for(started, 30))


def test_a_claude_code_worker_asking_more_cpus_than_the_docker_host_has_does_not_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Docker would refuse each of its containers, at each claim: it stops before the path."""
    reached: list[str] = []

    async def ready(engine: Any, stop: Any, **flags: bool) -> bool:
        return True

    class OneCpu:
        def __init__(self, socket_path: str) -> None:
            pass

        async def info(self) -> dict[str, Any]:
            return {"NCPU": 1}

        async def networks(self, labels: dict[str, str]) -> list[str]:
            return []

        async def aclose(self) -> None:
            return None

    async def path(docker: Any, **named: Any) -> ModelPath:
        reached.append("model_path")
        raise AssertionError("not reached")

    monkeypatch.setattr(worker_main, "check_host", lambda: None)
    monkeypatch.setattr(worker_main, "check_socket", lambda path: None)
    monkeypatch.setattr(os, "getuid", lambda: 10001)
    monkeypatch.setattr(worker_main, "worker_engine", lambda url: Engine())
    monkeypatch.setattr(worker_main, "wait_for_app_role", ready)
    monkeypatch.setattr(worker_main, "scoped_deny_list", no_networks)
    monkeypatch.setattr(worker_main, "Docker", OneCpu)
    monkeypatch.setattr(worker_main, "model_path", path)

    # Bounded: a worker that starts anyway runs until it is stopped.
    started = worker_main.run(WorkerConfig.from_env({**ENV, **CLAUDE_CODE}))
    with pytest.raises(ConfigError, match="CLAUDE_CODE_CPUS must be at most 1"):
        asyncio.run(asyncio.wait_for(started, 30))
    assert reached == []


# The model proxy of a `claude_code` worker (ADR 0048)


def a_claude_code_start(monkeypatch: pytest.MonkeyPatch, **replaced: Any) -> None:
    """Patch the start of a claude_code worker so that it runs without Docker or a database."""

    async def ready(engine: Any, stop: Any, **flags: bool) -> bool:
        return True

    async def idle(*args: Any, **named: Any) -> None:
        return None

    async def path(docker: Any, **named: Any) -> ModelPath:
        return ModelPath("guard:dev", "models", ipaddress.IPv4Address("10.9.0.2"), 8081, FIXED_DENY)

    monkeypatch.setattr(worker_main, "check_host", lambda: None)
    monkeypatch.setattr(worker_main, "check_socket", lambda path: None)
    monkeypatch.setattr(os, "getuid", lambda: 10001)
    monkeypatch.setattr(worker_main, "worker_engine", lambda url: Engine())
    monkeypatch.setattr(worker_main, "wait_for_app_role", ready)
    monkeypatch.setattr(worker_main, "scoped_deny_list", no_networks)
    monkeypatch.setattr(worker_main, "check_cpus", enough_cpus)
    monkeypatch.setattr(worker_main, "model_path", path)
    for name in ("keep_sweeping", "work", "keep_alive", "keep_failing_overdue"):
        monkeypatch.setattr(worker_main, name, idle)
    for name, value in replaced.items():
        monkeypatch.setattr(worker_main, name, value)


def test_a_model_port_that_cannot_be_bound_stops_the_start_before_any_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claimed: list[bool] = []

    def taken(address: Any, port: int) -> socket.socket:
        raise OSError(98, "Address already in use")

    async def working(*args: Any, **named: Any) -> None:
        claimed.append(True)

    a_claude_code_start(monkeypatch, bind=taken, work=working)
    with pytest.raises(OSError, match="Address already in use"):
        asyncio.run(worker_main.run(WorkerConfig.from_env({**ENV, **CLAUDE_CODE})))
    assert claimed == []


def test_the_model_proxy_serves_before_the_first_claim_and_stops_after_the_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}
    bound: list[socket.socket] = []

    def local(address: Any, port: int) -> socket.socket:
        bound.append(local_port(address, port))
        return bound[0]

    async def working(*args: Any, claude_code: Any = None, **named: Any) -> None:
        port = bound[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /v1/models HTTP/1.1\r\nhost: x\r\n\r\n")
        await writer.drain()
        seen["answer"] = await reader.readline()
        writer.close()
        await writer.wait_closed()

    a_claude_code_start(monkeypatch, bind=local, work=working)
    asyncio.run(worker_main.run(WorkerConfig.from_env({**ENV, **CLAUDE_CODE})))

    assert seen["answer"] == b"HTTP/1.1 404 Not Found\r\n"
    # Closed at the end: the port is free again.
    assert bound[0].fileno() == -1


def test_the_model_proxy_binds_the_address_and_port_of_the_models_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The values `model_path` found, not the configured port or any other address."""
    asked: list[tuple[Any, int]] = []

    async def path(docker: Any, **named: Any) -> ModelPath:
        address = ipaddress.IPv4Address("10.9.0.77")
        return ModelPath("guard:dev", "models", address, 18082, FIXED_DENY)

    def local(address: Any, port: int) -> socket.socket:
        asked.append((address, port))
        return local_port(address, port)

    a_claude_code_start(monkeypatch, bind=local, model_path=path)
    asyncio.run(worker_main.run(WorkerConfig.from_env({**ENV, **CLAUDE_CODE})))
    assert asked == [(ipaddress.IPv4Address("10.9.0.77"), 18082)]


def test_the_proxys_socket_listens_on_the_address_it_is_given_only() -> None:
    sock = model_proxy.bind(ipaddress.IPv4Address("127.0.0.1"), 0)
    try:
        address, port = sock.getsockname()
        assert address == "127.0.0.1"
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.2", port), timeout=2).close()
    finally:
        sock.close()


def test_sigterm_reaches_the_worker_with_the_proxy_up_and_a_held_call_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGTERM sets the worker's stop, and only the worker ends the proxy's server: it
    still serves after the signal. The worker stops within its stop time."""
    seen: dict[str, Any] = {}
    bound: list[socket.socket] = []

    def local(address: Any, port: int) -> socket.socket:
        bound.append(local_port(address, port))
        return bound[0]

    async def scenario() -> float:
        called = asyncio.Event()

        async def hang(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            # The provider takes the call and never answers.
            called.set()
            await reader.read()
            writer.close()

        upstream = await asyncio.start_server(hang, "127.0.0.1", 0)
        url = f"http://127.0.0.1:{upstream.sockets[0].getsockname()[1]}"

        async def working(*args: Any, stop: asyncio.Event, claude_code: Any, **named: Any) -> None:
            proxy = claude_code.proxy
            lease = Lease(JOB, 3, timedelta(hours=1), claimed_at=time.monotonic())
            running = HeldJob(a_job(), lease, Halt(JOB), stop, Steps(), [])  # type: ignore[arg-type]
            state = proxy.register(running, "m", workspace=Path("/workspaces") / str(JOB))
            body = b'{"model": "m", "max_tokens": 10, "stream": true, "messages": []}'
            reader, writer = await asyncio.open_connection("127.0.0.1", bound[0].getsockname()[1])
            writer.write(
                b"POST /v1/messages HTTP/1.1\r\nhost: x\r\ncontent-type: application/json\r\n"
                b"x-api-key: " + state.token.encode() + b"\r\n"
                b"content-length: " + str(len(body)).encode() + b"\r\n\r\n" + body
            )
            await writer.drain()
            async with asyncio.timeout(10):
                await called.wait()
            seen["signalled"] = time.monotonic()
            os.kill(os.getpid(), signal.SIGTERM)
            async with asyncio.timeout(5):
                await stop.wait()
            seen["stopped"] = time.monotonic()
            # The server goes on until the worker shuts it: uvicorn's own
            # handler would start its shutdown on the same signal.
            await asyncio.sleep(0.5)
            other, sent = await asyncio.open_connection("127.0.0.1", bound[0].getsockname()[1])
            sent.write(b"GET /v1/models HTTP/1.1\r\nhost: x\r\n\r\n")
            await sent.drain()
            seen["still serving"] = await other.readline()
            sent.close()
            # As the claim's run does once it sees the stop.
            await state.close()
            proxy.unregister(state)
            async with asyncio.timeout(10):
                seen["answer"] = await reader.readline()
            writer.close()

        a_claude_code_start(monkeypatch, bind=local, work=working)
        env = {**ENV, **CLAUDE_CODE, "ANTHROPIC_BASE_URL": url}
        try:
            await worker_main.run(WorkerConfig.from_env(env))
        finally:
            upstream.close()
        return time.monotonic()

    ended = asyncio.run(scenario())

    assert seen["stopped"] - seen["signalled"] < 1
    assert seen["still serving"] == b"HTTP/1.1 404 Not Found\r\n"
    # The held call was cut: no 200 was ever sent, so it gets the stop's refusal.
    assert seen["answer"] == b"HTTP/1.1 503 Service Unavailable\r\n"
    assert ended - seen["signalled"] < CLAUDE_CODE_STOP_SECONDS + STOP_MARGIN_SECONDS


class Steps:
    """Takes the claim's steps and keeps none."""

    tokens_added = 0

    async def append(self, kind: Any, payload: Any, *, tokens: int = 0) -> Any:
        return Step(JOB, 1, kind, payload, 3, datetime.now(UTC))


JOB = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947906")


def a_job() -> Job:
    now = datetime.now(UTC)
    return Job(
        id=JOB,
        status=JobStatus.RUNNING,
        spec={"prompt": "Build it."},
        token_budget=100_000,
        tokens_used=0,
        deadline=now + timedelta(hours=1),
        not_before=None,
        lease_owner="w",
        lease_expires_at=None,
        lease_epoch=3,
        takeovers=0,
        cancel_requested=False,
        error=None,
        created_at=now,
    )


def test_the_worker_serves_the_tools_its_entry_points_give_for_its_kinds_and_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    offered = Tool(
        name="note",
        description="Note a line.",
        input_schema={"type": "object"},
        run=lambda call: ToolResult("noted"),
        ends_within=1.0,
    )
    seen: dict[str, Any] = {}

    def tools(kinds: Any, env: Any) -> tuple[Tool, ...]:
        seen["kinds"], seen["env"] = set(kinds), dict(env)
        return (offered,)

    async def working(*args: Any, claude_code: Any, **named: Any) -> None:
        seen["served"] = dict(claude_code.proxy.tools.tools)

    a_claude_code_start(monkeypatch, bind=local_port, worker_tools=tools, work=working)
    env = {**ENV, **CLAUDE_CODE, "TRACKER_URL": "http://tracker.test"}
    asyncio.run(worker_main.run(WorkerConfig.from_env(env), env))

    assert seen["kinds"] == {JobKind.CLAUDE_CODE}
    assert seen["env"] == env
    assert seen["served"] == {"note": offered}


def test_a_refused_entry_point_stops_the_start_before_any_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claimed: list[bool] = []

    def tools(kinds: Any, env: Any) -> tuple[Tool, ...]:
        raise ToolsRefused("the tool entry point 'bad' (x:y) failed: RuntimeError: no")

    async def working(*args: Any, **named: Any) -> None:
        claimed.append(True)

    a_claude_code_start(monkeypatch, bind=local_port, worker_tools=tools, work=working)
    with pytest.raises(ToolsRefused, match="'bad'"):
        asyncio.run(worker_main.run(WorkerConfig.from_env({**ENV, **CLAUDE_CODE})))
    assert claimed == []
