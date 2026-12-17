"""Remove what no worker will: the workspaces of final and unknown jobs, and the
containers of `claude_code` jobs that no claim will remove.

The worker that makes a job final removes its workspace. Some are left
behind: the write that made the job final reached the database but its
answer did not reach the worker, or the job finished on a worker with
another workspace root. Every worker therefore sweeps its workspace root
now and then. A final job is never claimed again, so its directory is not
in use and cannot come back.

A workspace root belongs to one database: a directory named after a job
that the database does not know is removed too. A link is never followed
or removed.

A `claude_code` job's container can outlive its worker (ADR 0043). On a
worker of that kind the sweep first removes the containers of jobs this
database knows as final, and those below their job's lease epoch. A
workspace stays while a container of its job is listed, in a list read
before or after its job's status. A worker without the kind sees no
containers: it leaves `claude_code` workspaces alone.
"""

import asyncio
import logging
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.sandbox.docker import SandboxError
from runtime.sandbox.runner import KIND_LABEL, LABEL, container_epoch, container_job
from runtime.store.errors import log_failure
from runtime.store.kinds import JobKind
from runtime.store.schema import jobs
from runtime.store.status import FINAL_STATUSES, JobStatus
from runtime.worker.claude_code import ClaudeCode
from runtime.worker.workspace import remove_workspace, staging_job

log = logging.getLogger("runtime.worker")


def _job_id(name: str) -> UUID | None:
    """The job a directory name belongs to: `<id>`, or one of its staging names."""
    if (staged := staging_job(name)) is not None:
        return staged
    try:
        job_id = UUID(name)
    except ValueError:
        return None
    # Only the canonical spelling is a job's directory.
    return job_id if str(job_id) == name else None


def workspace_jobs(root: Path) -> set[UUID]:
    """The jobs that have a workspace or a staging directory under `root`."""
    try:
        entries = list(root.iterdir())
    except FileNotFoundError:
        return set()
    found = set()
    for entry in entries:
        job_id = _job_id(entry.name)
        if job_id is not None and entry.is_dir() and not entry.is_symlink():
            found.add(job_id)
    return found


async def kept_jobs(
    engine: AsyncEngine, ids: set[UUID], *, kind: JobKind | None = None
) -> set[UUID]:
    """Those of `ids` that are jobs and not final, and with `kind`, every job of that kind."""
    if not ids:
        return set()
    final = [status.value for status in FINAL_STATUSES]
    kept: ColumnElement[bool] = jobs.c.status.not_in(final)
    if kind is not None:
        kept = or_(kept, jobs.c.kind == kind.value)
    async with engine.connect() as conn:
        result = await conn.execute(select(jobs.c.id).where(jobs.c.id.in_(ids), kept))
        return set(result.scalars())


async def _leases(engine: AsyncEngine, ids: set[UUID]) -> dict[UUID, tuple[bool, int]]:
    """For each of `ids` this database knows: whether the job is final, and its lease epoch."""
    if not ids:
        return {}
    async with engine.connect() as conn:
        result = await conn.execute(
            select(jobs.c.id, jobs.c.status, jobs.c.lease_epoch).where(jobs.c.id.in_(ids))
        )
        return {
            row.id: (JobStatus(row.status) in FINAL_STATUSES, row.lease_epoch) for row in result
        }


async def _containers(claude_code: ClaudeCode) -> list[dict[str, Any]]:
    """The containers of `claude_code` jobs, in any state. Raises SandboxError."""
    return await claude_code.docker.containers({LABEL: "1", KIND_LABEL: JobKind.CLAUDE_CODE.value})


async def sweep_containers(engine: AsyncEngine, claude_code: ClaudeCode) -> set[UUID]:
    """Remove the containers of `claude_code` jobs that no claim will remove, in any state.

    A container goes when this database knows its job, and the job is final
    or the container's epoch is below the job's (unreadable counts as
    below). A final job is never claimed again, and the epoch only grows:
    for a container, either order of the list and the query is safe. For a
    workspace it is not: `sweep_workspaces` lists again after its own
    query. The container of a job this database does not know stays: it
    may be another stack's. With `keep_older` (failure tests only) a lower
    epoch's container stays too while its job is not final.

    Returns the jobs with a listed container that stays: unknown, held by a
    live claim, or not removed. Raises SandboxError when the list cannot be read.
    """
    found = await _containers(claude_code)
    listed = [(container, job_id) for container in found if (job_id := container_job(container))]
    if unreadable := len(found) - len(listed):
        # No job to judge them by: they stay, as an unknown job's container does.
        log.info("containers without a job id left", extra={"count": unreadable})
    leases = await _leases(engine, {job_id for _, job_id in listed})
    stay: set[UUID] = set()
    removed = failed = 0
    for container, job_id in listed:
        lease = leases.get(job_id)
        if lease is None:
            # Not a job of this database: left alone.
            stay.add(job_id)
            continue
        final, lease_epoch = lease
        epoch = container_epoch(container)
        if not final and epoch is not None and epoch >= lease_epoch:
            # The live claim's own container.
            stay.add(job_id)
            continue
        if not final and claude_code.keep_older:
            # An older claim's container, kept for a failure test.
            stay.add(job_id)
            continue
        try:
            await claude_code.docker.remove(str(container["Id"]))
        except SandboxError as error:
            log.warning("job container not swept", extra={"job_id": job_id, "error": str(error)})
            stay.add(job_id)
            failed += 1
            continue
        removed += 1
    if removed or failed:
        log.info("containers swept", extra={"removed": removed, "failed": failed})
    return stay


async def sweep_workspaces(
    engine: AsyncEngine, root: Path, claude_code: ClaudeCode | None = None
) -> int:
    """Remove the workspaces under `root` of jobs that are final or unknown. Returns how many.

    With `claude_code`, on a worker of that kind, its containers are swept
    first, and a workspace whose job still has a container listed stays.
    The containers are listed again after the jobs' statuses are read: a
    container made meanwhile keeps its workspace too. A list that cannot be
    read skips this pass. Without, the workspaces of `claude_code` jobs
    stay, final or not: this worker cannot see their containers.
    """
    stay: set[UUID] = set()
    if claude_code is not None:
        try:
            stay = await sweep_containers(engine, claude_code)
        except SandboxError as error:
            log.warning(
                "container sweep failed: no workspace is removed this time",
                extra={"error": str(error)},
            )
            return 0
    found = await asyncio.to_thread(workspace_jobs, root)
    keep = await kept_jobs(
        engine, found, kind=None if claude_code is not None else JobKind.CLAUDE_CODE
    )
    keep |= stay
    if claude_code is not None:
        try:
            listed = await _containers(claude_code)
        except SandboxError as error:
            log.warning(
                "container list failed: no workspace is removed this time",
                extra={"error": str(error)},
            )
            return 0
        keep |= {job_id for container in listed if (job_id := container_job(container))}
    removed = 0
    for job_id in sorted(found - keep):
        await asyncio.to_thread(remove_workspace, root, job_id)
        removed += 1
    if removed:
        log.info("workspaces swept", extra={"removed": removed})
    return removed


async def keep_sweeping(
    engine: AsyncEngine,
    root: Path,
    stop: asyncio.Event,
    interval: float,
    claude_code: ClaudeCode | None = None,
) -> None:
    """Sweep every `interval` seconds until `stop` is set. A failed sweep is logged and retried.

    A pass still under way when `stop` is set is cancelled, so a slow Docker
    daemon does not hold up the worker's exit. A later pass takes up what it left.
    """
    while not stop.is_set():
        sweeping = asyncio.ensure_future(sweep_workspaces(engine, root, claude_code))
        stopping = asyncio.ensure_future(stop.wait())
        try:
            await asyncio.wait({sweeping, stopping}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopping.cancel()
            sweeping.cancel()
            await asyncio.wait({sweeping, stopping})
        if sweeping.cancelled():
            return
        try:
            sweeping.result()
        except Exception as error:
            log_failure(log, "workspace sweep failed", error)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            continue
