"""The worker's outer loop: claim a job, run it, repeat."""

import asyncio
import logging
import time
from pathlib import Path
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.provider.base import Provider
from runtime.store.errors import log_failure
from runtime.store.jobs import DEFAULT_LEASE, Job, PassedOver, claim_job, fail_overdue
from runtime.store.kinds import DEFAULT_KINDS, JobKind
from runtime.tools.base import ToolRegistry
from runtime.worker.agent import AgentSettings, run_job
from runtime.worker.claude_code import ClaudeCode, remove_ended, run_claude_code_job
from runtime.worker.workspace import remove_workspace

log = logging.getLogger("runtime.worker")


async def _wait(stop: asyncio.Event, seconds: float) -> None:
    """Sleep, but wake at once when `stop` is set."""
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        return


async def keep_alive(alive_path: Path, stop: asyncio.Event, interval: float) -> None:
    """Touch `alive_path` every `interval` seconds until `stop` is set.

    The container health check reads the file's age. It runs beside the work
    loop, so a long job does not make the worker look dead.
    """
    while not stop.is_set():
        # Blocking, but it is one metadata write to a tmpfs file every few seconds.
        alive_path.touch()  # noqa: ASYNC240
        await _wait(stop, interval)


async def work(
    engine: AsyncEngine,
    provider: Provider,
    tools: ToolRegistry,
    settings: AgentSettings,
    *,
    worker_id: str,
    poll_interval: float,
    stop: asyncio.Event,
    kinds: tuple[JobKind, ...] = DEFAULT_KINDS,
    claude_code: ClaudeCode | None = None,
    passed_over: PassedOver | None = None,
) -> None:
    """Claim and run jobs of `kinds` one at a time until `stop` is set.

    An `agent` job runs in the agent loop, a `claude_code` job in a
    container of its own, through `claude_code`. Once `stop` is set, no
    further job is claimed. The job in hand is released at its next step
    boundary. Removals of ended `claude_code` jobs still under way then are
    cancelled.

    A job whose ending step the database refuses for good is passed over
    for a lease length (`passed_over`, the worker's own if not given).
    """
    if JobKind.CLAUDE_CODE in kinds and claude_code is None:
        raise ValueError("a worker that claims claude_code jobs needs their runner")
    if passed_over is None:
        passed_over = PassedOver(settings.lease)
    # Removals of ended `claude_code` jobs, beside the job in hand. One at a
    # time: a burst of ended jobs does not crowd the Docker client and the
    # threads the job in hand uses.
    cleanups: set[asyncio.Task[None]] = set()
    cleaning = asyncio.Semaphore(1)

    async def clean(runner: ClaudeCode, job_id: UUID) -> None:
        async with cleaning:
            await remove_ended(runner, settings.workspace_root, job_id)

    try:
        while not stop.is_set():
            # The clock is read just before each claim statement is sent. The
            # worker's deadline for the lease counts from the last reading, the
            # one before the statement that claimed the job: never later than
            # the database's, however long the claim walked before it.
            sent_at: list[float] = []
            failed: list[Job] = []
            try:
                async with engine.begin() as conn:
                    job = await claim_job(
                        conn,
                        worker_id=worker_id,
                        lease=settings.lease,
                        failed=failed,
                        kinds=kinds,
                        passed_over=passed_over,
                        clock=time.monotonic,
                        sent_at=sent_at,
                    )
            except Exception as error:
                # The database may be restarting. Keep the worker up and try again.
                log_failure(log, "claim failed", error)
                await _wait(stop, poll_interval)
                continue
            # Jobs the claim ended (cancelled, past their deadline, at the
            # takeover limit) are final, and this worker made them so. Their
            # workspaces go, like any finished job's.
            # The claim is committed by now: a failure here must not cost the
            # job that was claimed with them.
            for ended in failed:
                if ended.kind is JobKind.CLAUDE_CODE and claude_code is not None:
                    # Its containers first, then its workspace. Docker calls
                    # can be slow: they run beside the claimed job, so they
                    # cannot use up its lease before its first renewal.
                    cleanup = asyncio.create_task(clean(claude_code, ended.id))
                    cleanups.add(cleanup)
                    cleanup.add_done_callback(cleanups.discard)
                    continue
                try:
                    await asyncio.to_thread(remove_workspace, settings.workspace_root, ended.id)
                except Exception:
                    log.exception("workspace could not be removed", extra={"job_id": ended.id})
            if job is None:
                await _wait(stop, poll_interval)
                continue
            claimed_at = sent_at[-1]
            log.info(
                "job claimed",
                extra={
                    "job_id": job.id,
                    "lease_epoch": job.lease_epoch,
                    "takeovers": job.takeovers,
                },
            )
            try:
                if job.kind is JobKind.AGENT:
                    await run_job(
                        engine, provider, tools, job, settings, claimed_at=claimed_at, stop=stop
                    )
                elif job.kind is JobKind.CLAUDE_CODE and claude_code is not None:
                    await run_claude_code_job(
                        engine, claude_code, job, settings, claimed_at=claimed_at, stop=stop
                    )
                else:
                    raise ValueError(f"this worker has no runner for kind {job.kind}")
            except Exception as error:
                # A runner records a job's own failure and drops a job it can no
                # longer write to. This is anything else; the job stays `running`
                # until its lease runs out.
                log_failure(log, "job could not be finished", error, job_id=job.id)
    finally:
        # The sweep removes what these leave.
        for cleanup in cleanups:
            cleanup.cancel()
        await asyncio.gather(*cleanups, return_exceptions=True)


# How often a worker fails the jobs that wait past their deadline. The
# deadline of a waiting job takes effect within this.
OVERDUE_INTERVAL = 1.0


async def keep_failing_overdue(
    engine: AsyncEngine,
    stop: asyncio.Event,
    interval: float = OVERDUE_INTERVAL,
    passed_over: PassedOver | None = None,
) -> None:
    """Fail the jobs that wait past their deadline, every `interval` seconds, until `stop`.

    It runs beside the work loop, so a worker busy with a long job still does
    it. Their workspaces go with the next workspace sweep. A job whose
    `error` step the database refuses for good is passed over (`passed_over`,
    for the default lease if not given).
    """
    if passed_over is None:
        passed_over = PassedOver(DEFAULT_LEASE)
    while not stop.is_set():
        try:
            async with engine.begin() as conn:
                await fail_overdue(conn, passed_over)
        except Exception as error:
            log_failure(log, "failing overdue jobs failed", error)
        await _wait(stop, interval)
