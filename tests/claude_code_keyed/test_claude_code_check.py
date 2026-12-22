"""One `claude_code` job through a worker of its own and its model proxy (issue 424).

On the Claude API this is the keyed check; on the fake provider it is its
rehearsal, with the scenario `claude-code-hello`. The job asks for hello.txt.
The test prints one line per call and a verdict per pass line, then what it
recorded. It prints no body, no header and no key.

- K1: at least one call was answered, every answer is a 200 from the job's
  model, and the worker logged no refusal for the job.
- K2: each answer's tokens, recomputed from its stored usage, equal its
  step's. Input including cache fits that request's bound.
  The sum equals `tokens_used` within the budget. No call was cut.
  On the fake, the sum also equals what the fake answered. With no cache
  tokens anywhere, K2 is not exercised: a failure on the fake.
- K3: the job is final by its deadline, and its container and guard were
  listed, then gone within 5 s of the first look that finds the job ended.
  A job that reaches its deadline gets the runtime's 5 s to end, as in the
  limits test.

The verdicts and the printed lines are in `verdicts.py`. K4 prints counts and
the runner's fixed labels only: the job's error is shown as its length.
"""

import asyncio
import time
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine

from claude_code_workers import (
    POLL,
    POLL_PAST,
    Run,
    Watch,
    Workers,
    cancel_and_clear,
    finish,
    on_workers,
    read,
    submit,
    tokens,
    watch,
)
from integration.conftest import database_now
from runtime.sandbox.docker import Docker
from runtime.store.status import FINAL_STATUSES
from runtime.store.steps import StepKind
from runtime.worker.model_proxy import REFUSED_LINE

from .settings import Settings
from .verdicts import (
    NOT_EXERCISED,
    PASSED,
    Checked,
    call_lines,
    k1,
    k2,
    k3,
    k4,
    show,
)

PROMPT = "Create a file named hello.txt that holds the word hello. Then stop."
BUDGET = 300_000
DEADLINE_IN = 600.0


async def final_by(engine: AsyncEngine, job_id: Any, until: float) -> datetime | None:
    """The database clock when the job is first read final, or None by `until`."""
    async with engine.connect() as conn:
        while time.monotonic() < until:
            job, _ = await read(engine, job_id)
            if job.status in FINAL_STATUSES:
                now = await database_now(conn)
                await conn.rollback()
                return now
            await asyncio.sleep(POLL)
    return None


def run_job(workers: Workers, chosen: Settings) -> Checked:
    async def body(engine: AsyncEngine, docker: Docker) -> Checked:
        job = await submit(engine, PROMPT, chosen.model, BUDGET, DEADLINE_IN)
        try:
            until = time.monotonic() + DEADLINE_IN + POLL_PAST
            seen = Watch(until)
            watching = asyncio.ensure_future(watch(docker, engine, job.id, seen))
            final_at = await final_by(engine, job.id, until)
            await watching
            if chosen.provider == "fake":
                ran = await finish(workers, engine, job.id)
            else:
                ran = Run(*(await read(engine, job.id)), [])
            return Checked(ran, seen, final_at)
        finally:
            await cancel_and_clear(engine, job.id)

    return on_workers(workers, body)


def test_one_claude_code_job_through_its_workers_proxy(
    workers: Workers, check_settings: Settings
) -> None:
    checked = run_job(workers, check_settings)
    job = checked.run.job
    requests = checked.run.of(StepKind.MODEL_REQUEST)
    responses = [step.payload for step in checked.run.of(StepKind.MODEL_RESPONSE)]
    refused = [
        line
        for line in workers.log()
        if line.get("message") == REFUSED_LINE and line.get("job_id") == str(job.id)
    ]
    fake_sum = None
    if check_settings.provider == "fake":
        fake_sum = sum(tokens(entry) for entry in checked.run.answered)

    show(
        f"provider {check_settings.provider} model {check_settings.model}"
        f" budget {BUDGET} deadline {DEADLINE_IN:g} s"
    )
    for line in call_lines(requests, responses, fake=check_settings.provider == "fake"):
        show(line)
    verdicts = {
        "K1": k1(job, responses, refused),
        "K2": k2(job, requests, responses, fake_sum),
        "K3": k3(job, checked),
    }
    for name, verdict in verdicts.items():
        show(f"{name} {verdict}")
    for line in k4(checked, refused):
        show(line)

    # Only K2 can lack cache coverage, and the fake must exercise it.
    failed = {
        name: said
        for name, said in verdicts.items()
        if said != PASSED
        and not (name == "K2" and said == NOT_EXERCISED and check_settings.provider == "claude")
    }
    assert failed == {}
