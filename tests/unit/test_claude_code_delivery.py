"""The delivery run on stored shapes, with neither a stack nor a provider: verdicts and session."""

import json
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest

from claude_code_delivery import record as r
from claude_code_delivery import settings, verdicts, watch
from lab.conftest import GITEA_URL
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
        lease_expires_at=NOW + timedelta(seconds=30),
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
            lease_left=20,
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


def test_tokens_that_only_the_iterations_show_cost_the_highest_rate() -> None:
    (answer,) = (c for c in good()["calls"] if c["seq"] == 2)
    named = verdicts.cost([answer], stopped=False)["reported_usd"]
    total = sum(answer["usage"].values())
    for iterations, more in ((total - 1, 0), (total, 0), (total + 7, 7)):
        answer["usage"]["iterations"] = iterations
        reported = verdicts.cost([answer], stopped=False)["reported_usd"]
        assert reported == pytest.approx(named + more * 10 / 1e6)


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


def test_a_call_keeps_what_was_sent_reserved_and_counted() -> None:
    sent = request(2, used=9)
    sent.payload.update(request=7, max_tokens_asked=70, reserved=5)
    answer = step(
        3,
        StepKind.MODEL_RESPONSE,
        request=2,
        status=200,
        stop_reason="tool_use",
        tokens=25,
        # The provider's counts of the iterations can add up to more than the four.
        usage={**USAGE, "iterations": 25, "cache_read_input_tokens": None, "service_tier": "any"},
        content=[{"type": "text"}, use("Bash"), use(MARKER)],
    )
    (call,) = watch.calls([sent, answer])
    assert call == r.Call(
        seq=2,
        epoch=1,
        number=7,
        input_bound=30,
        max_tokens=50,
        max_tokens_asked=70,
        reserved=5,
        tokens_used=9,
        answered=True,
        status=200,
        stop_reason="tool_use",
        error_type=None,
        tokens=25,
        cut=False,
        withheld=False,
        usage=dict(input_tokens=3, output_tokens=4, cache_creation_input_tokens=2, iterations=25),
        tools=["Bash", "other"],
    )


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
        "kill.lease_left": 0,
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


@pytest.mark.parametrize("name", ["in_flight", "intents", "limits_kept", "lease_left"])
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
    intent = step(20, StepKind.TOOL_INTENT, 3, name=MARKER, operation_id="a")
    (unknown,) = watch.operations([intent])
    assert unknown == r.Operation(
        seq=20, epoch=3, operation_id="a", name="other", results=0, ok=False
    )
    record["operations"].append({**first, "operation_id": "c"})  # another push that worked
    assert verdicts.judge(record)["forge"]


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
    """Calls of one message, all of them written before the first result."""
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
    # Bash always says whether the command failed. Without that nothing says that it passed.
    assert not passes(*ran("t", error=None), *PUSHED)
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
    assert passes(*tested, *together(PUSHED, failed))


def test_calls_of_one_message_are_dated_by_their_results() -> None:
    tested = [*wrote("w"), *ran("t")]
    assert passes(*tested, *together(PUSHED, wrote("x")))
    assert not passes(*tested, *together(wrote("x"), PUSHED))
    assert passes(*together(wrote("w"), ran("t"), PUSHED))
    assert not passes(*together(ran("t"), wrote("w"), PUSHED))


def test_a_call_after_the_result_of_an_earlier_one_of_its_message_is_dated_the_same() -> None:
    # The test's result stands before the other calls of its message.
    (edit, edited), (push, pushed) = wrote("x"), PUSHED
    assert passes(*wrote("w"), *ran("t"), edit, push, pushed, edited)
    assert not passes(*wrote("w"), *ran("t"), edit, push, edited, pushed)
    # Call, result, call, result.
    assert passes(*ran("t"), *PUSHED)
    assert not passes(*wrote("x"), *PUSHED)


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
    # Only Bash runs a command, whatever the input of another tool says.
    other = use("Read", command=command)
    assert watch.activity(session(other, result()))[0]["runs"] == 0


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
    # A `cd` and the edit in one message: the shell moved after the line of the call.
    call, end = wrote("w", "../report.pl")
    assert not passes(*ran("t"), call, *in_copy(end), *PUSHED)
    call, end = wrote("w", "report.pl")
    assert passes(*ran("t"), call, {**end, "cwd": "/scratch"}, *PUSHED)


def test_a_script_that_was_only_read_needs_no_new_test() -> None:
    assert passes(*ran("t"), *wrote("w", tool="Read"), *PUSHED)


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
    for other in (use("Skill", skill=MARKER), use("Bash", skill="app-builder")):
        assert not watch.activity(session(other, result()))[1]


def test_a_session_file_is_read_around_a_half_written_line_and_other_entries() -> None:
    other = b'{"type": "summary"}\n{"type": "user", "message": {"content": "text"}}\n'
    used = session(use("Skill", skill="app-builder"), result(error=None))["one"]
    # At the end while the agent writes. In the middle after its container was killed.
    for data in (other + used + b'{"type": "assis', b'{"type": "assis\n' + other + used):
        assert watch.activity({"one": data})[1] == ["app-builder"]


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
        ("Opened [the PR](http://gitea:3000/owner/name/pulls/1).", True),
        ("Opened http://gitea:3000/owner/name/pulls/12", False),
        (f"Opened {GITEA_URL}/owner/name/pulls/1", True),  # As Gitea names itself.
        ("Opened /owner/name/pulls/1", True),
        ("Opened [it](/owner/name/pulls/1)", True),
        ("PR:http://gitea:3000/owner/name/pulls/1", True),
        # The same path on another forge.
        ("Opened https://elsewhere.invalid/owner/name/pulls/1", False),
        ("Opened http://gitea:3001/owner/name/pulls/1", False),
        ("Opened http://gitea:3000.elsewhere.invalid/owner/name/pulls/1", False),
        ("Opened http://elsewhere.invalid/http://gitea:3000/owner/name/pulls/1", False),
        ("Opened elsewhere/owner/name/pulls/1", False),
        ("Opened http://[::1]/owner/name/pulls/1", False),
        ("Opened http://elsewhere./owner/name/pulls/1", False),
        ("Opened http://elsewhere-/owner/name/pulls/1", False),
        ("Opened http://elsewhere:/owner/name/pulls/1", False),
        ("Opened http://gitea/owner/name/pulls/1", False),
        ("Opened http://127x0.0.1:3000/owner/name/pulls/1", False),
        # The same number in another repository.
        ("Opened https://example.invalid/someone/other/pulls/1", False),
        ("Opened http://gitea:3000/co-owner/name/pulls/1", False),
        ("Opened http://gitea:3000/owner/name/other/pulls/1", False),
        ("Opened /pulls/1", False),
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
    assert watch.names_pull(answer, 1, "owner/name") is named
    assert not watch.names_pull(answer, None, "owner/name")


def test_a_dot_in_the_repository_is_only_a_dot() -> None:
    address = "http://gitea:3000/owner/{}/pulls/1"
    assert watch.names_pull(address.format("na.me"), 1, "owner/na.me")
    assert not watch.names_pull(address.format("naxme"), 1, "owner/na.me")


@pytest.mark.parametrize("mark", ["*", "_"])
def test_a_long_run_of_marks_in_the_answer_is_read_at_once(mark: str) -> None:
    """The model writes the answer. A pattern that can split the run in many ways takes seconds."""
    answer = "Pull request" + mark * 4000 + " none"
    started = time.perf_counter()
    assert not watch.names_pull(answer, 1, "owner/name")
    assert time.perf_counter() - started < 1
