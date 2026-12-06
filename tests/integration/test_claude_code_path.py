"""A `claude_code` container reaches one TCP port on its worker and nothing else (ADR 0049).

The container is the worker's own body, as uid 10001, with the real image,
behind a guard made from the runner's own body for it. The worker is a
stand-in on the stack's networks, as compose attaches the worker, listening
on the model port and one more. Its path is read as a worker reads its own
at its start, with the stack worker's deny networks. Needs the stack
(`make up`): its networks, Postgres, the API and the fake.

Each attempt is a TCP connect with a 4 s bound. `reached` means the
connection was made and the listener's line read.
"""

import asyncio
import dataclasses
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from runtime.config import MODEL_PROXY_PORT, ClaudeCodeConfig
from runtime.sandbox.docker import Docker
from runtime.sandbox.runner import WORKDIR, SandboxSettings, deny_list, guard_ready, under_timeout
from runtime.store.steps import StepKind
from runtime.worker.claude_code import ClaudeCode, ModelPath, container_name, guard_name
from runtime.worker.model_proxy import ModelProxy

from .conftest import Stack
from .test_claude_code_image import Ran, run_container
from .test_claude_code_image import real_image as real_image
from .test_claude_code_job import GUARD_IMAGE, OTHER_PORT, UNCALLED, worker_networks
from .test_claude_code_job import model_worker as model_worker
from .test_claude_code_job import worker_path as worker_path
from .test_sandbox import SOCKET, docker_cli, scoped_job
from .test_sandbox import settings as settings
from .test_sandbox import workspace_volume as workspace_volume

# The stack's own uid for the worker and its containers.
USER = "10001:10001"
# A connect, then the first line of what the listener says.
ATTEMPTS = """
results=""
try() {
  out=$(timeout 4 bash -c "exec 3<>/dev/tcp/$2/$3 && head -c 64 <&3" 2>/dev/null)
  case $? in
    0) results="$results$1=reached $(printf %s "$out" | tr -cd 'a-z0-9 ');" ;;
    124) results="$results$1=no answer;" ;;
    *) results="$results$1=failed;" ;;
  esac
}
"""
# Another claim's container: it listens on the model port behind its own guard,
# and says so with a file in its workspace.
LISTENER = (
    "$| = 1; $s = IO::Socket::INET->new(LocalPort => %d, Listen => 5, ReuseAddr => 1)"
    ' or die; open($f, ">", "%s/listening") or die; close $f;'
    ' while ($c = $s->accept) { print $c "other claim\\n"; close $c }'
)
# How long the other claim's container may take to listen.
LISTEN_WITHIN = 60.0


def address(container: str, network: str) -> str:
    return docker_cli(
        "inspect", "--format", f'{{{{(index .NetworkSettings.Networks "{network}").IPAddress}}}}',
        container,
    ).strip()  # fmt: skip


def stack_container(service: str) -> str:
    (found,) = docker_cli(
        "ps", "--quiet", "--filter", "label=com.docker.compose.project=agent-runtime",
        "--filter", f"label=com.docker.compose.service={service}",
    ).split()  # fmt: skip
    return found


@asynccontextmanager
async def claim_guard(runner: ClaudeCode, job_id: uuid.UUID, epoch: int) -> AsyncIterator[str]:
    """A claim's guard, from the runner's own body, ready; removed on the way out."""
    docker = runner.docker
    name = guard_name(job_id, epoch)
    token = uuid.uuid4().hex
    await docker.create(name, runner.guard_config(job_id, epoch, token, lifetime=600))
    try:
        async with docker.attach(name) as said:
            await guard_ready(docker, name, said, asyncio.get_running_loop().time() + 30, token)
        yield name
    finally:
        await docker.remove(name)


async def in_guard(
    runner: ClaudeCode,
    job_id: uuid.UUID,
    epoch: int,
    guard: str,
    argv: list[str],
    *,
    image: str | None = None,
) -> Ran:
    """Run `argv` in the claim's container body, in the guard's network namespace."""
    body = runner.container_config(job_id, epoch, under_timeout("120", argv), guard=guard)
    if image is not None:
        body["Image"] = image
    return await run_container(runner.docker, container_name(job_id, epoch), body, within=150.0)


def outcomes(ran: Ran) -> tuple[str, dict[str, str]]:
    """The uid and the `name=outcome;` pairs of the last line the attempts printed."""
    uid, line = ran.stdout.decode().strip().splitlines()[-1].split(" ", 1)
    return uid, dict(pair.split("=", 1) for pair in line.split(";") if pair)


def job_directory(root: Path) -> uuid.UUID:
    """A job's directory that uid 10001 may use, as the stack's worker makes it for itself."""
    job_id = uuid.uuid4()
    (root / str(job_id)).mkdir(mode=0o777)
    (root / str(job_id)).chmod(0o777)
    return job_id


def test_a_containers_guard_lets_it_reach_its_workers_port_and_nothing_else(
    workspace_volume: tuple[Path, str], real_image: str, worker_path: ModelPath, model_worker: str
) -> None:
    root, volume = workspace_volume
    config = ClaudeCodeConfig(image=real_image)
    models, _ = worker_networks()
    worker = str(worker_path.address)
    targets = {
        "worker model port": (worker, MODEL_PROXY_PORT),
        "worker other port": (worker, OTHER_PORT),
        "worker on default": (address(model_worker, "agent-runtime_default"), MODEL_PROXY_PORT),
        "postgres": (address(stack_container("postgres"), "agent-runtime_default"), 5432),
        "api": (address(stack_container("api"), "agent-runtime_default"), 8000),
        "fake": (address(stack_container("fake-provider"), "agent-runtime_default"), 8000),
        "host gateway": (
            docker_cli(
                "network", "inspect", "--format", "{{(index .IPAM.Config 0).Gateway}}", models
            ).strip(),
            22,
        ),
        "docker0": ("172.17.0.1", 22),
        "metadata": ("169.254.169.254", 80),
        "internet": ("1.1.1.1", 443),
        "docker dns": ("127.0.0.11", 53),
    }

    async def body() -> tuple[tuple[str, dict[str, str]], Ran, str]:
        docker = Docker(SOCKET)
        try:
            runner = ClaudeCode(
                docker,
                config,
                volume=volume,
                user=USER,
                path=worker_path,
                proxy=ModelProxy(UNCALLED),
            )
            first, other = job_directory(root), job_directory(root)
            async with claim_guard(runner, other, 1) as other_guard:
                # Another claim, listening on the model port behind its own guard.
                listen = LISTENER % (MODEL_PROXY_PORT, WORKDIR)
                argv = ["perl", "-MIO::Socket::INET", "-e", listen]
                listening = asyncio.ensure_future(in_guard(runner, other, 1, other_guard, argv))
                # Listening before the attempts: a target not reached is then blocked.
                async with asyncio.timeout(LISTEN_WITHIN):
                    while not (root / str(other) / "listening").exists():
                        assert not listening.done(), listening.result()
                        await asyncio.sleep(0.1)
                other_address = address(other_guard, models)
                async with claim_guard(runner, first, 1) as guard:
                    # The rules cannot be changed from the body, with the guard's own nft.
                    nft = "; ".join(
                        f"nft {change} 2>&1; echo rc=$?"
                        for change in (
                            "flush ruleset",
                            "delete table inet guard",
                            "add rule inet guard output accept",
                        )
                    )
                    changed = await in_guard(
                        runner, first, 1, guard, ["/bin/sh", "-c", nft], image=GUARD_IMAGE
                    )
                    every = {**targets, "other claim": (other_address, MODEL_PROXY_PORT)}
                    script = ATTEMPTS + "".join(
                        f"try {json.dumps(name)} {host} {port}\n"
                        for name, (host, port) in every.items()
                    )
                    script += (
                        "getent hosts fake-provider >/dev/null"
                        ' && results="${results}names=resolved;"'
                        ' || results="${results}names=failed;"\n'
                        'echo "$(id -u) $results"\n'
                    )
                    ran = await in_guard(runner, first, 1, guard, ["/bin/bash", "-c", script])
                await docker.remove(container_name(other, 1))
                await listening
            return outcomes(ran), ran, changed.stdout.decode()
        finally:
            await docker.aclose()

    (uid, found), ran, nft = asyncio.run(body())
    print(json.dumps(found, indent=2), nft)

    assert ran.exit_code == 0, ran.stderr
    assert uid == "10001"
    assert found.pop("worker model port") == f"reached worker port {MODEL_PROXY_PORT}"
    # No name resolves: Docker's DNS is in the deny list.
    assert found.pop("names") == "failed"
    # Every other target, and the other claim.
    assert set(found) == {*targets, "other claim"} - {"worker model port"}
    assert not [name for name, outcome in found.items() if outcome.startswith("reached")], found
    # Each change refused: the body has no capability, and cannot gain one.
    blocks = nft.split("rc=")
    assert [block[:1] for block in blocks[1:]] == ["1", "1", "1"], nft
    assert all("Operation not permitted" in said for said in blocks[:-1]), nft


# An agent-kind scoped tool call and the worker's port


def test_a_scoped_call_cannot_reach_the_workers_model_port(
    stack: Stack,
    workspace_volume: tuple[Path, str],
    settings: SandboxSettings,
    worker_path: ModelPath,
) -> None:
    """The stack worker's deny list holds the models network: a scope naming the port is refused."""
    assert stack.workspace_root == workspace_volume[0]
    # The guards' network first, then SANDBOX_DENY_NETWORKS, as the worker reads them.
    _, denied = worker_networks()
    worker = str(worker_path.address)

    async def denying() -> SandboxSettings:
        docker = Docker(SOCKET)
        try:
            deny = await deny_list(docker, denied)
        finally:
            await docker.aclose()
        return dataclasses.replace(settings, guard_image=GUARD_IMAGE, network=denied[0], deny=deny)

    scoped = asyncio.run(denying())
    ran = scoped_job(
        stack,
        scoped,
        [{"host": worker, "ports": [MODEL_PROXY_PORT]}],
        f"timeout 3 bash -c 'exec 3<>/dev/tcp/{worker}/{MODEL_PROXY_PORT} && head -1 <&3'"
        " || echo blocked",
    )

    kinds = [step.kind for step in ran.steps]
    result = next(step for step in ran.steps if step.kind is StepKind.TOOL_RESULT)
    assert StepKind.TOOL_INTENT not in kinds
    assert result.payload["is_error"] is True
    assert "is in the deny list" in result.payload["content"]
