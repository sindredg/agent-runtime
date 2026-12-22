"""A job while a worker holds it: the lease, the halt, the step log and the outcome.

The worker holds the job through a lease. A heartbeat renews it while the
job runs, and every write is fenced by the lease epoch. A worker that finds
its lease gone, cannot reach the database, or cannot do what the job needs
for now (Dropped), drops the job: it writes nothing more and leaves the
status to whoever holds the job next.

`hold` keeps the lease, the heartbeat and the cancel watcher for one run.
`run_held` reads the step log and the deadline, runs a body, and writes the
outcome the body ends with: finished, parked, waiting, handed back or failed.
"""

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from asyncpg import PostgresError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.store import held
from runtime.store.clock import seconds_until
from runtime.store.errors import database_error, described, log_failure, named, refused_for_good
from runtime.store.held import LeaseLost, Wait
from runtime.store.jobs import DEADLINE_ERROR, Job
from runtime.store.payload import InvalidPayload, check_json
from runtime.store.status import FINAL_STATUSES, JobStatus
from runtime.store.steps import Step, StepConflict, StepKind, read_steps
from runtime.worker.halt import Halt, Halted, HaltReason, watch_cancel
from runtime.worker.lease import Lease, keep_renewing
from runtime.worker.replay import Replay

log = logging.getLogger("runtime.worker")


class JobFailed(Exception):
    """The job cannot go on. The message becomes the job's error.

    `tokens` were spent on the job and are in no step: a response whose
    step the database refused, or one the provider client could not use.
    The write that fails the job adds them to its count.
    """

    def __init__(self, message: str, *, tokens: int = 0) -> None:
        super().__init__(message)
        self.tokens = tokens


class StoreUnreachable(Exception):
    """A read or write of the job could not be sent to the database."""


class FailureRefused(StoreUnreachable):
    """The database refused the write that fails the job. The job is dropped."""


class Dropped(Exception):
    """The worker gives the job up and writes nothing: the next claim takes it over.

    For a failure that may pass, such as a Docker daemon that cannot be
    reached. Each such claim counts as a takeover, so a failure that lasts
    ends the job at the takeover limit.
    """


# The longest error text a step keeps, for a wait and for a failed job. The
# step log is append-only and the text can be a proxy's whole error page.
ERROR_TEXT_LENGTH = 1000
CUT = " [cut]"


def cut(text: str) -> str:
    """`text`, cut to the length a step keeps."""
    if len(text) <= ERROR_TEXT_LENGTH:
        return text
    return text[: ERROR_TEXT_LENGTH - len(CUT)] + CUT


def storable[T](text: str, instead: T) -> str | T:
    """`text`, or `instead` if a JSON column cannot hold it."""
    try:
        check_json(text)
    except InvalidPayload:
        return instead
    return text


async def stored[T](call: Awaitable[T], *, write: bool, failing: bool = False) -> T:
    """Await a call to the store. A database or network error becomes StoreUnreachable.

    A `write` the database refuses for good (`refused_for_good`: a check, a
    key, a trigger's RAISE, a limit) fails the job: another worker would be
    refused the same write, after paying for the same model call. A read
    drops the job on any error: some reads come before the job can be
    failed. `failing` marks the write that fails the job, which has nothing
    left to fail into and drops it.

    LeaseLost, StepConflict and errors raised before anything is sent pass
    through unchanged: they are answers, not a failure to ask.
    """
    try:
        return await call
    except (SQLAlchemyError, PostgresError, OSError, TimeoutError) as error:
        if (write or failing) and refused_for_good(error):
            if failing:
                raise FailureRefused(named(error)) from error
            raise JobFailed(f"the database refused a write: {named(error)}") from error
        raise StoreUnreachable(named(error)) from error


class StepWriter:
    """Appends steps for one job with rising `seq`. Every step is one fenced statement.

    Appends run one at a time: callers that append at once get consecutive
    `seq` values in the order they got the lock.
    """

    def __init__(self, engine: AsyncEngine, lease: Lease, last_seq: int) -> None:
        self.engine = engine
        self._lease = lease
        self.last_seq = last_seq
        # Tokens this worker added to the job's count.
        self.tokens_added = 0
        # Set once the conversation is known. Each step written is folded
        # into it, so the log is replayed once and not after every step.
        self.state: Replay | None = None
        # The answer to the last write was lost: its step may be stored.
        self._unsure = False
        # Held from reading `last_seq` until it is moved on.
        self._lock = asyncio.Lock()

    async def append(
        self,
        kind: StepKind,
        payload: dict[str, Any],
        *,
        tokens: int = 0,
        admit: Callable[[], None] | None = None,
    ) -> Step:
        """Write one step. `admit` is asked at its turn, after the appends before it:
        when it raises, nothing is written.

        Raises StoreUnreachable also when a write before this one was stored and only
        its answer was lost: its step then holds the `seq`. A write refused under the
        lease marks it lost: whatever else waits to start asks the lease first.
        """
        async with self._lock:
            if admit is not None:
                admit()
            seq = self.last_seq + 1
            # One statement for the step and its tokens: the count and the log
            # cannot disagree.
            try:
                step = await stored(
                    held.append_step(
                        self.engine,
                        job_id=self._lease.job_id,
                        lease_epoch=self._lease.epoch,
                        seq=seq,
                        kind=kind,
                        payload=payload,
                        tokens=tokens,
                    ),
                    write=True,
                )
            except LeaseLost:
                self._lease.mark_lost()
                raise
            except StoreUnreachable:
                self._unsure = True
                raise
            except StepConflict as taken:
                if self._unsure:
                    raise StoreUnreachable(f"the answer to step {seq} was lost") from taken
                raise
            except JobFailed as refused:
                # The refusal undid the count with the step. The job's
                # failure counts the tokens instead.
                raise JobFailed(str(refused), tokens=tokens) from refused
            self._unsure = False
            self.last_seq = seq
            self.tokens_added += tokens
            if self.state is not None:
                self.state.apply(step)
            log.info("step", extra={"job_id": self._lease.job_id, "seq": seq, "kind": kind.value})
            return step


async def read_log(engine: AsyncEngine, job_id: UUID) -> list[Step]:
    """The job's step log, in `seq` order."""
    async with engine.connect() as conn:
        return await read_steps(conn, job_id)


async def race[T](
    work: Awaitable[T],
    *,
    lease: Lease,
    halt: Halt,
    stop: asyncio.Event | None = None,
    failed: Callable[[BaseException], None] | None = None,
) -> tuple[bool, T | None]:
    """Await `work` unless the job is halted, the lease is lost or over, or `stop` is set first.

    Returns (True, its result) when `work` completed, also if something
    else happened at the same moment: a complete answer is never thrown
    away. Returns (False, None) when `stop` came first. Raises LeaseLost or
    Halted when one of those came first: LeaseLost also once the lease's
    deadline passed (ADR 0057). Unless it completed, `work` is cancelled and
    waited for: a sandboxed call removes its containers then.

    An error of a watch for one of these is raised once `work` has ended. `failed`
    gets it before that, in the step in which the watch fails.
    """

    async def watched(wait: Callable[[], Awaitable[Any]]) -> None:
        try:
            await wait()
        except Exception as error:
            if failed is not None:
                failed(error)
            raise

    if lease.remaining() <= 0 or halt.reason is not None:
        # Nothing is started for a job that is already halted or dropped.
        if inspect.iscoroutine(work):
            work.close()
        if lease.remaining() <= 0:
            raise LeaseLost(lease.job_id, lease.epoch)
        halt.check()
    task = asyncio.ensure_future(work)
    waits: list[Callable[[], Awaitable[Any]]] = [lease.wait_lost, halt.wait]
    if stop is not None:
        waits.append(stop.wait)
    watchers = [asyncio.ensure_future(watched(wait)) for wait in waits]
    try:
        await asyncio.wait({task, *watchers}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for watcher in watchers:
            watcher.cancel()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, *watchers, return_exceptions=True)
    for watcher in watchers:
        # A watcher that failed says nothing about a stop, the lease or a
        # halt. Read as one of them, the work would be given up for nothing.
        if not watcher.cancelled() and (broken := watcher.exception()) is not None:
            raise broken
    if task.done() and not task.cancelled():
        return True, task.result()
    if lease.remaining() <= 0:
        raise LeaseLost(lease.job_id, lease.epoch)
    halt.check()
    return False, None


@dataclass(frozen=True, slots=True)
class HeldJob:
    """What a body gets: the job, its lease and halt, the worker's stop, and its log."""

    job: Job
    lease: Lease
    halt: Halt
    stop: asyncio.Event
    writer: StepWriter
    # The step log as it was read when the run began.
    steps: list[Step]


@dataclass(frozen=True, slots=True)
class Outcome:
    """How a body leaves its job: `succeeded`, `needs_approval`, `waiting` or `queued`.

    With `needs_approval` comes the question the job waits on, with
    `waiting` the wait.
    """

    status: JobStatus
    question: held.Question | None = None
    wait: Wait | None = None


type Body = Callable[[HeldJob], Awaitable[Outcome]]

# How the log names a move out of `running` that the database refused.
_MOVES = {
    JobStatus.NEEDS_APPROVAL: "park",
    JobStatus.WAITING: "wait",
    JobStatus.QUEUED: "release",
    JobStatus.SUCCEEDED: "finish",
    JobStatus.CANCELLED: "cancel",
}


async def run_held(
    engine: AsyncEngine,
    job: Job,
    lease: Lease,
    stop: asyncio.Event,
    halt: Halt,
    body: Body,
    *,
    read: Callable[[AsyncEngine, UUID], Awaitable[list[Step]]] = read_log,
    time_left: Callable[[AsyncEngine, datetime], Awaitable[float]] = seconds_until,
) -> JobStatus:
    """Run `body` and record its outcome. Returns the status the job was left in:
    the body's, `failed`, or `cancelled`.

    The body returns its Outcome, or raises Halted, JobFailed, or any other
    error, which fails the job as a crash. `read` and `time_left` read the
    step log and the time to the deadline.

    The job is halted at its deadline, by the database clock: the time left
    is read once, here, and a timer kept on the worker's clock.

    Raises LeaseLost, StoreUnreachable or Dropped when the worker has to drop the job.
    """
    steps = await stored(read(engine, job.id), write=False)
    writer = StepWriter(engine, lease, last_seq=steps[-1].seq if steps else 0)
    status = JobStatus.FAILED
    failure: str | None = None
    # Spent tokens that no step counts, added by the write that fails the job.
    tokens = 0
    wait: Wait | None = None
    # The question a parked job waits on.
    question: held.Question | None = None
    left = await stored(time_left(engine, job.deadline), write=False)
    if left <= 0:
        halt.set(HaltReason.DEADLINE)
    deadline = asyncio.get_running_loop().call_later(max(left, 0), halt.set, HaltReason.DEADLINE)
    try:
        outcome = await body(HeldJob(job, lease, halt, stop, writer, steps))
        status, question, wait = outcome.status, outcome.question, outcome.wait
    except Halted as halted:
        if halted.reason is HaltReason.CANCELLED:
            status = JobStatus.CANCELLED
        else:
            failure = DEADLINE_ERROR
    except JobFailed as error:
        failure = str(error)
        tokens = error.tokens
    except LeaseLost, StoreUnreachable, Dropped:
        raise
    except Exception as error:
        log_failure(log, "job crashed", error, job_id=job.id)
        if database_error(error) is None:
            failure = f"{type(error).__name__}: {error}"
        else:
            # The job's error is shown to whoever reads the job.
            failure = described(error)
    finally:
        deadline.cancel()

    if failure is None:
        try:
            left_as = await stored(
                held.leave_running(
                    engine,
                    job_id=job.id,
                    lease_epoch=lease.epoch,
                    new_status=status,
                    wait=wait,
                    question=question,
                ),
                write=True,
            )
        except JobFailed as error:
            # The database refused the park, the wait, the release or the finish.
            log.warning(
                "move refused by the database",
                extra={
                    "job_id": job.id,
                    "move": _MOVES.get(status, status.value),
                    "question": question.seq if question else None,
                    "error": str(error),
                },
            )
            status = JobStatus.FAILED
            failure = str(error)
        else:
            # A job that would wait for a person or the provider is
            # cancelled instead if its cancel was requested meanwhile.
            status = left_as.status
            if status is JobStatus.WAITING:
                log.info(
                    "job waits for the provider",
                    extra={
                        "job_id": job.id,
                        "not_before": left_as.not_before,
                        "attempt": wait.attempt if wait else None,
                        "cause": wait.cause.value if wait else None,
                    },
                )
    if failure is not None:
        failure = storable(
            cut(failure), "the job failed with an error that cannot be stored as text"
        )
        # One statement for the `error` step and the status: a worker that
        # stops here leaves the job failed, or not failed at all. The step
        # takes the next free seq by itself, also when the failure was a
        # step that did not go in at the seq the writer expected.
        step = await _fail(engine, job.id, lease.epoch, failure, tokens)
        log.info("step", extra={"job_id": job.id, "seq": step.seq, "kind": step.kind.value})
    log.info(
        "job finished" if status in FINAL_STATUSES else "job handed back",
        extra={"job_id": job.id, "status": status.value, "error": failure},
    )
    return status


async def _fail(
    engine: AsyncEngine, job_id: UUID, lease_epoch: int, failure: str, tokens: int
) -> Step:
    """Fail the job, adding `tokens` to its count. FailureRefused drops it.

    A failure refused for good with tokens is sent once more without them:
    the count may be what the database refuses, and the job is failed once
    all the same. The tokens lost are logged, as a number.
    """

    async def fail(counted: int) -> Step:
        return await stored(
            held.fail(
                engine, job_id=job_id, lease_epoch=lease_epoch, error=failure, tokens=counted
            ),
            write=True,
            failing=True,
        )

    if tokens == 0:
        return await fail(0)
    try:
        return await fail(tokens)
    except FailureRefused as refused:
        log.warning(
            "failure refused with its tokens: sent again without them",
            extra={"job_id": job_id, "tokens": tokens, "error": str(refused)},
        )
    return await fail(0)


async def hold(
    engine: AsyncEngine,
    job: Job,
    run: Callable[[Lease, Halt], Awaitable[JobStatus]],
    *,
    lease: timedelta,
    heartbeat: float,
    claimed_at: float | None = None,
) -> JobStatus | None:
    """Hold a claimed job while `run` runs. Returns the status `run` left it in.

    A heartbeat renews the lease every `heartbeat` seconds, for `lease` each
    time. `claimed_at` is the monotonic time just before the statement that
    claimed the job was sent. Left out, the lease is counted from now. A requested cancel is
    seen within a second and sets the halt `run` gets.

    Returns None when the worker dropped the job: `run` raised LeaseLost,
    StoreUnreachable or Dropped. Nothing is written then; the job stays as it is.
    """
    held_lease = Lease(
        job.id,
        job.lease_epoch,
        lease,
        claimed_at=time.monotonic() if claimed_at is None else claimed_at,
    )
    renewing = asyncio.create_task(keep_renewing(engine, held_lease, heartbeat))
    halt = Halt(job.id)
    watcher = asyncio.create_task(watch_cancel(engine, job.id, halt))
    try:
        return await run(held_lease, halt)
    except LeaseLost:
        log.warning(
            "job dropped: the lease is gone",
            extra={"job_id": job.id, "lease_epoch": job.lease_epoch},
        )
        return None
    except StoreUnreachable as error:
        log.warning(
            "job dropped: the database refused its failure"
            if isinstance(error, FailureRefused)
            else "job dropped: the database could not be reached",
            extra={"job_id": job.id, "lease_epoch": job.lease_epoch, "error": str(error)},
        )
        return None
    except Dropped as error:
        log.warning(
            "job dropped: it cannot go on for now",
            extra={"job_id": job.id, "lease_epoch": job.lease_epoch, "error": str(error)},
        )
        return None
    finally:
        renewing.cancel()
        watcher.cancel()
        await asyncio.gather(renewing, watcher, return_exceptions=True)
