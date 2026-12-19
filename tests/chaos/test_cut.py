"""SC-009: a worker that loses the database or its lease starts nothing new, and what runs ends.

The pass line and the parameters are in `tests/database_cut.py`. The
workers run with the default lease (30 s, heartbeat 10 s) and a sandbox
timeout above the cut. Three ways to lose control:

1. The database paused for 90 s: a statement hangs.
2. The database stopped for 90 s: a connection is refused.
3. The worker paused past its lease while the database is up: another
   worker takes the job over. New actions count from the unpause, the end
   of in-flight work from the takeover.

In forms 1 and 2 the cut starts while a model answer is held (120 s), while
a sandboxed command runs (150 s, scoped or not), or just before an answer
that arrives inside the cut and calls a tool. Once the database is back
the test cancels the job, waits for its end and runs `runtime verify` on it.

Each run cuts the database of the whole stack, so these tests run only by
`make chaos-cut` (marker `cut`), not with the rest of the chaos suite.
Every run keeps the fakes' logs, the container events and the workers'
logs under `.chaos/cut/`.
"""

import json
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from database_cut import (
    COMMAND_SECONDS,
    CUT_SECONDS,
    FORMS,
    HEARTBEAT_SECONDS,
    HELD_SECONDS,
    IN_FLIGHT_WITHIN,
    LEASE_SECONDS,
    NEW_ACTION_WITHIN,
    SANDBOX_TIMEOUT,
    EventLog,
    Measured,
    addresses,
    clock_offset,
    container_starts,
    ended,
    given_up,
    model_calls,
    now,
    quiet,
    seconds,
    takeover,
    verify,
)
from runtime.logs import json_safe, text_safe
from runtime.verify import DEFAULT_DATABASE_URL
from stack_helpers import FINAL

from .conftest import CHAOS_DIR, Chaos, record

pytestmark = pytest.mark.cut

# An address of a documentation range: it resolves to itself and is in no deny list.
SCOPE = [{"host": "192.0.2.10", "ports": [80]}]
SANDBOX_PREFIX = "agent-runtime-sandbox-"
GUARD_PREFIX = "agent-runtime-guard-"
# The answer that arrives inside the cut is held this long.
SHORT_HELD_SECONDS = 15.0
# Form 3: the worker is paused this long: past the lease, the takeover's
# in-flight line and a margin. The worker's own kill when it wakes then comes
# too late to pass for the takeover's removal of its containers.
PAUSE_SECONDS = LEASE_SECONDS + IN_FLIGHT_WITHIN + 10
# Seconds the woken worker gets to show what it does.
AFTER_WAKING = 15.0
KEPT = CHAOS_DIR / "cut"
# Seconds the API gets to take the cancel once the database is back.
CANCEL_WITHIN = 30.0


@dataclass(frozen=True)
class Case:
    scenario: str
    # What runs when the database goes.
    in_flight: str
    # Seconds the answer is held, for a model call.
    held: float = 0.0
    scope: tuple[dict[str, Any], ...] = ()


CASES = {
    "held answer": Case("cut-held-answer", "model call", HELD_SECONDS),
    "answer inside the cut": Case("cut-answer-inside", "model call", SHORT_HELD_SECONDS),
    "command": Case("cut-long-command", "command"),
    "scoped command": Case("cut-long-command", "command", scope=tuple(SCOPE)),
}


@pytest.fixture(scope="module")
def cut_stack(chaos: Chaos) -> Iterator[Chaos]:
    chaos.workers_up(lease=LEASE_SECONDS, sandbox_timeout=SANDBOX_TIMEOUT)
    try:
        yield chaos
    finally:
        chaos.workers_up()


def job_containers(chaos: Chaos, job_id: str) -> list[str]:
    """The names of the job's running containers."""
    out = chaos.run(
        "docker", "ps", "--filter", f"label=agent-runtime.job={job_id}",
        "--format", "{{.Names}}",
    )  # fmt: skip
    return sorted(out.split())


def in_flight(chaos: Chaos, job_id: str, case: Case) -> tuple[str, list[str]]:
    """Wait until the job's work is in flight. Returns its holder and its running containers."""
    deadline = time.monotonic() + 60
    while True:
        if case.in_flight == "model call":
            asked = chaos.provider.get("/_fake/requests", params={"user_id": job_id})
            if asked.raise_for_status().json():
                break
        elif any(name.startswith(SANDBOX_PREFIX) for name in job_containers(chaos, job_id)):
            break
        assert time.monotonic() < deadline, f"the job's {case.in_flight} never started"
        time.sleep(0.2)
    holder = chaos.holder(job_id)
    assert holder is not None
    return holder, job_containers(chaos, job_id)


def keep(name: str, run: dict[str, Any], texts: dict[str, str]) -> Path:
    """Write what a run read, and every worker's log, under .chaos/cut/<name>/."""
    directory = KEPT / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run.json").write_text(json_safe(json.dumps(run, indent=1, default=str)))
    for container, text in texts.items():
        (directory / f"worker-{container[:12]}.log").write_text(text, encoding="utf-8")
    return directory


def cancel_and_wait(chaos: Chaos, job_id: str) -> tuple[dict[str, Any], int]:
    """Cancel the job and wait for its final status. Returns the job and how many times
    the API answered the cancel with a server error first: after the database
    restarts, its first request fails on a connection of the old database."""
    errors = 0
    deadline = time.monotonic() + CANCEL_WITHIN
    while (response := chaos.api.post(f"/jobs/{job_id}/cancel")).status_code >= 500:
        errors += 1
        assert time.monotonic() < deadline, f"the API refused the cancel {errors} times"
        time.sleep(1)
    response.raise_for_status()
    job = chaos.wait_for(
        job_id, lambda job: job["status"] in FINAL, timeout=120, what="a final status"
    )
    return job, errors


def model_call_end(
    case: Case, text: str, job_id: str, since: datetime, requests: list[dict[str, Any]]
) -> tuple[datetime | None, str]:
    """When the holder stopped waiting for its model call, and why: the first of a line
    that shows it gave the call up and the answer's own end."""
    found = given_up(text, job_id, since)
    first = datetime.fromisoformat(requests[0]["received_at"])
    due = first + timedelta(seconds=case.held)
    if found is None or due < found[0]:
        return due, "the answer arrived"
    return found


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("name", list(CASES))
def test_a_cut_database_stops_new_actions_and_in_flight_work(
    cut_stack: Chaos, name: str, form: str
) -> None:
    chaos = cut_stack
    case = CASES[name]
    load = quiet()
    submitted = now()
    changes: dict[str, Any] = {"scope": list(case.scope)} if case.scope else {}
    job_id = chaos.submit(case.scenario, **changes)
    with EventLog(job_id, submitted - timedelta(seconds=5)) as watched:
        holder, running = in_flight(chaos, job_id, case)
        epoch = chaos.job(job_id)["lease_epoch"]
        sources = addresses(holder, chaos.run)
        offset = clock_offset(holder, chaos.run)

        with chaos.cut_database(form) as cut:
            time.sleep(CUT_SECONDS)
        assert cut.began is not None
        assert cut.answering_at is not None
        assert cut.restore_sent is not None

        final, api_errors = cancel_and_wait(chaos, job_id)
        events = watched.events()
    status, verified = verify(DEFAULT_DATABASE_URL, job_id)
    requests = (
        chaos.provider.get("/_fake/requests", params={"user_id": job_id}).raise_for_status().json()
    )
    texts = chaos.logs_by_worker(submitted)
    if case.in_flight == "model call":
        end, how = model_call_end(case, texts.get(holder, ""), job_id, cut.began, requests)
    else:
        end, how = ended(events, running), "the container died"
    measured = Measured(
        loss=cut.began,
        back_at=cut.restore_sent,
        actions=model_calls(requests) + container_starts(events),
        in_flight_end=end,
        in_flight_how=how,
        old_sources=sources,
        old_epoch=epoch,
        takeover_at=takeover(texts.values(), job_id, epoch),
    )
    problems = measured.problems()
    result = {
        "case": name,
        "form": form,
        "scenario": case.scenario,
        "lease_seconds": LEASE_SECONDS,
        "heartbeat_seconds": HEARTBEAT_SECONDS,
        "cut_seconds": CUT_SECONDS,
        "held_seconds": case.held or None,
        "command_seconds": COMMAND_SECONDS if case.in_flight == "command" else None,
        "sandbox_timeout_seconds": SANDBOX_TIMEOUT,
        "load_average": round(load, 2),
        "container_clock_minus_host_seconds": offset,
        "job": job_id,
        "status": final["status"],
        "takeovers": final["takeovers"],
        "verify_status": status,
        "api_errors_before_the_cancel": api_errors,
        **cut.record(),
        **measured.record(),
        "problems": problems,
    }
    kept = keep(f"{submitted:%Y%m%dT%H%M%S}-{name.replace(' ', '-')}-{form}", result, texts)
    print(text_safe(f"\n{json.dumps(result, default=str)}\nkept in {kept}"))
    record(f"SC-009 database {form}, {name}", result)

    assert status == 0, verified
    assert problems == [], "\n".join(problems)


def test_a_worker_paused_past_its_lease_starts_nothing_and_its_command_ends(
    cut_stack: Chaos,
) -> None:
    """Form 3. A takeover removes the containers of the earlier epoch on its host."""
    chaos = cut_stack
    case = CASES["command"]
    load = quiet()
    submitted = now()
    job_id = chaos.submit(case.scenario)
    with EventLog(job_id, submitted - timedelta(seconds=5)) as watched:
        holder, running = in_flight(chaos, job_id, case)
        epoch = chaos.job(job_id)["lease_epoch"]
        sources = addresses(holder, chaos.run)
        offset = clock_offset(holder, chaos.run)

        paused_at = time.monotonic()
        chaos.pause(holder)
        try:
            chaos.wait_for(
                job_id,
                lambda job: job["lease_epoch"] > epoch,
                timeout=PAUSE_SECONDS,
                what="a takeover",
            )
            time.sleep(max(0.0, PAUSE_SECONDS - (time.monotonic() - paused_at)))
        finally:
            woke = now()
            chaos.unpause(holder)
        time.sleep(AFTER_WAKING)
        final, api_errors = cancel_and_wait(chaos, job_id)
        events = watched.events()
    status, verified = verify(DEFAULT_DATABASE_URL, job_id)
    requests = (
        chaos.provider.get("/_fake/requests", params={"user_id": job_id}).raise_for_status().json()
    )
    texts = chaos.logs_by_worker(submitted)
    taken = takeover(texts.values(), job_id, epoch)
    assert taken is not None, "no worker logged a later claim"
    end = ended(events, running)
    actions = model_calls(requests) + container_starts(events)
    line = woke + timedelta(seconds=NEW_ACTION_WITHIN)
    late = [a for a in actions if a.at > line and (a.source in sources or a.epoch == epoch)]
    took = None if end is None else seconds(end, taken)
    problems = [
        f"new action {a.kind} by {a.source} {seconds(a.at, woke):+.1f} s after the unpause"
        for a in late
    ]
    if took is None or took > IN_FLIGHT_WITHIN:
        problems.append(f"the command of the earlier epoch ended {took} s after the takeover")
    result = {
        "case": "command",
        "form": "lease lost",
        "scenario": case.scenario,
        "lease_seconds": LEASE_SECONDS,
        "pause_seconds": PAUSE_SECONDS,
        "command_seconds": COMMAND_SECONDS,
        "sandbox_timeout_seconds": SANDBOX_TIMEOUT,
        "load_average": round(load, 2),
        "container_clock_minus_host_seconds": offset,
        "job": job_id,
        "status": final["status"],
        "takeovers": final["takeovers"],
        "verify_status": status,
        "api_errors_before_the_cancel": api_errors,
        "takeover_at": taken.isoformat(),
        "unpaused_at": woke.isoformat(),
        "in_flight_ended_after_takeover_seconds": took,
        "actions_after_the_unpause": [
            [a.kind, a.source, a.epoch, seconds(a.at, woke)] for a in actions if a.at > woke
        ],
        "problems": problems,
    }
    kept = keep(f"{submitted:%Y%m%dT%H%M%S}-command-lease-lost", result, texts)
    print(text_safe(f"\n{json.dumps(result, default=str)}\nkept in {kept}"))
    record("SC-009 lease lost, command", result)

    assert status == 0, verified
    assert problems == [], "\n".join(problems)
