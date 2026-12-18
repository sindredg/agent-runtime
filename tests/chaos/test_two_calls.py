"""G1 and G2 for a job whose first response asks for two tool calls.

The scenario `ci-triage-two-calls` asks for `read_file` and then
`create_issue` in one response. A worker that stops between the two calls
leaves the first answered and the second not started. The worker that takes
the job over runs the second call, and never the first one again.

Each run is checked call by call first (`calls.problems`), then by the G1
and G2 lines of test_kills.py. Random kills take their times from a seed:
CHAOS_RUNS and CHAOS_SEED set the number of runs and the seed. A random
kill seldom lands in the few milliseconds between the two calls; the
failpoint tests stop a worker there.
"""

import os
import random
import time
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

import pytest

from runtime.logs import text_safe
from stack_helpers import FIRED, docker

from .calls import Call, calls, problems, taken_over_between_calls
from .conftest import FAILPOINT_LEASE, SHORT_LEASE, WORKERS, Chaos, failpoint_missed, record
from .test_kills import verdict

RUNS = int(os.environ.get("CHAOS_RUNS", "20"))
SEED = os.environ.get("CHAOS_SEED", "20261218")
SCENARIO = "ci-triage-two-calls"
# Two answers, each 0.5 s late: about 1.1 s when nobody interrupts the job. A
# kill time is drawn from a little more than that, so some kills land after the end.
KILL_WINDOW = 1.4

# The first call: its intent and its result at the first claim's epoch, and no other.
FIRST = Call("read_file", intents=(1,), results=(1,))
# Where the worker stops, by tool and failpoint, and what the log then holds for the second call.
STOPS = {
    # Between the calls: the second has not started, and the next worker runs it.
    ("read_file", "after_tool_result"): Call("create_issue", intents=(2,), results=(2,)),
    # The check finds nothing: the call runs again, one issue.
    ("create_issue", "after_tool_intent"): Call("create_issue", intents=(1, 2), results=(2,)),
    # The check finds the issue: the result is recovered, the tool does not run again.
    ("create_issue", "after_tool_ran"): Call(
        "create_issue", intents=(1,), results=(2,), recovered=True
    ),
    # Both calls have their result: the next worker only asks the model.
    ("create_issue", "after_tool_result"): Call("create_issue", intents=(1,), results=(1,)),
}


@pytest.fixture(scope="module")
def two_calls_uninterrupted(chaos: Chaos) -> list[dict[str, Any]]:
    """The last conversation of a job of this scenario when nobody interrupts it."""
    run = chaos.finish(chaos.submit(SCENARIO))
    assert run.job["status"] == "succeeded", run.summary()
    assert run.job["takeovers"] == 0
    assert problems(run.steps, [FIRST, Call("create_issue", intents=(1,), results=(1,))]) == []
    assert [len(ids) for ids in run.issues.values()] == [1]
    return run.last_conversation


def test_jobs_with_two_calls_in_one_response_survive_a_kill_at_a_random_time(
    chaos: Chaos, two_calls_uninterrupted: list[dict[str, Any]]
) -> None:
    chaos.workers_up()
    failures: list[str] = []
    # A run can have several problems; a failed run is counted once.
    failed_runs = 0
    killed_mid_job = takeovers = approvals = between = 0
    print(f"\n{RUNS} runs, seed {SEED}, {WORKERS} workers, lease {SHORT_LEASE:g} s, {SCENARIO}")
    for index in range(RUNS):
        # Each run has its own generator, so run N can be repeated on its own.
        kill_after = random.Random(f"{SEED}:{index}").uniform(0, KILL_WINDOW)  # noqa: S311
        job_id = chaos.submit(SCENARIO)
        time.sleep(kill_after)
        victim = chaos.holder(job_id)
        note = f"kill at {kill_after:.2f}s"
        if victim is None:
            note += " (no holder: before the claim or after the end)"
        else:
            docker("docker", "kill", victim)
            killed_mid_job += 1
            docker("docker", "start", victim)
        run = chaos.finish(job_id, note=note)
        chaos.start_stopped_workers()
        takeovers += run.job["takeovers"]
        approvals += sum(run.approvals.values())
        between += taken_over_between_calls(run.steps)
        # Call by call first: a call run twice is named before what follows from it.
        found = problems(run.steps) + verdict(run, two_calls_uninterrupted)
        print(f"{index:>3} {'FAIL' if found else 'ok  '} {run.summary()}")
        failed_runs += bool(found)
        failures += [
            text_safe(f"run {index} (seed {SEED}:{index}): {p} :: {run.summary()}") for p in found
        ]

    record(
        "G1+G2 two calls random kills",
        {
            "runs": RUNS,
            "seed": SEED,
            "scenario": SCENARIO,
            "lease_seconds": SHORT_LEASE,
            "kills_sent_to_the_holder": killed_mid_job,
            "takeovers": takeovers,
            "taken_over_between_the_calls": between,
            "approvals": approvals,
            "failed_runs": failed_runs,
        },
    )
    assert not failures, "\n".join(failures)
    # A run of kills that never hit a job proves nothing.
    assert killed_mid_job >= RUNS // 2
    assert takeovers >= RUNS // 4


@pytest.mark.parametrize(("tool", "failpoint"), list(STOPS))
def test_a_job_with_two_calls_in_one_response_survives_its_worker_stopping_at_the_failpoint(
    chaos: Chaos, two_calls_uninterrupted: list[dict[str, Any]], tool: str, failpoint: str
) -> None:
    chaos.workers_up(lease=FAILPOINT_LEASE, failpoint=failpoint, failpoint_tool=tool)
    started = datetime.now(UTC)
    try:
        run = chaos.finish(chaos.submit(SCENARIO), note=f"failpoint {tool} {failpoint}")
        logs = chaos.worker_logs(started)
    finally:
        chaos.workers_up()
    print(f"\n{run.summary()}")
    # Before the checks: a failed run is recorded too, with its verdict.
    record(
        f"G1+G2 two calls failpoint {tool} {failpoint}",
        {
            "runs": 1,
            "scenario": SCENARIO,
            "lease_seconds": FAILPOINT_LEASE,
            "takeovers": run.job["takeovers"],
            "issues": sum(len(ids) for ids in run.issues.values()),
            "approvals": sum(run.approvals.values()),
            "calls": {call_id: asdict(call) for call_id, call in calls(run.steps).items()},
        },
    )

    # The failpoint was reached, once: the worker that takes over passes it.
    fired = logs.count(FIRED)
    assert fired == 1, failpoint_missed(fired, run.job, logs)
    assert run.job["takeovers"] == 1
    # Call by call, before `verdict`: a call run twice is named here.
    assert problems(run.steps, [FIRST, STOPS[tool, failpoint]]) == []
    assert verdict(run, two_calls_uninterrupted) == []
    assert run.approvals == {}
    assert [len(ids) for ids in run.issues.values()] == [1]
