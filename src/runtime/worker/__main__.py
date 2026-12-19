"""Worker entry point: `python -m runtime.worker`."""

import asyncio
import dataclasses
import logging
import os
import signal
import socket
import warnings
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.config import WorkerConfig
from runtime.failpoints import Failpoints
from runtime.logs import configure_logging
from runtime.provider.messages import AnthropicProvider
from runtime.sandbox.docker import Docker
from runtime.sandbox.runner import Sandbox, check_host, check_socket, scoped_deny_list
from runtime.store.engine import create_engine
from runtime.store.jobs import PassedOver
from runtime.store.kinds import JobKind
from runtime.store.roles import wait_for_app_role
from runtime.tools import default_tools
from runtime.tools.registration import worker_tools
from runtime.tools.trackers import tracker_for
from runtime.worker.agent import AgentSettings
from runtime.worker.claude_code import ClaudeCode, check_cpus, check_same_user, model_path
from runtime.worker.loop import keep_alive, keep_failing_overdue, work
from runtime.worker.model_proxy import ModelProxy, Server, bind, shut, start, watch
from runtime.worker.notify import keep_notifying
from runtime.worker.runtime_tools import RuntimeTools
from runtime.worker.sweep import keep_sweeping

ALIVE_INTERVAL_SECONDS = 5.0

log = logging.getLogger("runtime.worker")


def worker_engine(database_url: str) -> AsyncEngine:
    """The worker's engine. Its bound values are step payloads, and a refusal's
    explanation in one must reach no log, so SQLAlchemy's errors leave them out."""
    return create_engine(database_url, application_name="runtime-worker", hide_parameters=True)


def failpoints_of(config: WorkerConfig) -> Failpoints:
    """The failpoints the worker's settings switch on, with both of their limits."""
    return Failpoints(
        config.failpoint, tool=config.failpoint_tool, summary=config.failpoint_summary
    )


def failure_settings(config: WorkerConfig) -> dict[str, Any] | None:
    """The failure-test settings for the start's warning line, or None when none is on."""
    keep_older = config.claude_code is not None and config.claude_code.keep_older
    if not (config.failpoint or config.chaos_log_dir or keep_older):
        return None
    return {
        "failpoint": config.failpoint,
        "chaos_tools": bool(config.chaos_log_dir),
        "keep_older_containers": keep_older,
    }


def warn_of_failure_settings(config: WorkerConfig) -> None:
    """The start's warning line, logged when any failure-test setting is on."""
    if (switched_on := failure_settings(config)) is not None:
        log.warning("chaos settings are on; this worker is for failure tests", extra=switched_on)


async def run(config: WorkerConfig, env: Mapping[str, str] | None = None) -> None:
    """Run the worker. `env` is the environment its config was read from."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    # Docker stops a container with SIGTERM; Ctrl+C sends SIGINT.
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    log.info(
        "worker started",
        extra={
            "worker_id": config.worker_id,
            "default_model": config.provider.model,
            # Whether NOTIFY_URL is set. The address itself is not logged.
            "notifies": config.notify_url is not None,
            "summary_trigger": config.summary_trigger,
            "kinds": [kind.value for kind in config.kinds],
        },
    )
    if config.sandbox is not None:
        # Before anything starts: on a host where a command could stop its
        # own timeout, the worker does not run at all.
        check_host()
        # And a worker that offers sandboxed tools has to reach Docker.
        check_socket(config.sandbox.docker_socket)
        if JobKind.CLAUDE_CODE in config.kinds:
            # It replaces what a coding agent leaves in its workspace, as their owner.
            check_same_user(config.sandbox.settings.user)
    # Read once. An entry point that does not fit stops the start (ADR 0051).
    runtime_tools = worker_tools(config.kinds, os.environ if env is None else env)
    if JobKind.CLAUDE_CODE in config.kinds:
        log.info("runtime tools offered", extra={"tools": [tool.name for tool in runtime_tools]})
    engine = worker_engine(config.database_url)
    # Before the first claim: a worker connected as the owner could change
    # or delete steps (ADR 0013), and one that summarises or runs
    # `claude_code` jobs needs a schema that holds the steps it writes.
    try:
        ready = await wait_for_app_role(
            engine,
            stop,
            summaries=config.summary_trigger is not None,
            container_steps=JobKind.CLAUDE_CODE in config.kinds,
        )
    except BaseException:
        await engine.dispose()
        raise
    if not ready:
        # Stopped while the database could not be reached.
        await engine.dispose()
        return
    provider = AnthropicProvider(api_key=config.provider.api_key, base_url=config.provider.base_url)
    settings = AgentSettings(
        default_model=config.provider.model,
        max_tokens=config.provider.max_tokens,
        workspace_root=config.workspace_root,
        lease=timedelta(seconds=config.lease_seconds),
        heartbeat=config.heartbeat_seconds,
        failpoints=failpoints_of(config),
        summary_trigger=config.summary_trigger,
    )
    docker: Docker | None = None
    sandbox: Sandbox | None = None
    if config.sandbox is not None:
        # One Docker client for the worker's life, shared by every sandboxed call.
        docker = Docker(config.sandbox.docker_socket)
        sandbox_settings = config.sandbox.settings
        if sandbox_settings.network is not None:
            sandbox_settings = dataclasses.replace(
                sandbox_settings,
                deny=await scoped_deny_list(docker, config.sandbox.denied_networks),
            )
            log.info(
                "scoped calls enabled",
                extra={"deny": [str(network) for network in sandbox_settings.deny]},
            )
        sandbox = Sandbox(docker, sandbox_settings)
    claude_code: ClaudeCode | None = None
    proxy: ModelProxy | None = None
    listening: socket.socket | None = None
    if (
        JobKind.CLAUDE_CODE in config.kinds
        and docker is not None
        and config.sandbox is not None
        and config.sandbox.settings.guard_image is not None
        and config.claude_code is not None
        and config.claude_code.proxy_network is not None
    ):
        # Docker refuses a container with more CPUs than its host has: here,
        # once, and not at each claim.
        await check_cpus(docker, config.claude_code.cpus)
        # The worker's own address on the network its jobs' containers reach
        # it by. Not there: the worker does not start (ADR 0049).
        path = await model_path(
            docker,
            guard_image=config.sandbox.settings.guard_image,
            network=config.claude_code.proxy_network,
            port=config.claude_code.proxy_port,
            hostname=socket.gethostname(),
            denied_networks=config.sandbox.denied_networks,
        )
        log.info(
            "claude_code path set",
            extra={"address": str(path.address), "port": path.port, "network": path.network},
        )
        # Bound here, before any claim: a port that cannot be bound stops the
        # worker's start as an ordinary error (ADR 0048).
        listening = bind(path.address, path.port)
        # The provider's key goes to the proxy, never to a container.
        proxy = ModelProxy(config.provider, tools=RuntimeTools(runtime_tools))
        # The same client: one Docker daemon for the tool calls and the jobs' containers.
        claude_code = ClaudeCode(
            docker,
            config.claude_code,
            volume=config.sandbox.settings.volume,
            user=config.sandbox.settings.user,
            path=path,
            proxy=proxy,
        )
    warn_of_failure_settings(config)
    server: Server | None = None
    serving: asyncio.Task[None] | None = None
    try:
        if proxy is not None and listening is not None:
            await proxy.ready()
            # Outside the task group: it serves until the work has ended,
            # and the claims' calls with it.
            server = proxy.server()
            serving = await start(server, listening)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(keep_alive(config.alive_file, stop, ALIVE_INTERVAL_SECONDS))
            tasks.create_task(
                keep_sweeping(
                    engine, config.workspace_root, stop, config.sweep_interval, claude_code
                )
            )
            # One per worker: a job the claim passes over, `fail_overdue` passes over too.
            passed_over = PassedOver(settings.lease)
            tasks.create_task(keep_failing_overdue(engine, stop, passed_over=passed_over))
            if config.notify_url is not None:
                tasks.create_task(keep_notifying(engine, config.notify_url, stop))
            working = tasks.create_task(
                work(
                    engine,
                    provider,
                    default_tools(
                        tracker=tracker_for(config.tracker) if config.tracker else None,
                        chaos_log_dir=config.chaos_log_dir,
                        sandbox=sandbox,
                    ),
                    settings,
                    worker_id=config.worker_id,
                    poll_interval=config.poll_interval,
                    stop=stop,
                    kinds=config.kinds,
                    claude_code=claude_code,
                    passed_over=passed_over,
                )
            )
            if serving is not None:
                # A proxy that stops serving ends the worker.
                tasks.create_task(watch(serving, working))
    finally:
        if server is not None and serving is not None:
            await shut(server, serving)
        if proxy is not None:
            await proxy.aclose()
        if listening is not None:
            listening.close()
        if docker is not None:
            await docker.aclose()
        await provider.aclose()
        await engine.dispose()


def quiet_serializer_warnings() -> None:
    """Drop pydantic's serializer warnings. The SDK dumps each message it reads
    with warnings on, and such a warning quotes a provider-written value of the
    wrong type, a refusal's explanation included, on stderr."""
    warnings.filterwarnings("ignore", message="Pydantic serializer warnings", category=UserWarning)


def main() -> None:
    configure_logging()
    quiet_serializer_warnings()
    asyncio.run(run(WorkerConfig.from_env()))


if __name__ == "__main__":
    main()
