"""The step writer of a held job, against a real Postgres.

Each step takes the next `seq`. Callers that append at the same time are
served one after another, so none of them takes a `seq` another already has.
"""

import asyncio
import time
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.store.jobs import Job, claim_job, get_job
from runtime.store.steps import Step, StepKind, read_steps
from runtime.worker.held_job import StepWriter
from runtime.worker.lease import Lease

from .conftest import new_job, with_engine

APPENDS = 5


def test_appends_made_at_once_get_consecutive_seqs_and_no_conflict(database_url: str) -> None:
    async def body(
        engine: AsyncEngine,
    ) -> tuple[StepWriter, list[Step | BaseException], list[Step], Job | None]:
        async with engine.begin() as conn:
            await new_job(conn)
            job = await claim_job(conn, worker_id="w1", lease=timedelta(seconds=30))
        assert job is not None
        lease = Lease(job.id, job.lease_epoch, timedelta(seconds=30), claimed_at=time.monotonic())
        writer = StepWriter(engine, lease, last_seq=0)
        results = await asyncio.gather(
            *(writer.append(StepKind.MODEL_RESPONSE, {"n": n}, tokens=1) for n in range(APPENDS)),
            return_exceptions=True,
        )
        async with engine.begin() as conn:
            return writer, results, await read_steps(conn, job.id), await get_job(conn, job.id)

    writer, results, steps, job = with_engine(database_url, body)
    assert [r for r in results if isinstance(r, BaseException)] == []
    assert sorted(r.seq for r in results if isinstance(r, Step)) == list(range(1, APPENDS + 1))
    assert [step.seq for step in steps] == list(range(1, APPENDS + 1))
    assert sorted(step.payload["n"] for step in steps) == list(range(APPENDS))
    assert (writer.last_seq, writer.tokens_added) == (APPENDS, APPENDS)
    assert job is not None
    assert job.tokens_used == APPENDS
