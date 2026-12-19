"""The worker's own view of its lease: a deadline on its monotonic clock."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.store import held
from runtime.store.held import LeaseLost
from runtime.worker.lease import Lease, keep_renewing


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def lease_of(seconds: float, clock: FakeClock, claimed_at: float | None = None) -> Lease:
    return Lease(
        uuid4(),
        3,
        timedelta(seconds=seconds),
        claimed_at=clock.now if claimed_at is None else claimed_at,
        clock=clock,
    )


def test_a_lease_is_live_until_its_length_after_the_claim_was_sent() -> None:
    clock = FakeClock()
    lease = lease_of(30, clock)
    lease.check()
    clock.now += 29.9
    lease.check()
    assert lease.remaining() == pytest.approx(0.1)


@pytest.mark.parametrize("late_by", [0.0, 0.1, 3600.0])
def test_a_lease_is_over_at_its_deadline_and_after(late_by: float) -> None:
    clock = FakeClock()
    lease = lease_of(30, clock)
    clock.now += 30 + late_by
    with pytest.raises(LeaseLost) as lost:
        lease.check()
    assert (lost.value.job_id, lost.value.lease_epoch) == (lease.job_id, 3)
    assert lease.remaining() == 0.0


def test_the_deadline_counts_from_when_the_claim_was_sent_not_from_its_answer() -> None:
    """The claim took 5 seconds to come back. Those seconds are gone from the lease."""
    clock = FakeClock()
    lease = lease_of(30, clock, claimed_at=clock.now - 5)
    assert lease.remaining() == pytest.approx(25)


def test_a_renewal_runs_the_lease_from_when_the_renewal_was_sent() -> None:
    clock = FakeClock()
    lease = lease_of(30, clock)
    clock.now += 10
    sent_at = clock()
    # The answer arrives 4 seconds later. The database counted from before that.
    clock.now += 4
    lease.renewed(sent_at)
    assert lease.remaining() == pytest.approx(26)
    clock.now += 25.9
    lease.check()
    clock.now += 0.2
    with pytest.raises(LeaseLost):
        lease.check()


def test_an_answer_that_arrives_out_of_order_does_not_shorten_the_lease() -> None:
    clock = FakeClock()
    lease = lease_of(30, clock)
    clock.now += 20
    lease.renewed(clock())
    lease.renewed(clock() - 15)
    assert lease.remaining() == pytest.approx(30)


def test_a_lease_marked_lost_is_over_whatever_the_clock_says() -> None:
    clock = FakeClock()
    lease = lease_of(30, clock)
    assert not lease.lost
    lease.mark_lost()
    assert lease.lost
    with pytest.raises(LeaseLost):
        lease.check()
    # A renewal that was already on its way does not bring it back.
    lease.renewed(clock())
    with pytest.raises(LeaseLost):
        lease.check()


def test_a_renewal_answered_after_the_deadline_does_not_bring_the_lease_back() -> None:
    """Sent before the deadline, answered after it: the work was ended at the deadline."""
    clock = FakeClock()
    lease = lease_of(30, clock)
    clock.now += 25
    sent_at = clock()
    clock.now += 6
    lease.renewed(sent_at)
    assert lease.remaining() == 0.0
    with pytest.raises(LeaseLost):
        lease.check()


def test_a_lease_must_have_a_positive_length() -> None:
    with pytest.raises(ValueError, match="positive"):
        lease_of(0, FakeClock())


def test_waiting_for_the_loss_ends_when_the_database_refused_the_lease() -> None:
    async def body() -> bool:
        lease = lease_of(30, FakeClock())
        waiting = asyncio.ensure_future(lease.wait_lost())
        await asyncio.sleep(0.01)
        before = waiting.done()
        lease.mark_lost()
        async with asyncio.timeout(1):
            await waiting
        return before

    assert asyncio.run(body()) is False


def on_the_clock[T](
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch, body: Callable[[], Awaitable[T]]
) -> T:
    """Run `body` in a loop whose timers run on the fake clock."""
    loop = asyncio.new_event_loop()
    monkeypatch.setattr(loop, "time", clock)
    try:
        return loop.run_until_complete(body())
    finally:
        loop.close()


async def advance(clock: FakeClock, seconds: float, step: float = 0.5) -> None:
    """Move the fake clock on in steps, and let every timer that comes due run.

    Only ever yields: a wait for something else would block the loop for the
    real seconds until its next timer.
    """
    end = clock.now + seconds
    while clock.now < end:
        clock.now = min(end, clock.now + step)
        for _ in range(10):
            await asyncio.sleep(0)


def test_waiting_for_the_loss_ends_when_the_deadline_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A whole lease went by without a renewal: the job may be another worker's now."""
    clock = FakeClock()

    async def body() -> tuple[bool, bool]:
        lease = lease_of(30, clock)
        waiting = asyncio.ensure_future(lease.wait_lost())
        await advance(clock, 29.5)
        before = waiting.done()
        await advance(clock, 1)
        return before, waiting.done()

    assert on_the_clock(clock, monkeypatch, body) == (False, True)


def test_a_renewal_moves_the_end_of_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()

    async def body() -> tuple[bool, bool, bool]:
        lease = lease_of(30, clock)
        waiting = asyncio.ensure_future(lease.wait_lost())
        await advance(clock, 20)
        lease.renewed(clock())
        # Past the first deadline, before the renewed one.
        await advance(clock, 15)
        moved = waiting.done()
        await advance(clock, 14.5)
        before = waiting.done()
        await advance(clock, 1)
        return moved, before, waiting.done()

    assert on_the_clock(clock, monkeypatch, body) == (False, False, True)


@pytest.mark.parametrize(
    ("answers", "ended_by"),
    [
        # One renewal fails, the next ones succeed: the lease is kept.
        (["fails", "renews", "renews", "renews", "renews", "renews"], None),
        # One times out, the next ones succeed: the lease is kept.
        (["hangs", "renews", "renews", "renews", "renews", "renews"], None),
        # None succeeds: the wait ends a lease after the claim, not at the first failure.
        (["fails"] * 6, 30.0),
    ],
)
def test_a_failed_renewal_alone_does_not_end_the_wait(
    monkeypatch: pytest.MonkeyPatch, answers: list[str], ended_by: float | None
) -> None:
    clock = FakeClock()
    start = clock.now
    sent: list[float] = []

    async def renew_lease(engine: object, **_: object) -> None:
        answer = answers[len(sent)]
        sent.append(clock.now - start)
        if answer == "fails":
            raise OSError("the database is not answering")
        if answer == "hangs":
            await asyncio.sleep(3600)

    monkeypatch.setattr(held, "renew_lease", renew_lease)

    async def body() -> float | None:
        lease = lease_of(30, clock)
        heart = asyncio.ensure_future(keep_renewing(cast(AsyncEngine, None), lease, 10))
        waiting = asyncio.ensure_future(lease.wait_lost())
        ended = None
        # On past the end of the wait: a beat sent after it would show.
        while clock.now - start < 59:
            await advance(clock, 0.5)
            if ended is None and waiting.done():
                ended = clock.now - start
        heart.cancel()
        waiting.cancel()
        await asyncio.gather(heart, waiting, return_exceptions=True)
        return ended

    ended = on_the_clock(clock, monkeypatch, body)
    assert ended == (None if ended_by is None else pytest.approx(ended_by, abs=0.5))
    if ended_by is None:
        # The heartbeat kept its pace: a beat every 10 s, also after one that hung.
        assert sent == pytest.approx([10, 20, 30, 40, 50], abs=0.5)
    else:
        # No renewal is sent for a lease that is over.
        assert sent == pytest.approx([10, 20], abs=0.5)


def test_a_slow_renewal_runs_the_lease_from_its_send_not_its_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The database started the renewed lease when the renewal arrived, before its answer.

    So the worker's deadline must count from the send: counted from the
    answer, it would come later than the database's, and a worker could act
    after another one took the job over.
    """
    clock = FakeClock()
    start = clock.now
    sent: list[float] = []

    async def renew_lease(engine: object, **_: object) -> None:
        sent.append(clock.now - start)
        if len(sent) == 1:
            # The first renewal succeeds, 4 s after it was sent.
            await asyncio.sleep(4)
            return
        raise OSError("the database is not answering")

    monkeypatch.setattr(held, "renew_lease", renew_lease)

    async def body() -> float | None:
        lease = lease_of(30, clock)
        heart = asyncio.ensure_future(keep_renewing(cast(AsyncEngine, None), lease, 10))
        waiting = asyncio.ensure_future(lease.wait_lost())
        ended = None
        while clock.now - start < 59:
            await advance(clock, 0.5)
            if ended is None and waiting.done():
                ended = clock.now - start
        heart.cancel()
        waiting.cancel()
        await asyncio.gather(heart, waiting, return_exceptions=True)
        return ended

    ended = on_the_clock(clock, monkeypatch, body)
    # Sent at 10 and answered at 14: the lease runs to 40, not 44.
    assert sent[0] == pytest.approx(10, abs=0.5)
    assert ended == pytest.approx(40, abs=0.5)
