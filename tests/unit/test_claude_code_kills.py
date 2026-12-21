"""The judges of the kill and stale-container runs: each check fails on a run that breaks it.

No Docker and no database: the runs are made up here.
"""

import dataclasses
import hashlib
import json
import re
import subprocess
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import claude_code_kills.logs as logs
import claude_code_workers
from claude_code_kills.judge import (
    KILLS_FILES,
    SPAN_FLOOR,
    STALE_FILES,
    Call,
    Stale,
    calls,
    kill_problems,
    kill_window,
    manifest,
    scripted,
    served_turns,
    stale_problems,
    tool_results,
)
from runtime.store.jobs import Job
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind

JOB = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947906")
T0 = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
SESSION = "11111111-2222-4333-8444-555555555555"
SCENARIOS = (
    Path(__file__).resolve().parents[2] / "services/fake_provider/src/fake_provider/scenarios"
)


def a_job(**changes: Any) -> Job:
    job = Job(
        id=JOB,
        status=JobStatus.SUCCEEDED,
        spec={"prompt": "Build it."},
        token_budget=1000,
        tokens_used=0,
        deadline=T0 + timedelta(hours=1),
        not_before=None,
        lease_owner=None,
        lease_expires_at=None,
        lease_epoch=2,
        takeovers=1,
        cancel_requested=False,
        error=None,
        created_at=T0,
    )
    return dataclasses.replace(job, **changes)


def start(seq: int, epoch: int, session: str = SESSION, at: float = 0) -> Step:
    payload = {"container": "c", "epoch": epoch, "session_id": session, "resume": seq > 1}
    return Step(JOB, seq, StepKind.CONTAINER_STARTED, payload, epoch, T0 + timedelta(seconds=at))


# The kill checks


def test_a_listing_reads_sha256sums_lines() -> None:
    text = "".join(
        f"{hashlib.sha256(content).hexdigest()}  ./{path}\n"
        for path, content in KILLS_FILES.items()
    )
    assert manifest(text + "exit=0\n") == scripted(KILLS_FILES)


def test_a_build_that_keeps_its_session_and_turns_passes() -> None:
    steps = [start(1, 1), start(5, 2)]
    assert kill_problems(a_job(), steps, scripted(KILLS_FILES), [0, 1, 2, 2, 3]) == []


@pytest.mark.parametrize(
    ("job", "listed", "sessions", "turns", "check"),
    [
        (a_job(status=JobStatus.FAILED), None, None, None, "1:"),
        (a_job(takeovers=0), None, None, None, "2:"),
        (None, {"README.md": "0" * 64}, None, None, "3:"),
        (None, None, [SESSION, str(uuid.uuid4())], None, "4:"),
        (None, None, None, [0, 1, 2, 0, 1], "5:"),
    ],
)
def test_each_check_of_a_build_fails_on_its_own(
    job: Job | None,
    listed: dict[str, str] | None,
    sessions: list[str] | None,
    turns: list[int] | None,
    check: str,
) -> None:
    steps = [start(n + 1, n + 1, s) for n, s in enumerate(sessions or [SESSION, SESSION])]
    problems = kill_problems(
        job or a_job(),
        steps,
        scripted(KILLS_FILES) if listed is None else listed,
        [0, 1, 2] if turns is None else turns,
    )
    assert [p[:2] for p in problems] == [check]


def entry(seq: int, turn: int, **more: Any) -> dict[str, Any]:
    return {"seq": seq, "status": 200, "scenario": "s", "turn": turn, "session_id": SESSION} | more


def test_served_turns_are_the_agents_answered_calls_in_arrival_order() -> None:
    log = [
        entry(3, 2),
        entry(1, 0),
        entry(2, 1, status=503),
        entry(4, 0, session_id=None),
        entry(5, 1, scenario="other"),
        entry(6, 2),
    ]
    assert served_turns(log, "s") == [0, 2, 2]


def test_a_tool_result_sent_again_replaces_the_earlier_one() -> None:
    def sent(seq: int, text: str) -> dict[str, Any]:
        result = {"type": "tool_result", "tool_use_id": "t1", "content": [{"text": text}]}
        return entry(seq, 1, body={"messages": [{"role": "user", "content": [result]}]})

    assert tool_results([sent(2, "second"), sent(1, "first")]) == {"t1": "second"}


@pytest.mark.parametrize(("name", "files"), [("kills", KILLS_FILES), ("stale", STALE_FILES)])
def test_each_scenario_writes_the_files_its_judge_expects(
    name: str, files: dict[str, bytes]
) -> None:
    """Every path the judge expects is written by the scenario's own commands, with its content."""
    scenario = json.loads((SCENARIOS / f"claude-code-{name}.json").read_text())
    commands = " ".join(
        block["input"]["command"]
        for turn in scenario["turns"]
        for block in turn["content"]
        if block["type"] == "tool_use"
    )
    for path, content in files.items():
        written = re.findall(rf"printf '([^']*)' > {re.escape(path)}(?![\w/.])", commands)
        assert [text.replace("\\n", "\n").encode() for text in written] == [content]


def test_kills_are_drawn_from_the_first_part_of_the_shortest_build() -> None:
    assert kill_window([12.0, 10.0, 30.0]) == pytest.approx(8.0)


def test_a_build_under_the_floor_fails_instead_of_missing_its_kills() -> None:
    with pytest.raises(AssertionError, match=re.escape("1.4 s, under the floor of 5 s")):
        kill_window([9.0, 1.4, 1.5])


def test_each_kills_step_waits_long_enough_for_the_floor() -> None:
    """The fake answers at once: the build's length is the scenario's own waits."""
    scenario = json.loads((SCENARIOS / "claude-code-kills.json").read_text())
    commands = [
        block["input"]["command"]
        for turn in scenario["turns"]
        for block in turn["content"]
        if block["type"] == "tool_use"
    ]
    assert all(command.startswith("sleep 1.5 && ") for command in commands)
    assert 1.5 * len(commands) >= 2 * SPAN_FLOOR


# The stale checks

OLD = {"10.9.0.4", "172.20.0.4"}


def a_stale_run(**changes: Any) -> Stale:
    paused = T0.timestamp() + 10
    run = Stale(
        job=a_job(lease_epoch=2),
        steps=[start(1, 1, at=0), start(6, 2, at=25)],
        old_epoch=1,
        old_host="old",
        old_addresses=OLD,
        paused_at=paused,
        calls=[
            Call("old", "model", 401, paused + 30, paused + 46),
            Call("old", "tool", 401, paused + 30, paused + 46),
            Call("new", "model", 200, paused + 50, paused + 51),
            Call("new", "tool", 200, paused + 50, paused + 51),
        ],
        provider_log=[
            {"client": "10.9.0.4", "received_at": T0.isoformat()},
            {"client": "10.9.0.5", "received_at": (T0 + timedelta(seconds=60)).isoformat()},
        ],
        forge_log=[
            {"client": "10.9.0.4", "at": T0.timestamp()},
            {"client": "10.9.0.5", "at": paused + 51},
        ],
        listed=scripted(STALE_FILES),
    )
    return dataclasses.replace(run, **changes)


def test_a_run_whose_stale_calls_were_refused_passes() -> None:
    assert stale_problems(a_stale_run()) == []


def late(seconds: float) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat()


@pytest.mark.parametrize(
    ("changes", "check"),
    [
        ({"steps": [start(1, 1)]}, "1:"),
        ({"job": a_job(lease_epoch=1)}, "1:"),
        # A stale call answered, sent before the takeover, or missing.
        ({"calls": [Call("old", "model", 200, 1e10, 1e10)]}, "2:"),
        ({"calls": [Call("old", "model", 503, 1e10, 1e10)]}, "2:"),
        ({"calls": [Call("old", "tool", 401, T0.timestamp() + 20, 1e10)]}, "2:"),
        # No control: the live claim's call was refused too.
        ({"calls": [Call("new", "model", 401, 1e10, 1e10)]}, "2:"),
        ({"provider_log": [{"client": "172.20.0.4", "received_at": late(11)}]}, "3:"),
        ({"forge_log": [{"client": "10.9.0.4", "at": T0.timestamp() + 11}]}, "3:"),
        ({"job": a_job(lease_epoch=2, status=JobStatus.FAILED)}, "4:"),
        ({"listed": {}}, "4:"),
        # No address for the paused worker: no request could be matched.
        ({"old_addresses": set()}, "3:"),
    ],
)
def test_each_check_of_a_stale_run_fails_on_its_own(changes: dict[str, Any], check: str) -> None:
    run = a_stale_run()
    if "calls" in changes:
        # The call replaces the one of its container and kind.
        (new,) = changes["calls"]
        kept = [c for c in run.calls if (c.host, c.kind) != (new.host, new.kind)]
        changes = {"calls": [*kept, new]}
    problems = stale_problems(dataclasses.replace(run, **changes))
    assert problems
    assert {p[:2] for p in problems} == {check}


def test_a_stale_call_missing_fails() -> None:
    run = a_stale_run()
    problems = stale_problems(
        dataclasses.replace(
            run, calls=[c for c in run.calls if c.host != "old" or c.kind != "tool"]
        )
    )
    assert problems == ["2: the stale container wrote no tool call"]


def test_the_printed_files_are_read_and_other_lines_skipped() -> None:
    text = "evidence abc123.model 401 100.5 146.25\nevidence x\nsent from abc123\n"
    assert calls(text) == [Call("abc123", "model", 401, 100.5, 146.25)]


# What a failed build or run keeps


def test_a_failure_keeps_the_logs_says_where_and_still_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    saved: list[str] = []

    def save(workers: object, fake_forge_url: str, name: str) -> Path:
        saved.append(name)
        (tmp_path / name).mkdir()
        return tmp_path / name

    monkeypatch.setattr(logs, "save", save)
    with logs.kept_on_failure(None, "http://forge", "kills-random-0"):  # type: ignore[arg-type]
        pass
    assert saved == []
    with pytest.raises(AssertionError), logs.kept_on_failure(None, "http://forge", "stale-0"):  # type: ignore[arg-type]
        raise AssertionError("a problem")
    assert saved == ["stale-0"]
    assert json.loads(capsys.readouterr().out) == {"logs": str(tmp_path / "stale-0")}
    assert "AssertionError: a problem" in (tmp_path / "stale-0" / "failure.txt").read_text()


def test_a_failed_compose_command_says_what_compose_wrote_to_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stderr = "container agent-runtime-claude-code-worker-coding-worker-2 is unhealthy\n"

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, stdout="", stderr=stderr)

    monkeypatch.setattr(subprocess, "run", run)
    workers = claude_code_workers.Workers("postgresql://x", {}, "http://fake")
    with pytest.raises(claude_code_workers.ComposeFailed) as failed:
        workers.up(2)
    assert str(failed.value) == (
        "docker compose up --detach --wait --scale coding-worker=2 exited 1:\n"
        "container agent-runtime-claude-code-worker-coding-worker-2 is unhealthy"
    )


def test_a_failure_to_keep_the_logs_leaves_the_tests_own_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def save(workers: object, fake_forge_url: str, name: str) -> Path:
        raise OSError("no docker")

    monkeypatch.setattr(logs, "save", save)
    with (
        pytest.raises(AssertionError, match="a problem"),
        logs.kept_on_failure(None, "http://forge", "stale-0"),  # type: ignore[arg-type]
    ):
        raise AssertionError("a problem")
    assert "logs not kept" in capsys.readouterr().out


# The workers' kills


class Docker:
    """A stand-in for the docker CLI: each worker runs for `polls` inspections after its kill."""

    def __init__(self, polls: int) -> None:
        self.polls = polls
        self.calls: list[tuple[str, ...]] = []

    def cli(self, *args: str) -> str:
        self.calls.append(args)
        if args[0] == "inspect":
            inspected = [call for call in self.calls if call == args]
            return "true\n" if len(inspected) <= self.polls else "false\n"
        return ""


def stubbed(monkeypatch: pytest.MonkeyPatch, polls: int) -> tuple[Docker, list[float]]:
    docker = Docker(polls)
    monkeypatch.setattr(claude_code_workers, "docker_cli", docker.cli)
    clock = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(time, "sleep", sleep)
    return docker, clock


def test_a_kill_returns_only_once_each_killed_worker_has_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docker, _ = stubbed(monkeypatch, polls=3)
    composed: list[tuple[str, ...]] = []

    def compose(self: object, *args: str, timeout: float = 300) -> str:
        composed.append(args)
        if docker.calls:
            raise AssertionError("inspected before the kill")
        return "worker-1\nworker-2\n" if args[0] == "ps" else ""

    monkeypatch.setattr(claude_code_workers.Workers, "compose", compose)
    workers = claude_code_workers.Workers("postgresql://x", {}, "http://fake")
    workers.kill()
    assert composed[-1] == ("kill", "coding-worker")
    running = ("inspect", "--format", "{{.State.Running}}")
    assert docker.calls == [(*running, "worker-1")] * 4 + [(*running, "worker-2")] * 4

    docker.calls.clear()
    workers.kill_one("worker-3")
    assert docker.calls == [("kill", "worker-3"), *[(*running, "worker-3")] * 4]


def test_a_killed_worker_that_never_stops_fails_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    stubbed(monkeypatch, polls=1_000_000)
    workers = claude_code_workers.Workers("postgresql://x", {}, "http://fake")
    with pytest.raises(AssertionError, match="worker-1 still runs 30 s after its kill"):
        workers.kill_one("worker-1")
