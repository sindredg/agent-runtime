"""The pass lines of the kill and stale-container runs, as functions of what a run read back.

Each returns the problems it found, one sentence each, and an empty list
for a pass. They read only data, so `tests/unit/test_claude_code_kills.py`
shows each check failing on a run that breaks it.
"""

import hashlib
import itertools
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from runtime.store.jobs import Job
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind

# The files each scenario writes, by path. The listing leaves out `.home`
# and `.runtime`, which hold the session and the prompt, and `.evidence`,
# where the stale-container run keeps its calls' statuses.
APP = {
    "app/src/hello.py": b'def hello():\n    return "hello"\n',
    "README.md": b"# App\n\nSays hello.\n",
}
KILLS_FILES = {
    **APP,
    "app/tests/test_hello.py": b'from hello import hello\n\nassert hello() == "hello"\n',
}
STALE_FILES = dict(APP)
# The status a refused call of an ended claim gets, and what a live claim's call gets.
REFUSED = 401
ANSWERED = 200


def scripted(files: dict[str, bytes]) -> dict[str, str]:
    """The listing the scenario must end with: each path and its SHA-256."""
    return {path: hashlib.sha256(content).hexdigest() for path, content in files.items()}


def manifest(text: str) -> dict[str, str]:
    """`sha256sum`'s lines for the files under `.`: path -> hex digest."""
    found = {}
    for line in text.splitlines():
        digest, _, path = line.partition("  ./")
        if len(digest) == 64 and path:
            found[path] = digest
    return found


def _texts(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_texts(item) for item in value)
    if isinstance(value, dict):
        return _texts(value.get("text", ""))
    return ""


def tool_results(log: list[dict[str, Any]]) -> dict[str, str]:
    """The text of each tool result the coding agent sent, by its call's id.

    Read from every request of the agent's sessions in arrival order, so a
    result sent again after a takeover replaces the earlier one.
    """
    found: dict[str, str] = {}
    for entry in sorted(log, key=lambda each: each["seq"]):
        body = entry.get("body")
        if entry.get("session_id") is None or not isinstance(body, dict):
            continue
        for message in body.get("messages", []):
            content = message.get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    found[block["tool_use_id"]] = _texts(block.get("content"))
    return found


def served_turns(log: list[dict[str, Any]], scenario: str) -> list[int]:
    """The turns the fake served for `scenario`, in arrival order."""
    return [
        entry["turn"]
        for entry in sorted(log, key=lambda each: each["seq"])
        if entry.get("status") == ANSWERED
        and entry.get("scenario") == scenario
        and entry.get("session_id") is not None
        and "turn" in entry
    ]


def started(steps: list[Step]) -> list[Step]:
    return [step for step in steps if step.kind is StepKind.CONTAINER_STARTED]


# Kill times are drawn from this part of the shortest measured build, so a
# build a little faster, and the kill's own latency, still land inside it.
SPAN_PART = 0.8
# A shorter build leaves too little time for a kill at a random time to land
# before its end. Each step of the scenario waits 1.5 s to stay above it.
SPAN_FLOOR = 5.0


def kill_window(spans: list[float]) -> float:
    """The seconds after the claim that kill times are drawn from.

    Raises AssertionError when the shortest build is under SPAN_FLOOR: its
    kills would miss instead of the test failing loudly.
    """
    shortest = min(spans)
    assert shortest >= SPAN_FLOOR, (
        f"the shortest uninterrupted build took {shortest:.1f} s, under the floor of"
        f" {SPAN_FLOOR:.0f} s: kills at random times would land after its end"
    )
    return SPAN_PART * shortest


def kill_problems(
    job: Job, steps: list[Step], listed: dict[str, str], turns: list[int]
) -> list[str]:
    """The kill checks for one build: the five of its pass line."""
    problems = []
    if job.status is not JobStatus.SUCCEEDED:
        problems.append(f"1: the job ended {job.status.value}: {job.error}")
    if job.takeovers < 1:
        problems.append("2: the job was never taken over: the kill came after its end")
    if listed != scripted(KILLS_FILES):
        problems.append(f"3: the workspace listing is {sorted(listed)}, not the scripted one")
    sessions = [step.payload["session_id"] for step in started(steps)]
    if not sessions or any(session != sessions[0] for session in sessions):
        problems.append(f"4: the starts carry the session ids {sessions}")
    if any(later < earlier for earlier, later in itertools.pairwise(turns)):
        problems.append(f"5: the served turns went back: {turns}")
    return problems


@dataclass(frozen=True)
class Call:
    """One call a container made with its own token, as the caller wrote it down."""

    host: str
    kind: str
    status: int
    sent: float
    answered: float


def calls(text: str) -> list[Call]:
    """The lines `evidence <host>.<model|tool> <status> <sent> <answered>`."""
    found = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 5 or parts[0] != "evidence":
            continue
        host, _, kind = parts[1].rpartition(".")
        try:
            found.append(Call(host, kind, int(parts[2]), float(parts[3]), float(parts[4])))
        except ValueError:
            continue
    return found


def _at(entry: dict[str, Any]) -> float:
    """When a fake received a request: the provider's `received_at`, the forge's `at`."""
    if "received_at" in entry:
        return datetime.fromisoformat(entry["received_at"]).timestamp()
    return float(entry["at"])


@dataclass(frozen=True)
class Stale:
    """What one stale-container run read back."""

    job: Job
    steps: list[Step]
    # The paused worker's claim, and its container's hostname.
    old_epoch: int
    old_host: str
    # The paused worker's addresses, and when it was paused (time.time()).
    old_addresses: set[str]
    paused_at: float
    calls: list[Call]
    provider_log: list[dict[str, Any]]
    forge_log: list[dict[str, Any]]
    listed: dict[str, str]


def stale_problems(run: Stale) -> list[str]:
    """The stale checks for one run: the four of its pass line."""
    problems = []
    later = [s for s in started(run.steps) if s.payload["epoch"] > run.old_epoch]
    took_over: float | None = None
    if run.job.lease_epoch <= run.old_epoch or not later:
        problems.append(f"1: no takeover: lease epoch {run.job.lease_epoch}, starts {len(later)}")
    else:
        took_over = later[0].created_at.timestamp()
    stale = [call for call in run.calls if call.host == run.old_host]
    control = [call for call in run.calls if call.host != run.old_host]
    for kind in ("model", "tool"):
        mine = [call for call in stale if call.kind == kind]
        if not mine:
            problems.append(f"2: the stale container wrote no {kind} call")
        for call in mine:
            if took_over is not None and call.sent < took_over:
                problems.append(f"2: the stale {kind} call was sent before the takeover")
            if call.status != REFUSED:
                problems.append(f"2: the stale {kind} call got {call.status}, not {REFUSED}")
        if not any(c.kind == kind and c.status == ANSWERED for c in control):
            problems.append(f"2: no {kind} call of the live claim got {ANSWERED}: no control")
    if not run.old_addresses:
        # Without them no request could be matched: the check would pass on nothing.
        problems.append("3: no address for the paused worker")
    for name, log in (("provider", run.provider_log), ("forge", run.forge_log)):
        seen = [
            entry
            for entry in log
            if entry.get("client") in run.old_addresses and _at(entry) >= run.paused_at
        ]
        if seen:
            problems.append(f"3: the fake {name} got {len(seen)} requests from the old worker")
    if run.job.status is not JobStatus.SUCCEEDED:
        problems.append(f"4: the job ended {run.job.status.value}: {run.job.error}")
    if run.listed != scripted(STALE_FILES):
        problems.append(f"4: the workspace listing is {sorted(run.listed)}, not the scripted one")
    return problems
