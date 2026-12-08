"""One `claude_code` job through a worker of its own and its model proxy (issue 424).

On the Claude API this is the keyed check; on the fake provider it is its
rehearsal, with the scenario `claude-code-hello`. The job asks for hello.txt.
The test prints one line per call and a verdict per pass line, then what it
recorded. It prints no body, no header and no key.

- K1: at least one call was answered, every answer is a 200 from the job's
  model, and the worker logged no refusal for the job.
- K2: each answer's tokens, recomputed from its stored usage, equal its
  step's; their sum equals `tokens_used`, within the budget; no call was cut.
  On the fake, the sum also equals what the fake answered. With no cache
  tokens anywhere, K2 is not exercised: a failure on the fake.
- K3: the job is final by its deadline, and its container and guard were
  listed, then gone within 5 s of its end. A job that reaches its deadline
  gets the runtime's 5 s to end, as in the limits test.

The verdicts and the printed lines are in `verdicts.py`. K4 prints counts and
the runner's fixed labels only: the job's error is shown as its length.
"""

import asyncio
import time
from collections import Counter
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
from runtime.store.steps import Step, StepKind
from runtime.worker.model_proxy import REFUSED_LINE

from .settings import Settings
from .verdicts import (
    COUNTS,
    NOT_EXERCISED,
    PASSED,
    Checked,
    ended_shown,
    error_shown,
    k1,
    k2,
    k3,
    show,
)

PROMPT = "Create a file named hello.txt that holds the word hello. Then stop."
BUDGET = 300_000
DEADLINE_IN = 600.0


def hello_written(steps: list[Step]) -> str:
    """Whether the job's answers wrote hello.txt with the word hello, read from their
    tool calls: the worker removes the workspace once the job is final. No text is shown.

    "yes": a Write of hello.txt that holds hello. "other tool": a call names hello.txt
    otherwise. "no": neither.
    """
    calls = [
        block
        for step in steps
        if step.kind is StepKind.MODEL_RESPONSE
        for block in step.payload.get("content") or []
        if isinstance(block, dict) and block.get("type") == "tool_use"
    ]
    for call in calls:
        given = call.get("input")
        if not isinstance(given, dict):
            continue
        path, text = given.get("file_path"), given.get("content")
        if (
            call.get("name") == "Write"
            and isinstance(path, str)
            and path.endswith("/hello.txt")
            and isinstance(text, str)
            and text.strip() == "hello"
        ):
            return "yes"
    if any("hello.txt" in str(call.get("input")) for call in calls):
        return "other tool"
    return "no"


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


def most_in_flight(steps: list[Step]) -> int:
    answered = {
        step.payload.get("request")
        for step in steps
        if step.kind is StepKind.MODEL_RESPONSE and isinstance(step.payload.get("request"), int)
    }
    open_calls, most = 0, 0
    for step in sorted(steps, key=lambda each: each.seq):
        if step.kind is StepKind.MODEL_REQUEST:
            open_calls += 1
        elif step.kind is StepKind.MODEL_RESPONSE and step.payload.get("request") in answered:
            open_calls -= 1
        most = max(most, open_calls)
    return most


def other_calls(requests: list[Step]) -> int:
    """Calls that differ from the main loop's: another `max_tokens` asked than the
    first call's, or a body smaller than the call's before. The loop's body grows."""
    if not requests:
        return 0
    first = requests[0].payload.get("max_tokens_asked")
    differ = 0
    for before, call in zip([None, *requests], requests, strict=False):
        smaller = before is not None and call.payload.get("body_bytes", 0) < before.payload.get(
            "body_bytes", 0
        )
        differ += call.payload.get("max_tokens_asked") != first or smaller
    return differ


def test_one_claude_code_job_through_its_workers_proxy(
    workers: Workers, check_settings: Settings
) -> None:
    checked = run_job(workers, check_settings)
    job, steps = checked.run.job, checked.run.steps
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
    for request in requests:
        number = request.payload.get("request")
        answers = [each for each in responses if each.get("request") == request.seq]
        if not answers:
            show(f"call {number} seq {request.seq}: no answer recorded")
        for answer in answers:
            usage = answer.get("usage") or {}
            counts = " ".join(f"{name} {usage.get(name)}" for name in COUNTS)
            show(
                f"call {number} seq {request.seq} status {answer.get('status')} {counts}"
                f" cut {answer.get('cut')}"
            )
    verdicts = {
        "K1": k1(job, responses, refused),
        "K2": k2(job, responses, fake_sum),
        "K3": k3(job, checked),
    }
    for name, verdict in verdicts.items():
        show(f"{name} {verdict}")
    ended = next(iter(checked.run.of(StepKind.CONTAINER_ENDED)), None)
    kinds = Counter(f"{line.get('status')} {line.get('error_type')}" for line in refused)
    first = requests[0].payload.get("input_bound") if requests else None
    show(f"K4 status {job.status.value} error {error_shown(job.error)}")
    if checked.final_at is not None:
        early = (job.deadline - checked.final_at).total_seconds()
        side = "before" if early >= 0 else "after"
        show(f"K4 final {abs(early):.1f} s {side} the deadline")
    show(f"K4 container_ended {ended_shown(ended.payload if ended else None)}")
    show(f"K4 hello.txt written with hello: {hello_written(steps)}")
    show(f"K4 calls {len(requests)} most in flight {most_in_flight(steps)}")
    show(f"K4 first input_bound {first} tokens_used {job.tokens_used}")
    show(f"K4 refusals {dict(sorted(kinds.items()))}")
    show(f"K4 calls that differ from the main loop's {other_calls(requests)}")

    # NOT EXERCISED passes on the Claude API only: the fake's scenario reports cache tokens.
    allowed = {PASSED, NOT_EXERCISED} if check_settings.provider == "claude" else {PASSED}
    failed = {name: said for name, said in verdicts.items() if said not in allowed}
    assert failed == {}
