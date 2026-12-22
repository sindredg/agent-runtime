"""The delivery run on stored shapes, with neither a stack nor a provider."""

import asyncio
import inspect
import json
import re
import secrets
import subprocess
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpx2
import pytest

from claude_code_delivery import (
    conftest,
    export,
    forge,
    probe,
    settings,
    test_delivery,
    verdicts,
    watch,
)
from claude_code_delivery import record as r
from claude_code_workers import IMAGE, Workers
from integration.test_api import Api
from runtime.api.models import JobView
from runtime.store.jobs import Job
from runtime.store.kinds import JobKind
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind

JOB = UUID(int=1)
NOW = datetime.now(UTC)
MARKER = "private_marker"
SKILLS = {"app-builder": "first", "runtime-tools": "second"}
USAGE = dict(
    input_tokens=3, output_tokens=4, cache_creation_input_tokens=2, cache_read_input_tokens=1
)


@pytest.fixture(autouse=True)
def _no_pause_between_two_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "TRY_PAUSE_SECONDS", 0)


def job() -> Job:
    return Job(
        id=JOB,
        status=JobStatus.RUNNING,
        spec={},
        token_budget=1000,
        tokens_used=10,
        deadline=NOW + timedelta(hours=1),
        not_before=None,
        lease_owner="one",
        lease_epoch=1,
        lease_expires_at=None,
        takeovers=0,
        cancel_requested=False,
        error=None,
        created_at=NOW,
        kind=JobKind.CLAUDE_CODE,
    )


def step(seq: int, kind: StepKind, epoch: int = 1, **payload: Any) -> Step:
    return Step(JOB, seq, kind, payload, epoch, NOW)


def request(seq: int, epoch: int = 1, used: int = 0) -> Step:
    return step(
        seq,
        StepKind.MODEL_REQUEST,
        epoch,
        request=1,
        input_bound=30,
        max_tokens=50,
        max_tokens_asked=50,
        reserved=0,
        tokens_used=used,
    )


def steps() -> list[Step]:
    return [
        step(1, StepKind.CONTAINER_STARTED, session_id=str(JOB), resume=False, skills=SKILLS),
        request(2),
        step(
            3,
            StepKind.MODEL_RESPONSE,
            request=2,
            status=200,
            tokens=10,
            usage=USAGE,
            content=[{"type": "tool_use", "name": "Write"}],
        ),
        request(4, used=10),
        step(5, StepKind.CONTAINER_STARTED, 2, session_id=str(JOB), resume=True, skills=SKILLS),
        request(6, 2, 90),
        step(7, StepKind.MODEL_RESPONSE, 2, request=6, status=529, tokens=0),
        request(8, 2, 90),
        step(9, StepKind.MODEL_RESPONSE, 2, request=8, status=200, tokens=10, usage=USAGE),
        step(10, StepKind.TOOL_INTENT, 2, name="push", operation_id="a"),
        step(11, StepKind.TOOL_RESULT, 2, is_error=False, operation_id="a"),
        step(12, StepKind.TOOL_INTENT, 2, name="open_pull_request", operation_id="b"),
        step(13, StepKind.TOOL_RESULT, 2, is_error=False, operation_id="b"),
        step(
            14,
            StepKind.CONTAINER_ENDED,
            2,
            result="Pull request 1",
            exit_code=0,
            oom_killed=False,
            is_error=False,
        ),
    ]


def good() -> r.Record:
    calls = watch.calls(steps())
    return r.Record(
        format=1,
        errors=[],
        failed_looks={},
        run=r.Run(
            provider="fake",
            commit="0" * 40,
            model=settings.MODEL,
            image="image",
            workers=2,
            started_at=NOW.isoformat(),
        ),
        preflight=r.Preflight(
            workers_match=True,
            forge_user=[200, 200],
            forge_base=[True, True],
            model=[200, 200],
            count_tokens=[200, 200],
            wrong=[],
        ),
        submission=r.Submission(
            posts=1,
            status=201,
            jobs=1,
            job_id=str(JOB),
            as_sent=True,
            created_at=NOW.isoformat(),
            deadline=NOW.isoformat(),
            job_file_sha256="job",
            sample_sha256="sample",
        ),
        starts=[
            r.Start(seq=1, epoch=1, owner="one", session=str(JOB), resume=False, skills=SKILLS),
            r.Start(seq=5, epoch=2, owner="two", session=str(JOB), resume=True, skills=SKILLS),
        ],
        calls=calls,
        cost=verdicts.cost(calls, stopped=False),
        kill=r.Kill(
            count=1,
            epoch=1,
            answered_seq=3,
            request_seq=4,
            report_bytes=1,
            session_bytes=1,
            in_flight=True,
            intents=0,
            limits_kept=True,
        ),
        thinking=r.Thinking(before=4, kept=4, refused=0),
        operations=watch.operations(steps()),
        end=r.End(
            status="succeeded",
            takeovers=1,
            before_deadline=True,
            limits_kept=True,
            tokens_used=20,
            token_budget=1000,
            exit_code=0,
            is_error=False,
            oom_killed=False,
            seconds=42,
            containers_left=0,
        ),
        skills=r.Skills(repository=SKILLS, used=["app-builder"]),
        tests=r.Tests(runs=2, passed=1, passed_after_last_change=True, passed_before_push=True),
        forge=r.ForgeRead(
            repository="owner/name",
            base_sha="a" * 40,
            main_sha="a" * 40,
            branches=2,
            tags=0,
            head_sha="b" * 40,
            branch_fits=True,
            commits=2,
            parents=["a" * 40],
            author_is_bot=True,
            commit_operation="a",
            pulls=1,
            pull_number=1,
            pull_open=True,
            pull_into_main=True,
            pull_by_bot=True,
            pull_head_sha="b" * 40,
            pull_operation="b",
            issues=0,
        ),
        delivery=r.Delivery(
            files=[
                r.File(path=p, mode="100644", size=1, sha256="file")
                for p in settings.EXPECTED_FILES
            ],
            other_files=1,
            sample_as_submitted=True,
            bundle_sha256="bundle",
            diff_sha256="diff",
        ),
        answer=r.Answer(characters=14, names_pull_request=True),
        key=r.Key(holders_before=2, holders_after=2, hits=0),
    )


def test_retried_529_needs_no_usage_and_cost_counts_the_unanswered_reservation() -> None:
    record = good()
    assert not any(verdicts.judge(record).values())
    assert record["cost"]["reported_usd"] == pytest.approx(108.2 / 1e6)
    assert record["cost"]["uncertain_usd"] == pytest.approx(620 / 1e6)


# What the proxy stores for a call that no whole answer ended, and what the
# next claim counts for it. The reservation of `request` is 30 + 50.
ENDED: dict[str, tuple[dict[str, Any], int, int]] = {
    "refused": ({"status": 529, "tokens": 0}, 0, 0),
    "never sent": ({"status": None, "error_type": "not_sent", "tokens": 0}, 0, 0),
    "cut before a status": ({"status": None, "cut": True, "tokens": 80}, 80, 620),
    "cut in its stream": (
        {
            "status": 200,
            "cut": True,
            "withheld": True,
            "tokens": 80,
            "usage": {"input_tokens": 9},
        },
        80,
        620,
    ),
}


@pytest.mark.parametrize("ended", ENDED)
def test_a_retried_call_passes_and_only_an_uncertain_charge_is_added(ended: str) -> None:
    payload, tokens, uncertain = ENDED[ended]
    record = good()
    before = record["cost"]
    retried = [
        *steps()[:3],
        replace(request(20), seq=20),
        step(21, StepKind.MODEL_RESPONSE, request=20, **payload),
        *steps()[3:5],
        request(6, 2, 90 + tokens),
        *steps()[6:],
    ]
    record["calls"] = watch.calls(retried)
    call = next(c for c in record["calls"] if c["seq"] == 20)
    assert call["withheld"] is payload.get("withheld", False)
    assert call["error_type"] == payload.get("error_type")
    record["cost"] = verdicts.cost(record["calls"], stopped=False)
    record["end"]["tokens_used"] += tokens
    assert not any(verdicts.judge(record).values())
    assert record["cost"]["reported_usd"] == before["reported_usd"]
    added = record["cost"]["uncertain_usd"] - before["uncertain_usd"]
    assert added == pytest.approx(uncertain / 1e6)


def test_missing_sections_fail_all_nine_lines() -> None:
    lines = verdicts.judge(r.Record(format=1, run=good()["run"], errors=[], failed_looks={}))
    assert len(lines) == 9 and all(lines.values())


CASES: dict[str, dict[str, Any]] = {
    "submission": {
        "submission.posts": 2,
        "submission.jobs": 0,
        "submission.as_sent": False,
        "preflight.count_tokens.1": 400,
        "preflight.wrong": ["login"],
    },
    "takeover": {
        "kill.count": 0,
        "kill.intents": 1,
        "kill.answered_seq": 0,
        "kill.request_seq": 5,  # a later step, but no call
        "calls.0.epoch": 0,
        "kill.limits_kept": False,
        "starts.0.resume": True,
        "starts.1.epoch": 3,
        "starts.1.owner": "one",
        "starts.1.session": "new",
        "starts.1.resume": False,
        "end.takeovers": 2,
        "calls.2.reserved": 1,
        "calls.2.tokens_used": 10,
        "calls.3.status": 529,
        "calls.3.withheld": True,
    },
    "limits": {
        "end.status": "failed",
        "end.before_deadline": False,
        "end.limits_kept": False,
        "end.tokens_used": 21,
        "end.token_budget": 19,
        "end.exit_code": 1,
        "calls.0.usage": {},
    },
    "skills": {"starts.1.skills": {}, "skills.used": [], "skills.used.0": "runtime-tools"},
    "forge": {
        "forge.main_sha": "moved",
        "forge.branches": 3,
        "forge.tags": 1,
        "forge.commits": 3,
        "forge.parents": [],
        "forge.author_is_bot": False,
        "forge.pulls": 2,
        "forge.pull_open": False,
        "forge.pull_into_main": False,
        "forge.pull_by_bot": False,
        "forge.pull_head_sha": None,
        "forge.issues": 1,
        "forge.commit_operation": "b",
        "forge.pull_operation": None,
        "operations.1.ok": False,
    },
    "delivery": {"delivery.files.1.mode": "120000", "delivery.sample_as_submitted": False},
    "tests": {
        "tests.passed": 0,
        "tests.passed_after_last_change": False,
        "tests.passed_before_push": False,
    },
    "answer": {"answer.names_pull_request": False},
    "after": {
        "end.containers_left": 1,
        "key.holders_before": 3,
        "key.holders_after": 1,
        "key.hits": 1,
    },
}


@pytest.mark.parametrize("line", CASES)
def test_each_bad_field_fails_its_own_line(line: str) -> None:
    for path, value in CASES[line].items():
        record = good()
        part: Any = record
        *parents, last = path.split(".")
        for parent in parents:
            part = part[int(parent) if parent.isdigit() else parent]
        part[int(last) if last.isdigit() else last] = value
        failed = [name for name, reasons in verdicts.judge(record).items() if reasons]
        assert failed == [line], path


def later_kill() -> r.Record:
    """The good run one claim later: the first one lost its lease before a model request."""
    record = good()
    for each in (*record["starts"], *record["calls"], *record["operations"]):
        each["epoch"] += 1
    lost = r.Start(seq=0, epoch=1, owner="two", session="", resume=False, skills={})
    record["starts"].insert(0, lost)
    record["kill"]["epoch"] = record["end"]["takeovers"] = 2
    return record


def test_a_claim_lost_before_its_first_request_moves_the_judged_pair() -> None:
    assert not any(verdicts.judge(later_kill()).values())
    # The lost claim's container can have written the session file. Then the next one resumes.
    resumed = later_kill()
    resumed["starts"][1]["resume"] = True
    assert not any(verdicts.judge(resumed).values())
    early = later_kill()
    early["calls"][0]["epoch"] = 1
    uncounted = later_kill()
    uncounted["end"]["takeovers"] = 1
    third = later_kill()
    third["starts"].append({**third["starts"][-1], "epoch": 4})
    restarted = later_kill()
    restarted["starts"][2]["resume"] = False
    for record in (early, uncounted, third, restarted):
        assert verdicts.judge(record)["takeover"]
    third = later_kill()
    third["operations"][0]["epoch"] = 2
    assert verdicts.judge(third)["takeover"] and verdicts.judge(third)["forge"]


@pytest.mark.parametrize("name", ["in_flight", "intents", "limits_kept"])
def test_a_kill_without_a_later_read_fails_when_a_judged_field_is_missing(name: str) -> None:
    record = good()
    kill: Any = record["kill"]
    del kill[name]
    failed = [line for line, reasons in verdicts.judge(record).items() if reasons]
    assert failed == ([] if name == "in_flight" else ["takeover"])  # that one is counted only


def test_a_call_repeated_after_an_error_is_one_operation() -> None:
    def results(*errors: bool) -> list[Step]:
        return [
            each
            for number, error in enumerate(errors)
            for each in (
                step(20 + number, StepKind.TOOL_INTENT, 2, name="push", operation_id="a"),
                step(30 + number, StepKind.TOOL_RESULT, 2, is_error=error, operation_id="a"),
            )
        ]

    record = good()
    record["operations"] = watch.operations([*results(True, False), *steps()[11:]])
    first = record["operations"][0]
    assert [op["operation_id"] for op in record["operations"]] == ["a", "b"]
    assert (first["seq"], first["results"], first["ok"]) == (20, 2, True)
    assert not any(verdicts.judge(record).values())
    for errors in ((True, True), (False, False)):
        assert not watch.operations(results(*errors))[0]["ok"]
    record["operations"].append({**first, "operation_id": "c"})  # another push that worked
    assert verdicts.judge(record)["forge"]


def test_kill_needs_every_condition() -> None:
    running, pending = job(), steps()[:4]
    assert watch.can_kill(running, pending, 1, b"x")
    assert not watch.can_kill(replace(running, status=JobStatus.QUEUED), pending, 1, b"x")
    assert not watch.can_kill(replace(running, lease_epoch=2), pending, 1, b"x")
    assert not watch.can_kill(running, pending, 0, b"x")
    assert not watch.can_kill(running, pending, 1, b"")
    assert not watch.can_kill(running, pending[:-1], 1, b"x")
    intent = step(0, StepKind.TOOL_INTENT)
    assert not watch.can_kill(running, [intent, *pending], 1, b"x")
    answer = step(5, StepKind.MODEL_RESPONSE, request=4)
    assert not watch.can_kill(running, [*pending, answer], 1, b"x")
    # An earlier claim that only started its container leaves the kill possible.
    second, own = replace(running, lease_epoch=2), [replace(s, lease_epoch=2) for s in pending]
    assert watch.can_kill(second, [pending[0], *own], 1, b"x")
    assert not watch.can_kill(second, [*pending[:2], *own], 1, b"x")


def session(*blocks: dict[str, Any]) -> dict[str, bytes]:
    """One session file. A block with `cwd` stands on a line of that folder."""
    return {
        "one": b"".join(
            json.dumps(
                {
                    "type": "user" if b["type"] == "tool_result" else "assistant",
                    "cwd": b.get("cwd", "/workspace"),
                    "message": {"content": [{k: v for k, v in b.items() if k != "cwd"}]},
                }
            ).encode()
            + b"\n"
            for b in blocks
        )
    }


def in_copy(*blocks: dict[str, Any]) -> list[dict[str, Any]]:
    """The blocks on lines of a folder below the workspace."""
    return [{**b, "cwd": "/workspace/check"} for b in blocks]


def together(*calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Calls of one message: the file has all of them before the first result."""
    return [each[0] for each in calls] + [each[1] for each in calls]


def use(name: str, call: str = "call", **args: Any) -> dict[str, Any]:
    return {"type": "tool_use", "name": name, "id": call, "input": args}


def result(call: str = "call", *, error: bool | None = False, text: Any = "") -> dict[str, Any]:
    flag = {} if error is None else {"is_error": error}  # absent on success for most tools
    return {"type": "tool_result", "tool_use_id": call, "content": text, **flag}


def ran(call: str, command: str = "perl test.pl", **more: Any) -> list[dict[str, Any]]:
    return [use("Bash", call, command=command), result(call, **more)]


def wrote(
    call: str,
    path: str = "/workspace/report.pl",
    error: bool | None = None,
    *,
    tool: str = "Edit",
) -> Any:
    return [use(tool, call, file_path=path), result(call, error=error)]


# The runtime's answer, as a string and as the blocks the CLI can store.
PUSHED = ran("push", "perl /skills/runtime-tool.pl push <<'EOF'", text="pushed 4 files to app/x")
REFUSED = ran("refused", "perl /skills/runtime-tool.pl push", error=True, text="not pushed: a link")
# The push and the pull request in one command, of which only the second failed.
BOTH = ran(
    "both",
    "perl /skills/runtime-tool.pl push; perl /skills/runtime-tool.pl open_pull_request",
    error=True,
    text="Exit code 1\npushed 4 files to app/x\nnot opened: the forge answered 403",
)


def passes(*blocks: dict[str, Any]) -> bool:
    """Whether the `tests` line holds for a session of these blocks."""
    record = good()
    record["tests"], _ = watch.activity(session(*blocks))
    return not verdicts.judge(record)["tests"]


def test_session_needs_a_success_between_the_last_change_and_the_push() -> None:
    assert passes(*wrote("w"), *ran("t"), *PUSHED)
    assert passes(
        *wrote("w"), *ran("t"), PUSHED[0], result("push", text=[{"type": "text", **TEXT}])
    )
    assert not passes(*ran("t"), *wrote("w"), *PUSHED)
    # One pass before the change and one after the push do not make up for each other.
    assert not passes(*ran("t"), *wrote("w"), *PUSHED, *ran("u"))
    assert not passes(*PUSHED, *ran("t"))
    # An edit after the push is not in the delivered commit. One before it still counts.
    assert passes(*wrote("w"), *ran("t"), *PUSHED, *wrote("x"))
    assert not passes(*ran("t"), *wrote("w"), *PUSHED, *wrote("x"))
    assert not passes(*ran("t"))
    assert not passes(*ran("t", error=True), *PUSHED)
    # Still running, or it only started: no result says that it passed.
    assert not passes(use("Bash", "t", command="perl test.pl"), *PUSHED)
    assert not passes(
        use("Bash", "t", command="perl test.pl", run_in_background=True), result("t"), *PUSHED
    )
    moved = "Command did not complete within its 120s timeout and was moved to the background"
    assert not passes(*ran("t", text=moved), *PUSHED)
    assert not passes(*ran("t"), *ran("u", text=moved), *PUSHED)


def test_a_failed_test_needs_a_later_pass() -> None:
    tested = [*wrote("w"), *ran("t")]
    failed = ran("f", error=True, text="Exit code 255\nReport failed")
    # A change by a shell command is not seen. The test that failed after it is.
    assert not passes(*tested, *failed, *PUSHED)
    assert not passes(*tested, *together(failed, PUSHED))
    assert passes(*tested, *failed, *ran("u"), *PUSHED)
    assert passes(*tested, *together(failed, wrote("x"), ran("u")), *PUSHED)
    # After the push it says nothing about the delivered commit.
    assert passes(*tested, *PUSHED, *failed)


def test_a_test_in_another_folder_says_nothing_about_the_workspace() -> None:
    # The shell keeps its folder from one command to the next.
    tested = [*wrote("w"), *ran("t")]
    assert watch.activity(session(*in_copy(*ran("t"))))[0]["runs"] == 0
    assert not passes(*wrote("w"), *in_copy(*ran("t")), *PUSHED)
    assert passes(*tested, *in_copy(*ran("f", error=True)), *PUSHED)
    # A `cd` and the test in one message: the shell moved after the line of the call.
    call, end = ran("t")
    assert not passes(*wrote("w"), call, *in_copy(end), *PUSHED)
    # The command itself can go back to the workspace. The shell stays there only if it succeeds.
    call, end = ran("t", "cd /workspace && perl test.pl")
    assert passes(*wrote("w"), *in_copy(call), end, *PUSHED)
    back = ran("f", "cd /workspace && perl test.pl", error=True)
    assert not passes(*tested, *in_copy(*back), *PUSHED)


TEXT = {"text": "pushed 4 files to app/x"}


@pytest.mark.parametrize(
    ("command", "counts"),
    [
        ("perl test.pl", True),
        ("perl ./test.pl", True),
        ("cd /workspace && perl ./test.pl 2>&1", True),
        ("cd /workspace/&&perl test.pl", True),
        ("cd /workspace\nperl test.pl\n", True),
        ("perl test.pl | cat", False),
        ("echo perl test.pl", False),
        ("cd /tmp/x && perl test.pl", False),
        ("cd /workspace/x && perl test.pl", False),
        ("cd /workspace && cd /tmp && perl test.pl", False),
        ("cd /workspace perl test.pl", False),
    ],
)
def test_only_the_workspaces_own_test_counts(command: str, counts: bool) -> None:
    assert watch.activity(session(*ran("t", command)))[0]["runs"] == int(counts)
    assert passes(*ran("t", command), *PUSHED) is counts


@pytest.mark.parametrize(
    ("path", "error", "counts"),
    [
        ("/workspace/report.pl", None, True),
        ("/workspace/report.pl", False, True),
        ("/workspace/lib/../test.pl", None, True),
        ("/scratch/../workspace/test.pl", None, True),
        ("//workspace/report.pl", None, True),
        (" /workspace/report.pl\n", None, True),
        ("report.pl", None, True),
        ("/workspace/report.pl", True, False),  # refused: nothing changed
        ("/workspace/../scratch/check.pl", None, False),
        ("/scratch/check.pl", None, False),
        # A push leaves out these two folders at the top, and only these.
        ("/workspace/.home/check.pl", None, False),
        ("/workspace/lib/../.runtime/check.pl", None, False),
        ("~/check.pl", None, False),  # the home folder is `.home`
        ("/workspace/lib/.home/check.pl", None, True),
        ("/workspace/.home.pl", None, True),
        ("/workspace/README.md", None, False),
    ],
)
@pytest.mark.parametrize("tool", ["Edit", "Write"])
def test_only_a_change_of_a_workspace_script_needs_a_new_test(
    tool: str, path: str, error: bool | None, counts: bool
) -> None:
    assert passes(*ran("t"), *wrote("w", path, error, tool=tool), *PUSHED) is not counts


def test_a_relative_path_starts_in_the_folder_of_the_shell() -> None:
    assert not passes(*ran("t"), *in_copy(*wrote("w", "../report.pl")), *PUSHED)
    assert passes(*ran("t"), *in_copy(*wrote("w", "../../scratch/check.pl")), *PUSHED)


def test_a_change_without_a_result_still_needs_a_new_test() -> None:
    assert not passes(*ran("t"), wrote("w")[0], *PUSHED)


def test_the_push_is_the_first_one_that_succeeded() -> None:
    fixed = [*wrote("w"), *ran("t")]
    assert passes(*REFUSED, *fixed, *PUSHED)
    # A refusal can also hide behind a later command that ended well. Its text tells.
    hidden = ran("hidden", "perl /skills/runtime-tool.pl push; true", text="not pushed: a link")
    assert passes(*hidden, *fixed, *PUSHED)
    assert not passes(*fixed, *hidden)
    # The runtime answers a repeated push from its log, with the same text.
    assert not passes(*PUSHED, *fixed, *PUSHED)
    assert not passes(*fixed, *REFUSED)
    # The tool prints this only after a real push. The error is of a later part of the command.
    chained = ran("chained", "perl /skills/runtime-tool.pl push; false", error=True, **TEXT)
    assert passes(*fixed, *chained)


def test_a_push_counts_when_only_the_pull_request_after_it_failed() -> None:
    again = ran(
        "again",
        "perl /skills/runtime-tool.pl open_pull_request",
        text="opened pull request 1: Report",
    )
    assert passes(*wrote("w"), *ran("t"), *BOTH, *again)


def test_a_fix_after_a_push_in_a_failed_command_was_not_delivered() -> None:
    # The same push again sends nothing. Its answer comes from the runtime's log.
    assert not passes(*ran("t", error=True), *BOTH, *wrote("w"), *ran("u"), *PUSHED)


@pytest.mark.parametrize("before", ["report.pl\ntest.pl\n", "\n", "listed\r\n", "\t", "ok "])
def test_a_push_is_seen_after_other_output(before: str) -> None:
    text = before + TEXT["text"]
    for content in (text, [{"type": "text", "text": text}]):
        push = ran("push", "ls; perl /skills/runtime-tool.pl push", text=content)
        assert passes(*wrote("w"), *ran("t"), *push)
        assert not passes(*ran("t"), *wrote("w"), *push)


def test_a_skill_counts_once_it_opened() -> None:
    call = use("Skill", skill="app-builder")
    assert watch.activity(session(call, result(error=None)))[1] == ["app-builder"]
    assert watch.activity(session(call, result(error=False)))[1] == ["app-builder"]
    assert not watch.activity(session(call, result(error=True)))[1]
    assert not watch.activity(session(call))[1]
    other = use("Skill", skill=MARKER)
    assert not watch.activity(session(other, result()))[1]


@pytest.mark.parametrize(
    ("answer", "named"),
    [
        ("Pull request 1 adds the report.", True),
        ("pull request #1", True),
        ("Pull request **1**", True),
        ("Pull request [#1](http://gitea/1)", True),
        ("Pull request: 1", True),
        ("Pull request number 1, tested.", True),
        ("PR no. 1", True),
        ("PR `1`", True),
        ("**Pull request:** #1", True),
        ("**Pull request**: 1", True),
        ("**Pull request** number 1", True),
        ("**PR:** #1", True),
        # The number of a list item on a later line is not the pull request's.
        ("## Pull request\n\n1. Adds report.pl", False),
        ("Pull request 12", False),
        ("Pull request 2", False),
        ("I could not open a pull request. 1 test still fails.", False),
        ("No pull request - 1 push was refused.", False),
        ("SPR 1", False),
        ("", False),
    ],
)
def test_the_answer_names_the_pull_request_in_any_usual_form(answer: str, named: bool) -> None:
    assert watch.names_pull(answer, 1) is named
    assert not watch.names_pull(answer, None)


@pytest.mark.parametrize("mark", ["*", "_"])
def test_a_long_run_of_marks_in_the_answer_is_read_at_once(mark: str) -> None:
    """The model writes the answer. A pattern that can split the run in many ways takes seconds."""
    answer = "Pull request" + mark * 4000 + " none"
    started = time.perf_counter()
    assert not watch.names_pull(answer, 1)
    assert time.perf_counter() - started < 1


@pytest.mark.parametrize("row", ["none", "matching", "different", "late"])
def test_lost_answer_never_reposts(
    row: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run = watch.Run(Workers("database", {}, ""), "fake")
    data = settings.JOB_FILE.read_bytes()
    spec = json.loads(data)
    budget, seconds = spec.pop("token_budget"), spec.pop("timeout_seconds")
    spec.pop("kind")
    if row == "different":
        spec["files"]["sample.tsv"] += "x"
    watched = AsyncMock()
    monkeypatch.setattr(run, "watch", watched)
    monkeypatch.setattr(settings, "WAIT_SECONDS", {"fake": 0})
    paths = []
    servers = []

    def handle(req: httpx2.Request) -> httpx2.Response:
        paths.append((req.method, req.url.path))
        if req.method == "POST":
            raise httpx2.ReadTimeout("lost")
        if req.url.path == "/jobs":
            return httpx2.Response(200, json={"jobs": [] if row == "none" else [{"id": str(JOB)}]})
        now = datetime.now(UTC)
        found = replace(
            job(),
            spec=spec,
            token_budget=budget,
            created_at=now - timedelta(seconds=1),  # the database's clock may be behind
            deadline=now + timedelta(seconds=seconds + 60 * (row == "late")),
        )
        return httpx2.Response(200, json=JobView.model_validate(found).model_dump(mode="json"))

    @asynccontextmanager
    async def serving(database: str) -> AsyncIterator[Api]:
        servers.append(database)
        async with httpx2.AsyncClient(
            base_url="http://test", transport=httpx2.MockTransport(handle)
        ) as client:
            yield Api(client, Mock())

    monkeypatch.setattr(watch, "serving", serving)
    asyncio.run(run.submit(data))
    assert paths.count(("POST", "/jobs")) == 1
    assert len(servers) == paths.count(("GET", "/jobs")) == (2 if row == "none" else 1)
    assert run.record["submission"]["as_sent"] == (row == "matching")
    # A job that is there is watched to its end, as sent or not.
    assert watched.await_count == int(row != "none")
    assert not run.record["errors"]
    last = "submissions 0" if row == "none" else "submissions 1"
    assert capsys.readouterr().out.splitlines() == ["submitting", last]


@pytest.mark.parametrize(("provider", "seconds"), [("fake", 480), ("claude", 3_900)])
def test_the_wait_is_the_providers_own(
    provider: str, seconds: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def serving(database: str) -> AsyncIterator[Api]:
        yield Api(Mock(post=AsyncMock(side_effect=httpx2.ReadTimeout("lost"))), Mock())

    monkeypatch.setattr(watch, "serving", serving)
    run = watch.Run(Workers("database", {}, ""), provider)
    find = AsyncMock(return_value=True)
    monkeypatch.setattr(run, "find", find)
    before = time.monotonic()
    asyncio.run(run.submit(settings.JOB_FILE.read_bytes()))
    until = find.await_args_list[0].args[3]
    assert 0 <= until - before - seconds < 30


def test_a_failed_read_or_comparison_does_not_end_the_watch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = watch.Run(Workers("database", {}, ""), "fake")
    run.record["submission"] = good()["submission"]
    sent = Mock()
    first = JobView.model_validate(job()).model_dump(mode="json")
    answers = [httpx2.ConnectError(MARKER), {"jobs": [{"id": str(JOB)}]}, first]
    get = AsyncMock(
        side_effect=[
            each
            if isinstance(each, Exception)
            else Mock(raise_for_status=lambda e=each: Mock(json=lambda: e))
            for each in answers
        ]
    )
    watched = AsyncMock()
    monkeypatch.setattr(run, "watch", watched)
    monkeypatch.setattr(settings, "POLL_SECONDS", 0)
    monkeypatch.setattr(watch, "as_sent", Mock(side_effect=KeyError(MARKER)))
    assert asyncio.run(run.find(Api(Mock(get=get), Mock()), sent, NOW, time.monotonic() + 5))
    watched.assert_awaited_once()
    assert run.record["failed_looks"] == {"ConnectError": 1}
    assert run.record["errors"] == [("compare", "KeyError")]


async def inline(fn: Callable[..., Any], *args: Any) -> Any:
    return fn(*args)


Read = Callable[[Any, UUID], Awaitable[tuple[Job, list[Step]]]]
FIRST = JobView.model_validate(job())
NO_API = Api(Mock(), Mock())
WON = replace(job(), status=JobStatus.SUCCEEDED, takeovers=1, lease_epoch=2)


def stage(monkeypatch: pytest.MonkeyPatch) -> tuple[watch.Run, set[str]]:
    """A watched job that runs on worker "one" until that is killed, then ends on "two".

    Returns the run and the names of the running workers. A lease owner is its
    worker's name. After the kill two looks still find the job as it was.
    """
    running = {"one", "two"}
    workers = Mock(spec=Workers)
    workers.names.side_effect = lambda **_: sorted(running)
    workers.holding.side_effect = lambda owner: owner
    workers.kill_one.side_effect = running.discard
    after = iter([job(), job()])

    async def read(engine: Any, job_id: UUID) -> tuple[Job, list[Step]]:
        if "one" in running:
            return job(), steps()[:4]
        found = next(after, WON)
        return found, steps() if found is WON else steps()[:4]

    monkeypatch.setattr(watch, "read", read)
    monkeypatch.setattr(watch, "to_thread", inline)
    monkeypatch.setattr(watch, "snapshot", Mock(return_value=(7, b"x")))
    monkeypatch.setattr(watch, "containers_left", lambda _: 0)
    for name in ("POLL_SECONDS", "SLOW_POLL_SECONDS", "GONE_SECONDS"):
        monkeypatch.setattr(settings, name, 0)
    return watch.Run(workers, "fake"), running


def watched(run: watch.Run) -> None:
    """To the job's end. A watch that does not get there fails here."""
    asyncio.run(asyncio.wait_for(run.watch(NO_API, FIRST, time.monotonic() + 5), 10))
    assert run.record["end"]["status"] == "succeeded"
    assert not run.record["errors"]


KILL = r.Kill(
    count=1,
    epoch=1,
    answered_seq=3,
    request_seq=4,
    report_bytes=7,
    session_bytes=1,
    in_flight=True,
    intents=0,
    limits_kept=True,
)


@pytest.mark.parametrize("fault", ["none", "refused", "no answer", "lost list", "lost read"])
def test_one_fault_around_the_kill_still_leaves_one_recorded_kill(
    fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, running = stage(monkeypatch)
    workers: Any = run.workers
    left, sent, written = [fault], [], []

    def fails(name: str) -> bool:
        return left == [name] and bool(left.pop())

    def kill_one(name: str) -> None:
        sent.append(name)
        written.append({**run.record["kill"]})
        if fails("refused"):
            raise subprocess.CalledProcessError(1, "docker")
        running.discard(name)
        if fails("no answer"):
            raise subprocess.TimeoutExpired("docker", 90)

    def names(**_: Any) -> list[str]:
        if "one" not in running and fails("lost list"):
            raise subprocess.TimeoutExpired("docker", 90)
        return sorted(running)

    whole: Read = vars(watch)["read"]

    async def read(engine: Any, job_id: UUID) -> tuple[Job, list[Step]]:
        if "one" not in running and fails("lost read"):
            raise ConnectionResetError
        return await whole(engine, job_id)

    workers.kill_one.side_effect, workers.names.side_effect = kill_one, names
    monkeypatch.setattr(watch, "read", read)
    watched(run)
    # A refused kill is sent again, to the same worker. No other one is.
    assert sent == ["one"] * (2 if fault == "refused" else 1)
    known = {k: v for k, v in KILL.items() if k not in ("in_flight", "intents", "limits_kept")}
    assert written == [{**known, "count": 0}] * len(sent)
    assert run.record["kill"] == KILL
    assert sum(run.record["failed_looks"].values()) == (fault != "none")


def test_a_refused_kill_is_never_sent_to_the_next_holder(monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = stage(monkeypatch)
    workers: Any = run.workers
    workers.kill_one.side_effect = subprocess.CalledProcessError(1, "docker")
    second = replace(job(), lease_owner="two", lease_epoch=2)
    moved = [*steps()[:5], request(6, 2)]
    # Two reads for the look with the kill, then the job has moved on.
    states = [(job(), steps()[:4])] * 2 + [(second, moved)] * 2 + [(WON, steps())]
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=states))
    watched(run)
    workers.kill_one.assert_called_once_with("one")
    assert run.holder == "one"
    assert run.record["kill"]["count"] == 0 and "limits_kept" not in run.record["kill"]


def test_the_kill_follows_the_job_past_a_claim_without_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, running = stage(monkeypatch)
    workers: Any = run.workers
    second = replace(job(), lease_owner="two", lease_epoch=2)
    own = [replace(s, seq=s.seq + 10, lease_epoch=2) for s in steps()[:4]]
    own[2].payload["request"] = 12
    then = [steps()[0], *own]
    states = [(job(), steps()[:1])] + [(second, then)] * 3 + [(WON, then)]
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=states))
    watched(run)
    workers.kill_one.assert_called_once_with("two")
    assert running == {"one"}
    snapshot: Any = watch.snapshot
    assert [call.args[0] for call in snapshot.call_args_list] == ["two", "one", "one"]
    assert run.record["kill"] == {**KILL, "epoch": 2, "answered_seq": 13, "request_seq": 14}


def test_the_last_worker_is_read_and_never_killed(monkeypatch: pytest.MonkeyPatch) -> None:
    run, running = stage(monkeypatch)
    workers: Any = run.workers
    running.discard("two")
    states = [(job(), steps()[:4])] * 2 + [(WON, steps())]
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=states))
    watched(run)
    assert not workers.kill_one.called
    assert run.sessions == {str(JOB): b"x"}


@pytest.mark.parametrize("stuck", [1, 2])
def test_a_database_read_without_an_answer_is_a_failed_look(
    stuck: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = stage(monkeypatch)
    whole: Read = vars(watch)["read"]
    reads = []

    async def read(engine: Any, job_id: UUID) -> tuple[Job, list[Step]]:
        reads.append(job_id)
        if len(reads) == stuck:  # the look's own read, or the one before the kill
            await asyncio.Event().wait()
        return await whole(engine, job_id)

    assert settings.READ_SECONDS == 60
    monkeypatch.setattr(settings, "READ_SECONDS", 0.05)
    monkeypatch.setattr(watch, "read", read)
    watched(run)
    assert run.record["failed_looks"] == {"TimeoutError": 1}
    assert run.record["kill"] == KILL


@pytest.mark.parametrize(("seconds", "after"), [(60, 1), (0, 2)])
def test_a_line_of_counts_comes_each_minute_after_the_kill_and_at_the_end(
    seconds: int, after: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert settings.PROGRESS_SECONDS == 60
    run, _ = stage(monkeypatch)
    monkeypatch.setattr(settings, "PROGRESS_SECONDS", seconds)
    rates = {name: 1000 * rate for name, rate in settings.USD_PER_MILLION.items()}
    monkeypatch.setattr(settings, "USD_PER_MILLION", rates)
    watched(run)
    counts = "epoch 1 calls 2 tokens 10 reported_usd 0.05 uncertain_usd 0.62 killed"
    end = "epoch 2 calls 4 tokens 10 reported_usd 0.11 uncertain_usd 0.62 killed yes"
    lines = capsys.readouterr().out.splitlines()
    assert lines == [f"{counts} no", *[f"{counts} yes"] * after, end]


def test_the_files_so_far_are_sealed_with_each_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = stage(monkeypatch)
    run.partial = tmp_path / "partial"
    sealed = Mock()
    monkeypatch.setattr(export, "partial", sealed)
    watched(run)
    held = []
    for call in sealed.call_args_list:
        files, *where = call.args
        assert files["session-0.jsonl"] == b"x"
        assert where == [settings.CERTIFICATE, run.partial]
        held.append(len(json.loads(files["steps.json"])))
    # One at the start, one after the kill, and the whole job at its end.
    assert held == [4, 4, len(steps())]


def test_a_seal_that_fails_is_a_failed_look(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = stage(monkeypatch)
    run.partial = tmp_path / "partial"
    monkeypatch.setattr(export, "partial", Mock(side_effect=OSError(MARKER)))
    watched(run)
    assert run.record["failed_looks"] == {"OSError": 3}


def test_a_slow_seal_holds_up_nothing_and_only_the_last_waits_for_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = stage(monkeypatch)
    monkeypatch.setattr(watch, "to_thread", asyncio.to_thread)
    monkeypatch.setattr(settings, "PROGRESS_SECONDS", 0)
    run.partial = tmp_path / "partial"
    counted, busy = threading.Event(), threading.Lock()
    sealed = []

    def partial(files: dict[str, bytes], *_: Any) -> None:
        alone = busy.acquire(blocking=False)
        sealed.append((alone, counted.wait(3), len(json.loads(files["steps.json"]))))
        time.sleep(0.1)  # A watch that does not wait for the last one has ended by then.
        if alone:
            busy.release()

    def left(_: UUID) -> int:
        counted.set()  # the job has ended, and its containers are counted
        return 0

    monkeypatch.setattr(export, "partial", partial)
    monkeypatch.setattr(watch, "containers_left", left)
    watched(run)
    # The first held up neither a look nor that count. The last one has the job's end.
    assert sealed == [(True, True, 4), (True, True, len(steps()))]


def test_a_failed_count_of_containers_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = stage(monkeypatch)
    count = Mock(side_effect=[OSError(MARKER), OSError(MARKER), 0])
    monkeypatch.setattr(watch, "containers_left", count)
    watched(run)
    assert run.record["end"]["containers_left"] == 0
    assert count.call_count == settings.TRIES == 3


def test_no_try_begins_after_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    assert settings.TRY_PAUSE_SECONDS == 0  # in every other test here
    pause = Mock()
    monkeypatch.setattr(time, "sleep", pause)
    monkeypatch.setattr(settings, "TRY_PAUSE_SECONDS", 7)
    ask = Mock(side_effect=OSError(MARKER))
    with pytest.raises(OSError, match=MARKER):
        watch.tried(ask, 1)
    assert ask.call_count == 3
    ask.assert_called_with(1)
    assert [each.args for each in pause.call_args_list] == [(7,), (7,)]
    monkeypatch.setattr(settings, "TRY_WITHIN_SECONDS", 0)
    with pytest.raises(OSError, match=MARKER):
        watch.tried(ask, 1)
    assert ask.call_count == 4


# `steps` reports 108.2 millionths of a dollar and leaves 620 uncertain.
@pytest.mark.parametrize(
    ("limit", "usd"), [("COST_STOP_USD", 0.0001), ("COST_STOP_TOTAL_USD", 0.0007)]
)
def test_look_error_then_cost_stop_still_watches_to_final(
    limit: str, usd: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(watch, "to_thread", inline)
    run = watch.Run(Mock(spec=Workers), "fake")
    final = replace(job(), status=JobStatus.CANCELLED, error=MARKER)
    read = AsyncMock(side_effect=[ValueError(MARKER), (job(), steps()), (final, steps())])
    monkeypatch.setattr(watch, "read", read)
    monkeypatch.setattr(settings, limit, usd)
    monkeypatch.setattr(settings, "GONE_SECONDS", 0)
    monkeypatch.setattr(settings, "POLL_SECONDS", 0)
    monkeypatch.setattr(watch, "containers_left", lambda _: 0)
    api = Api(Mock(post=AsyncMock(return_value=Mock())), Mock())
    asyncio.run(run.watch(api, JobView.model_validate(job()), time.monotonic() + 5))
    assert run.record["failed_looks"] == {"ValueError": 1}
    assert not run.record["errors"]
    assert run.record["end"]["status"] == "cancelled"
    assert run.record["cost"]["stopped"]
    assert read.await_count == 3
    assert isinstance(api.client.post, AsyncMock)
    api.client.post.assert_awaited_once_with(f"/jobs/{JOB}/cancel")


def test_a_run_below_both_cost_stops_is_not_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = stage(monkeypatch)
    monkeypatch.setattr(settings, "COST_STOP_USD", 0.00011)
    monkeypatch.setattr(settings, "COST_STOP_TOTAL_USD", 0.00073)
    post = AsyncMock()
    asyncio.run(run.watch(Api(Mock(post=post), Mock()), FIRST, time.monotonic() + 5))
    assert run.record["end"]["status"] == "succeeded"
    assert not post.called and not run.record["cost"]["stopped"]


@pytest.mark.parametrize("change", [{"token_budget": 1}, {"deadline": NOW}])
def test_a_limit_that_changed_for_one_look_shows_at_the_end(
    change: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = stage(monkeypatch)
    states = [(job(), []), (replace(job(), **change), []), (job(), []), (WON, steps())]
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=states))
    watched(run)
    assert not run.record["end"]["limits_kept"]
    assert not run.record["failed_looks"]


def test_an_answer_the_rules_cannot_read_does_not_hide_the_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(watch, "to_thread", inline)
    run = watch.Run(Workers("database", {}, ""), "fake")
    final = replace(job(), status=JobStatus.SUCCEEDED)
    monkeypatch.setattr(watch, "read", AsyncMock(return_value=(final, steps())))
    monkeypatch.setattr(watch, "calls", Mock(side_effect=KeyError(MARKER)))
    monkeypatch.setattr(settings, "GONE_SECONDS", 0)
    monkeypatch.setattr(watch, "containers_left", lambda _: 0)
    asyncio.run(run.watch(Api(Mock(), Mock()), JobView.model_validate(job()), time.monotonic() + 5))
    assert run.record["end"]["status"] == "succeeded"
    assert run.record["failed_looks"] == {"KeyError": 2}  # the counts, and the line of them


def test_output_omits_written_text_even_if_sealing_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    written: dict[str, str] = {}

    def text(place: str) -> str:
        """A value of its own for each place, so that a failure names the one that leaked."""
        return written.setdefault(place, f"private_{len(written)}_")

    workers = Workers("database", {"CLAUDE_API_KEY": text("key")}, "")
    run = watch.Run(workers, "fake", forge.Forge("owner/name", "a" * 40, text("token")))
    run.record = good()
    run.steps = steps()
    run.steps[2].payload.update(
        content=[
            use(text("tool name"), content=text("tool input")),
            {"type": "text", "text": text("answer")},
        ],
        stop_reason=text("stop reason"),
        error_type=text("error type"),
        id=text("answer id"),
        model=text("model"),
        usage={**USAGE, text("usage name"): 1},
    )
    run.steps[9].payload["input"] = {"branch": text("branch"), "message": text("message")}
    run.steps[11].payload["input"] = {"title": text("title"), "body": text("body")}
    run.steps[12].payload["content"] = text("tool result")
    run.steps[-1].payload["result"] = "Pull request 10 " + text("last answer")
    run.sessions = session(use("Skill", skill=text("skill")), use("Bash", command=text("command")))
    run.record["calls"] = watch.calls(run.steps)
    monkeypatch.setattr(workers, "log", lambda: [{"message": text("worker log")}])
    log = [sent(worker, text("signature"), session=str(JOB)) for worker in ("one", "two")]
    monkeypatch.setattr(workers, "requests", lambda: log)
    monkeypatch.setattr(probe, "holders", lambda _: 2)
    monkeypatch.setattr(forge, "read", Mock(return_value=(good()["forge"], good()["delivery"])))
    monkeypatch.setattr(export, "hits", Mock(return_value=0))
    order: list[str] = []
    files: set[str] = set()
    published: list[str] = []

    def seal(raw: Path, certificate: Path, out: Path) -> None:
        order.append("seal")
        files.update(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*.json*"))
        raise ValueError(text("seal error"))

    def publish(work: Path, checked: Path, names: tuple[str, ...], secrets: list[str]) -> int:
        order.append("publish")
        published.extend(names)
        return 0

    def printed(checked: Path) -> list[str]:
        order.append("print")
        return []

    monkeypatch.setattr(export, "seal", seal)
    monkeypatch.setattr(export, "publish", publish)
    monkeypatch.setattr(export, "printed", printed)
    run.finish(tmp_path)
    test_delivery.finish(run, tmp_path)
    output = capsys.readouterr()
    shown = output.out + output.err + (tmp_path / "record.json").read_text()
    assert [place for place, value in written.items() if value in shown] == []
    raw = {f"raw/{name}.json" for name in ("steps", "refusals", "workers")}
    assert files == {"record.json", "raw/session-0.jsonl", *raw}
    assert order == ["seal", "publish", "print"]
    assert published == list(test_delivery.PUBLIC)  # without `raw.cms`
    assert not run.record["answer"]["names_pull_request"]
    assert run.record["thinking"] == {"before": 1, "kept": 1, "refused": 0}
    assert run.record["errors"] == [("seal", "ValueError")]


@pytest.mark.parametrize(
    ("failed", "label"),
    [
        ("steps.json", "steps file"),
        ("session-0.jsonl", "session file"),
        ("session-1.jsonl", "session file"),
        ("refusals.json", "refusals"),
        ("workers.json", "worker logs"),
    ],
)
def test_a_raw_file_that_cannot_be_written_costs_no_other(
    failed: str, label: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run = watch.Run(Mock(spec=Workers), "fake", steps=steps())
    run.sessions = {"one": b"x", "two": b"y"}
    bad: Any = object()  # neither JSON nor bytes
    if failed == "steps.json":
        run.steps = [bad]
    elif failed.startswith("session"):
        run.sessions["one" if "0" in failed else "two"] = bad
    elif failed == "refusals.json":
        run.refusals = [bad]
    workers: Any = run.workers
    workers.log.return_value = [bad] if failed == "workers.json" else []
    test_delivery.save(run, tmp_path)
    assert run.record["errors"] == [(label, "TypeError")]
    left = {path.name for path in (tmp_path / "raw").iterdir() if path.stat().st_size}
    names = ("steps.json", "session-0.jsonl", "session-1.jsonl", "refusals.json", "workers.json")
    assert left == {*names} - {failed}


def test_kill_rechecks_owner_once_and_reads_again(monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = stage(monkeypatch)
    workers: Any = run.workers
    # A broken answer names a tool too. The coding agent never got it.
    broken = {**steps()[2].payload, "request": 4, "cut": True, "withheld": True}
    run.steps = [*steps()[:4], step(5, StepKind.MODEL_RESPONSE, **broken), request(6)]
    changed = replace(job(), lease_owner="different")
    renewed = replace(job(), lease_epoch=2)  # the same worker, in another claim
    read = AsyncMock(side_effect=[(changed, run.steps), (renewed, run.steps), (job(), run.steps)])
    monkeypatch.setattr(watch, "read", read)
    for _ in range(2):
        asyncio.run(run.observe(NO_API, job()))
        assert not workers.kill_one.called and "kill" not in run.record
    asyncio.run(run.observe(NO_API, job()))
    workers.kill_one.assert_called_once_with("one")
    snapshot: Any = watch.snapshot
    snapshot.assert_called_with("two", JOB, str(JOB))
    assert run.record["kill"]["answered_seq"] == 3
    # The first worker's own call came before the kill reached it. The next one already works.
    called = (step(8, StepKind.TOOL_INTENT), step(9, StepKind.TOOL_INTENT, 2))
    run.steps = [*run.steps, step(7, StepKind.MODEL_RESPONSE, request=6), *called]
    run.after_kill(replace(job(), token_budget=1), FIRST)
    assert not run.record["kill"]["in_flight"] and not run.record["kill"]["limits_kept"]
    assert run.record["kill"]["intents"] == 1
    assert read.await_count == 3
    assert not run.record["errors"]
    for _ in range(2):  # Another owner within one claim is an error, noted once.
        asyncio.run(run.observe(NO_API, changed))
    assert run.record["errors"] == [("owner", "Changed")]


def test_preflight_refuses_each_failed_question_and_an_extra_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = good()["preflight"]
    assert probe.ready(before)
    bad: dict[str, Any] = {"workers_match": False, "wrong": ["login"]}
    for name in before:
        changed: Any = {**before, name: bad.get(name, [False, False])}
        assert not probe.ready(changed), name
    workers = Workers("database", {"CLAUDE_API_KEY": MARKER}, "")
    monkeypatch.setattr(workers, "names", lambda **kw: ["one", "two"])
    names = ["one", "two"]

    def inspect(command: str, *args: str) -> str:
        if command == "ps":
            return " ".join(names)
        return json.dumps([{"Name": "/" + n, "Config": {"Env": ["name=" + MARKER]}} for n in args])

    monkeypatch.setattr(probe, "docker_cli", inspect)
    assert probe.holders(workers) == 2
    names.append("third")
    with pytest.raises(ValueError, match="Unexpected key holders"):
        probe.holders(workers)


@pytest.mark.parametrize(
    ("answer", "name"),
    [
        ({}, None),
        ({"bot": False}, "login"),
        ({"base": MARKER}, "base commit"),
        ({"model": False}, "model"),
        ({"tokens": False}, "token count"),
    ],
)
@pytest.mark.parametrize("workers", [["two"], ["one", "two"]])
def test_a_refused_free_question_is_named_without_its_value(
    workers: list[str], answer: dict[str, Any], name: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each status is 200: only the answer itself is wrong.
    fine = dict(user=200, bot=True, base="a" * 40, page=200, model=True, count=200, tokens=True)
    repository = forge.Forge("owner/name", "a" * 40, "token")
    asked = Workers("database", {"CLAUDE_API_KEY": "key"}, "")
    env = {
        **{k.removeprefix("DELIVERY_"): v for k, v in repository.settings().items()},
        "CLAUDE_CODE_IMAGE": IMAGE,
        "WORKER_KINDS": "claude_code",
        "ANTHROPIC_BASE_URL": asked.provider_url,
        "ANTHROPIC_API_KEY": "key",
        "SANDBOX_DENY_NETWORKS": "agent-runtime_default,agent-runtime_lab,agent-runtime_models",
        "LEASE_SECONDS": str(settings.LEASE_SECONDS),
        "HEARTBEAT_SECONDS": str(settings.HEARTBEAT_SECONDS),
        "TRACKER_URL": "",
    }

    def docker_cli(command: str, *args: str) -> str:
        if command == "exec":
            return json.dumps({**fine, **(answer if args[0] in workers else {}), "refusals": []})
        config = {"Env": [f"{k}={v}" for k, v in env.items()]}
        return json.dumps([{"Image": "image", "Config": config} for _ in args])

    monkeypatch.setattr(asked, "names", lambda: ["one", "two"])
    monkeypatch.setattr(probe, "docker_cli", docker_cli)
    record = good()
    record["preflight"] = probe.check(asked, repository, [])
    assert record["preflight"]["workers_match"]  # what was wrong is an answer, not a setting
    assert record["preflight"]["wrong"] == ([name] if name else [])
    refused = verdicts.judge(record)["submission"]
    assert refused == ([f"Both workers did not pass every check: {name}."] if name else [])
    assert MARKER not in json.dumps(record)


def ready_run(monkeypatch: pytest.MonkeyPatch) -> tuple[watch.Run, AsyncMock]:
    """A run whose free questions all pass, and the submission it would make."""
    workers = Workers("database", {"CLAUDE_API_KEY": secrets.token_urlsafe(32)}, "")
    run = watch.Run(workers, "fake", forge.Forge("owner/name", "a" * 40, secrets.token_hex(20)))
    run.record["key"] = r.Key(holders_before=-1, holders_after=-1, hits=-1)
    monkeypatch.setattr(workers, "requests", lambda: [])
    monkeypatch.setattr(test_delivery, "docker_cli", lambda *_: "image")
    monkeypatch.setattr(probe, "check", lambda *_: good()["preflight"])
    monkeypatch.setattr(probe, "holders", Mock(side_effect=[OSError(MARKER), 2, 2]))
    submit = AsyncMock()
    monkeypatch.setattr(run, "submit", submit)
    return run, submit


@pytest.mark.parametrize(("seconds", "posts"), [(0, 1), (290, 1), (310, 0)])
def test_nothing_is_submitted_after_a_slow_set_up(
    seconds: int, posts: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, submit = ready_run(monkeypatch)
    run.began = time.monotonic() - seconds
    test_delivery.run_job(run)
    assert submit.await_count == posts
    assert run.record["errors"] == ([] if posts else [("setup", "TooSlow")])
    assert "submission" not in run.record  # so its line fails, with no POST behind it


@pytest.mark.parametrize("failures", [0, 2, 3])
def test_gitea_is_read_up_to_three_times_and_the_answer_apart(
    failures: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = ready_run(monkeypatch)
    run.steps = steps()
    whole = (good()["forge"], good()["delivery"])
    read = Mock(side_effect=[*[httpx2.ReadTimeout(MARKER)] * failures, whole])
    monkeypatch.setattr(forge, "read", read)
    run.finish(tmp_path)
    assert read.call_count == min(failures + 1, 3)
    assert {call.args[-1] for call in read.call_args_list} == {tmp_path}
    assert run.record["key"]["holders_after"] == 2
    lost = failures == 3
    assert run.record["errors"] == ([("forge", "ReadTimeout")] if lost else [])
    assert ("delivery" in run.record) is not lost
    assert run.record["answer"] == {"characters": 14, "names_pull_request": not lost}


def finished(run: watch.Run, folder: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """`finish` on the good record, with real files and scans. Returns `checked`."""
    monkeypatch.setattr(run.workers, "log", lambda: [])
    work, partial = folder / "work", folder / "partial"
    work.mkdir()
    partial.mkdir()
    (partial / "raw.cms").write_bytes(b"sealed")
    test_delivery.finish(run, work)
    return folder / "checked"


@pytest.mark.parametrize(
    ("case", "files", "kept"),
    [
        ("whole", {"record.json", "raw.cms", "SHA256SUMS"}, False),
        # Without the final raw files it is the only copy of them that leaves the runner.
        ("no seal", {"record.json", "SHA256SUMS"}, True),
        ("no publish", None, True),
        # A hit withholds the sealed raw files, this copy of them too.
        ("hit", {"record.json", "SHA256SUMS"}, False),
    ],
)
def test_the_partial_copy_stays_only_while_it_is_the_last_one_and_clean(
    case: str,
    files: set[str] | None,
    kept: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run, _ = ready_run(monkeypatch)
    run.record = good()
    if case == "hit":
        run.refusals = [run.workers.env["CLAUDE_API_KEY"]]
    if case in ("no seal", "no publish"):
        failing = Mock(side_effect=subprocess.TimeoutExpired("openssl", 90))
        monkeypatch.setattr(export, case.removeprefix("no "), failing)
    checked = finished(run, tmp_path, monkeypatch)
    published = {path.name for path in checked.iterdir()} if checked.exists() else None
    assert published == files
    assert (tmp_path / "partial" / "raw.cms").exists() is kept
    failed = [(case.removeprefix("no "), "TimeoutExpired")] if case.startswith("no ") else []
    assert run.record["errors"] == failed


def test_the_job_runs_with_a_folder_for_its_partial_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = ready_run(monkeypatch)
    folders = []
    monkeypatch.setattr(settings, "RECORDS", tmp_path)
    monkeypatch.setattr(test_delivery, "run_job", lambda run: folders.append(run.partial))
    monkeypatch.setattr(run, "finish", lambda work: None)
    monkeypatch.setattr(test_delivery, "finish", lambda run, work: run.record.update(good()))
    test_delivery.test_delivery(run)
    # Beside `work`, which is scanned whole, and `checked`.
    assert folders == [tmp_path / "fake" / "partial"]
    assert (tmp_path / "fake" / "work").is_dir()


@pytest.mark.parametrize("which", ["key", "token"])
def test_a_secret_in_the_record_never_reaches_the_log(
    which: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run, _ = ready_run(monkeypatch)
    run.record = good()
    assert run.repository
    secret = run.workers.env["CLAUDE_API_KEY"] if which == "key" else run.repository.token
    run.record["run"]["image"] = secret
    checked = finished(run, tmp_path, monkeypatch)
    printed = capsys.readouterr()
    leaked = secret in printed.out + printed.err
    assert not leaked
    lines = printed.out.splitlines()
    assert [line.split()[0] for line in lines] == list(verdicts.judge(good()))
    assert run.record["errors"] == [("publish", "ValueError"), ("print", "ValueError")]
    # Nothing is published, and the sealed copy so far is withheld as after any other hit.
    assert not checked.exists() and not (tmp_path / "partial").exists()


def test_the_verdicts_come_before_a_clean_record(capsys: pytest.CaptureFixture[str]) -> None:
    test_delivery.report(good(), [secrets.token_hex(20)])
    *lines, record = capsys.readouterr().out.splitlines()
    assert lines == [f"{line} PASS" for line in verdicts.judge(good())]
    assert json.loads(record)["submission"]["posts"] == 1


@pytest.mark.parametrize(
    ("provider", "url"),
    [("fake", "http://fake-provider:8000"), ("claude", "https://api.anthropic.com")],
)
def test_the_workers_call_the_runs_own_provider(
    provider: str, url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_CHECK_PROVIDER", provider)
    monkeypatch.setenv("CLAUDE_CODE_CHECK_MODEL", settings.MODEL)
    monkeypatch.setenv("CLAUDE_API_KEY", "not-a-real-key")
    asked: dict[str, Any] = {}
    made = Mock(spec=Workers, env={})

    @contextmanager
    def started(*_: Any, **chosen: Any) -> Iterator[Any]:
        asked.update(chosen)
        yield made

    monkeypatch.setattr(conftest, "started", started)
    monkeypatch.setattr(conftest, "image_present", lambda: True)
    marks: list[float] = []
    monkeypatch.setattr(forge, "start", lambda: marks.append(time.monotonic()))
    monkeypatch.setattr(forge, "set_up", lambda name: forge.Forge(name, "a" * 40, "token"))
    before = time.monotonic()
    session = inspect.unwrap(conftest.delivery)("database", "fake")
    run = next(session)
    session.close()
    assert asked["provider_url"] == url
    # Compose takes the last file that sets it.
    text = "".join(path.read_text() for path in asked["files"])
    assert re.findall(r"^ +ANTHROPIC_BASE_URL: (\S+)$", text, re.M)[-1] == url
    made.up.assert_called_once_with(settings.WORKERS)
    # From the fixture's own begin, so that Gitea's start counts.
    assert before <= run.began <= marks[0]
    assert run.provider == provider and not run.record["errors"]


@pytest.mark.parametrize(
    "found",
    [
        {"before": 0, "kept": 0, "refused": 0},  # the scenario lost its thinking
        {"before": 4, "kept": 3, "refused": 0},
        {"before": 4, "kept": 4, "refused": 1},
        None,
    ],
)
def test_earlier_thinking_has_to_come_back_on_the_fake(found: r.Thinking | None) -> None:
    record = good()
    del record["thinking"]
    if found:
        record["thinking"] = found
    text = "The resumed session did not send all earlier thinking back as it was."
    assert [each for each in verdicts.judge(record).values() if each] == [[text]]
    # On the API nothing shows what a request held: the run is not judged by it.
    record["run"]["provider"] = "claude"
    assert not any(verdicts.judge(record).values())


def test_a_cut_answer_after_the_kill_is_no_answer() -> None:
    record = good()
    (whole,) = (c for c in record["calls"] if c["epoch"] == 2 and c["status"] == 200)
    whole["cut"] = True
    text = "The claim after the kill has no successful answer."
    assert [each for each in verdicts.judge(record).values() if each] == [[text]]


def sent(client: str, *signatures: str, session: str = "ours", status: int = 200) -> dict[str, Any]:
    """One request in the fake provider's log, with these thinking blocks from earlier turns."""
    turns = [
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "", "signature": signature},
                {"type": "tool_use", "id": signature, "name": "Bash", "input": {}},
            ],
        }
        for signature in signatures
    ]
    messages = [{"role": "user", "content": "Build it"}, *turns]
    return {
        "client": client, "session_id": session, "status": status, "body": {"messages": messages},
    }  # fmt: skip


@pytest.mark.parametrize(
    ("after", "kept"),
    [
        (("a", "b", "c"), 3),
        (("a", "b", "c", "d"), 3),
        (("a", "b"), 2),
        (("b", "c"), 0),
        (("a", "x", "c"), 1),
        ((), 0),
    ],
)
def test_thinking_is_compared_between_the_two_requests_around_the_kill(
    after: tuple[str, ...], kept: int
) -> None:
    log = [
        sent("other job", "z", session="theirs"),
        sent("one"),
        sent("one", "a"),
        sent("one", "a", "b", "c"),
        sent("other job", "z", session="theirs", status=400),
        sent("two", *after),
        sent("two", "a", "b", "c", "d"),
    ]
    assert watch.thinking(log, "ours") == {"before": 3, "kept": kept, "refused": 0}
    log[-1]["status"] = 400
    assert watch.thinking(log, "ours")["refused"] == 1
    # The kill was the end of it.
    assert watch.thinking(log[:5], "ours") == {"before": 3, "kept": 0, "refused": 0}
    assert watch.thinking([], "ours") == {"before": 0, "kept": 0, "refused": 0}


@pytest.mark.parametrize("provider", ["fake", "claude"])
def test_only_the_fake_is_asked_what_a_request_held(provider: str) -> None:
    workers = Mock(spec=Workers)
    workers.requests.return_value = [sent("one", "a", session=str(JOB))]
    run = watch.Run(workers, provider, steps=steps())
    run.finish(Path())
    assert workers.requests.call_count == (provider == "fake")
    assert ("thinking" in run.record) == (provider == "fake")
