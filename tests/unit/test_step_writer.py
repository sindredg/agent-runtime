"""The step writer's turns, with a stand-in store: who writes, in which order, and who does not.

Its fenced statement on a real database is in `tests/integration/test_step_writer.py`.
"""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest

from runtime.store import held
from runtime.store.held import LeaseLost
from runtime.store.steps import Step, StepConflict, StepKind
from runtime.worker.held_job import StepWriter, StoreUnreachable
from runtime.worker.lease import Lease

JOB = UUID("01a1d655-88bd-7468-afc4-5ca3a1947906")


class NotAdmitted(Exception):
    pass


def test_admission_is_asked_at_the_turn_and_a_refused_step_is_not_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The append before it holds the turn. The one after it gets the refused step's `seq`."""
    seen: list[str] = []

    async def scenario() -> tuple[StepWriter, tuple[Any, ...]]:
        commit = asyncio.Event()

        async def append_step(engine: Any, **step: Any) -> Step:
            seen.append(f"write {step['kind']}")
            await commit.wait()
            return Step(JOB, step["seq"], step["kind"], step["payload"], 1, datetime.now(UTC))

        def refuse() -> None:
            seen.append("asked")
            raise NotAdmitted

        monkeypatch.setattr(held, "append_step", append_step)
        lease = Lease(JOB, 1, timedelta(seconds=30), claimed_at=time.monotonic())
        writer = StepWriter(None, lease, last_seq=4)  # type: ignore[arg-type]
        appends = asyncio.gather(
            writer.append(StepKind.MODEL_RESPONSE, {}, tokens=3),
            writer.append(StepKind.MODEL_REQUEST, {}, tokens=5, admit=refuse),
            writer.append(StepKind.TOOL_RESULT, {}, admit=lambda: seen.append("asked too")),
            return_exceptions=True,
        )
        await asyncio.sleep(0.02)
        assert seen == ["write model_response"]
        commit.set()
        return writer, await appends

    writer, (first, refused, last) = asyncio.run(scenario())
    assert seen == ["write model_response", "asked", "asked too", "write tool_result"]
    assert isinstance(refused, NotAdmitted)
    assert (first.seq, last.seq, writer.last_seq, writer.tokens_added) == (5, 6, 6, 3)


def test_a_write_refused_under_the_lease_marks_it_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    """In that step, not at the next heartbeat: what waits to start asks the lease."""

    async def append_step(engine: Any, **step: Any) -> Step:
        raise LeaseLost(JOB, 1)

    async def scenario() -> tuple[Lease, bool]:
        monkeypatch.setattr(held, "append_step", append_step)
        lease = Lease(JOB, 1, timedelta(seconds=30), claimed_at=time.monotonic())
        writer = StepWriter(None, lease, last_seq=4)  # type: ignore[arg-type]
        before = lease.lost
        with pytest.raises(LeaseLost):
            await writer.append(StepKind.MODEL_RESPONSE, {})
        return lease, before

    lease, before = asyncio.run(scenario())
    assert (before, lease.lost, lease.remaining()) == (False, True, 0)


@pytest.mark.parametrize("stored", [True, False])
def test_a_taken_seq_after_a_lost_answer_is_the_claims_own_step(
    monkeypatch: pytest.MonkeyPatch, stored: bool
) -> None:
    """A job is dropped for it, not failed as by a crash: the next claim reads the log.

    Once a later step went in, the write before it was not stored, and a taken `seq`
    is a conflict again.
    """
    log = {4}
    lost = [True]

    async def append_step(engine: Any, **step: Any) -> Step:
        if step["seq"] in log:
            raise StepConflict(JOB, step["seq"])
        if lost:
            lost.clear()
            if stored:
                log.add(step["seq"])
            raise ConnectionResetError
        log.add(step["seq"])
        return Step(JOB, step["seq"], step["kind"], step["payload"], 1, datetime.now(UTC))

    async def scenario() -> list[Any]:
        monkeypatch.setattr(held, "append_step", append_step)
        lease = Lease(JOB, 1, timedelta(seconds=30), claimed_at=time.monotonic())
        writer = StepWriter(None, lease, last_seq=4)  # type: ignore[arg-type]
        first = await asyncio.gather(
            writer.append(StepKind.MODEL_RESPONSE, {}), return_exceptions=True
        )
        second = await asyncio.gather(
            writer.append(StepKind.CONTAINER_ENDED, {}), return_exceptions=True
        )
        # Written by nobody this writer knows of.
        log.add(writer.last_seq + 1)
        third = await asyncio.gather(
            writer.append(StepKind.CONTAINER_ENDED, {}), return_exceptions=True
        )
        return [*first, *second, *third]

    first, second, third = asyncio.run(scenario())
    assert isinstance(first, StoreUnreachable)
    if stored:
        assert isinstance(second, StoreUnreachable)
    else:
        assert second.seq == 5
        assert isinstance(third, StepConflict)
