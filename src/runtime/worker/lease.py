"""A worker's own view of its lease, and the heartbeat that renews it.

The database decides who holds a job. This is the worker's estimate of that,
kept on its monotonic clock so that a pause of the worker shows up here
without asking the database. It is checked right before the worker starts
something with an effect outside the database: a tool or a model call. Work
already running ends when the lease is lost or its deadline passes
(`wait_lost`, ADR 0057).
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from datetime import timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.store import held
from runtime.store.errors import log_failure
from runtime.store.held import LeaseLost

log = logging.getLogger("runtime.worker")


class Lease:
    """One claim of one job, and until when the worker may rely on it."""

    def __init__(
        self,
        job_id: UUID,
        epoch: int,
        length: timedelta,
        *,
        claimed_at: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """`claimed_at` is the clock's time just before the claim was sent."""
        if length <= timedelta(0):
            raise ValueError("lease length must be positive")
        self.job_id = job_id
        self.epoch = epoch
        self.length = length
        self.clock = clock
        # Counted from when the claim was sent, not from when its answer
        # arrived: the database started the lease somewhere in between, so
        # this deadline is never later than the real one.
        self._deadline = claimed_at + length.total_seconds()
        self._lost = False
        self._lost_signal = asyncio.Event()

    @property
    def lost(self) -> bool:
        """True once the database has refused a write under this lease."""
        return self._lost

    def mark_lost(self) -> None:
        self._lost = True
        self._lost_signal.set()

    async def wait_lost(self) -> None:
        """Return once the worker can no longer rely on the lease.

        That is when the database refused a write under it, or when the
        deadline passed: a whole lease went by without a renewal that
        succeeded. A renewal that failed or timed out moves nothing; one that
        succeeded moves the deadline, and the wait follows it. Work in flight
        is ended then, though a database that comes back before anyone claims
        the job would still have taken its result (ADR 0057).
        """
        # A deadline only moves later. Each time the timer comes due, it is
        # set again to what is left: nothing, unless a renewal moved it.
        while not self._lost and (left := self.remaining()) > 0:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(left):
                    await self._lost_signal.wait()

    def renewed(self, sent_at: float) -> None:
        """A renewal that was sent at `sent_at` succeeded.

        A deadline that has passed stays passed: the work was ended at it,
        and a renewal answered later brings nothing back (ADR 0057).
        """
        if self.remaining() <= 0:
            return
        self._deadline = max(self._deadline, sent_at + self.length.total_seconds())

    def remaining(self) -> float:
        """Seconds until the deadline, 0 when it has passed or the lease is lost."""
        if self._lost:
            return 0.0
        return max(0.0, self._deadline - self.clock())

    def check(self) -> None:
        """Raise LeaseLost unless the worker can still rely on the lease."""
        if self.remaining() <= 0:
            raise LeaseLost(self.job_id, self.epoch)


async def keep_renewing(engine: AsyncEngine, lease: Lease, interval: float) -> None:
    """The heartbeat: renew the lease every `interval` seconds.

    It runs beside the job until it is cancelled, or until the database
    says the lease is gone. A renewal that cannot be sent is logged and tried
    again at the next beat. The lease's own deadline covers that case: once
    it passes, `wait_lost` returns, and the heartbeat ends with no renewal
    sent. Only a new claim takes the job again then. The beats keep their
    pace: a renewal that hung until it timed out is followed by the next at
    once, so one renewal that failed does not cost the lease while two beats
    fit in it (ADR 0057).
    """
    sent_at: float | None = None
    while True:
        # A beat every `interval` from the last one sent, however long it took.
        await asyncio.sleep(interval if sent_at is None else sent_at + interval - lease.clock())
        if lease.remaining() <= 0:
            return
        sent_at = lease.clock()
        try:
            # A renewal that hangs must not hold up the next one.
            async with asyncio.timeout(interval):
                await held.renew_lease(
                    engine, job_id=lease.job_id, lease_epoch=lease.epoch, lease=lease.length
                )
        except LeaseLost:
            lease.mark_lost()
            log.warning("lease lost", extra={"job_id": lease.job_id, "lease_epoch": lease.epoch})
            return
        except Exception as error:
            log_failure(log, "lease renewal failed", error, job_id=lease.job_id)
            continue
        lease.renewed(sent_at)
