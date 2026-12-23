"""The switched-off list stays true to the code; its judge counts only the named failure.

A switched-off run proves a test can fail only if the edit still lands and
the test fails on the assertion that guards the mechanism: not on a setup
error, not on another assertion, and not by never running.

An entry on the Claude API gets the key and costs money. So what starts it,
what its run may spend, what its edit does and how its record is judged are
all checked here, on made-up records, before any such run.
"""

import contextlib
import copy
import importlib.util
import io
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from claude_code_delivery import settings as delivery
from runtime.store.status import FINAL_STATUSES, JobStatus
from runtime.store.steps import Step, StepKind
from runtime.worker.replay import replay

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "switched_off.py"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("switched_off", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses look the module up while the class body runs.
    sys.modules["switched_off"] = module
    spec.loader.exec_module(module)
    return module


switched_off = load()


def test_every_edit_matches_once_and_still_compiles_and_every_test_exists() -> None:
    assert switched_off.check() == []


WORKFLOW = (ROOT / ".github/workflows/manual-runs.yml").read_text()
options = switched_off.options


def test_the_workflow_offers_exactly_the_listed_runs() -> None:
    assert options(WORKFLOW, "switched_off") == list(switched_off.ENTRIES)
    assert "switched-off" in options(WORKFLOW, "suite")
    assert "switched-off-rehearsal" in options(WORKFLOW, "suite")
    assert "switched-off-all" in options(WORKFLOW, "suite")
    coding = ["claude-code", "claude-code-delivery", "claude-code-alone"]
    assert options(WORKFLOW, "suite")[-3:] == coding
    assert delivery.MODEL in options(WORKFLOW, "model")


def test_an_edit_whose_text_is_not_unique_is_refused(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\nx = 1\n")
    with pytest.raises(ValueError, match="2 times"):
        switched_off.edited(switched_off.Edit("a.py", "x = 1\n", "x = 2\n"), tmp_path)


NODE = "tests/unit/test_x.py::test_y"
ENTRY = switched_off.SwitchedOff(
    issue=1,
    what="w",
    edits=(),
    stack="up",
    expect=(switched_off.Expect(NODE, "total <= BUDGET"),),
)


def junit(tmp_path: Path, case: str) -> Path:
    path = tmp_path / "junit.xml"
    path.write_text(
        '<testsuites><testsuite name="pytest">'
        f'<testcase classname="tests.unit.test_x" name="test_y">{case}</testcase>'
        "</testsuite></testsuites>"
    )
    return path


@pytest.mark.parametrize(
    ("case", "verdict"),
    [
        ('<failure message="AssertionError: assert 9 &lt;= 5">&gt;   assert total &lt;= BUDGET'
         "</failure>", "ok"),
        ('<failure message="AssertionError">assert job.status == "failed"</failure>', "WRONG"),
        # The named assertion only as context: pytest prints the source above
        # the failing line, which it marks with ">".
        ('<failure message="AssertionError: assert 1 == 2">'
         "    assert total &lt;= BUDGET\n&gt;   assert job.status == 2</failure>", "WRONG"),
        ('<error message="fixture failed">stack never came up</error>', "WRONG"),
        ('<skipped message="no stack" />', "WRONG"),
        ("", "WRONG"),
    ],
    ids=["named-failure", "other-assertion", "named-only-as-context", "error", "skipped", "passed"],
)  # fmt: skip
def test_only_a_failure_on_the_named_assertion_counts(
    tmp_path: Path, case: str, verdict: str
) -> None:
    lines = switched_off.judge(ENTRY, switched_off.outcomes(junit(tmp_path, case)))
    assert [line.split(":")[0] for line in lines] == [verdict]


@pytest.mark.parametrize("style", ["long", "short", "auto"])
def test_only_an_assertion_failure_counts_in_pytest_xml(tmp_path: Path, style: str) -> None:
    source = """import traceback
import pytest

def test_assertion():
    total, BUDGET = 2, 1
    assert total <= BUDGET

def test_error():
    assert int("total <= BUDGET") == 2

def test_cleanup():
    try:
        assert int("bad") == 2
    finally:
        assert False, "cleanup"

def test_quoted():
    try:
        assert int("oops") == 3
    except ValueError:
        assert False, traceback.format_exc()

def test_caller():
    def inner():
        assert 1 == 2
    assert inner()

def test_missing():
    with pytest.raises(ValueError):
        pass
"""
    (tmp_path / "test_sample.py").write_text(source)
    report = tmp_path / "result.xml"
    result = subprocess.run(  # noqa: S603 - a fixed synthetic test
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-c",
            "/dev/null",
            "--rootdir",
            str(tmp_path),
            f"--tb={style}",
            f"--junitxml={report}",
            "test_sample.py",
        ],
        cwd=tmp_path,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 1
    found = switched_off.outcomes(report)
    assert [status for status, _ in found.values()] == ["failed"] * 6
    assert "assert 2 <= 1" in found["test_sample.py::test_assertion"][1].message
    error = switched_off.Expect("test_sample.py::test_error", 'assert int("total <= BUDGET") == 2')
    assert switched_off.judge(replace(ENTRY, expect=(error,)), found)[0].startswith("WRONG")
    earlier = replace(
        ENTRY,
        expect=(
            switched_off.Expect("test_sample.py::test_cleanup", 'assert int("bad") == 2'),
            switched_off.Expect("test_sample.py::test_caller", "assert inner()"),
        ),
    )
    assert all(line.startswith("WRONG") for line in switched_off.judge(earlier, found))
    clause = switched_off.Expect("test_sample.py::test_cleanup", "cleanup", by_message=True)
    assert switched_off.judge(replace(ENTRY, expect=(clause,)), found)[0].startswith("ok")
    source_line = switched_off.Expect("test_sample.py::test_assertion", "total <= BUDGET")
    [real] = switched_off.judge(replace(ENTRY, expect=(source_line,)), found)
    assert real.startswith("WRONG" if style == "short" else "ok")
    quoted = switched_off.Expect("test_sample.py::test_quoted", 'assert int("oops") == 3')
    assert switched_off.judge(replace(ENTRY, expect=(quoted,)), found)[0].startswith("WRONG")
    missing = switched_off.Expect("test_sample.py::test_missing", "pytest.raises(ValueError)")
    entry = replace(ENTRY, expect=(missing,))
    [line] = switched_off.judge(entry, found)
    # The short traceback omits the marker for the statement that failed.
    assert line.startswith("WRONG" if style == "short" else "ok")
    other = switched_off.Failure("AssertionError", "with pytest.raises(ValueError):")
    wrong = {missing.node: ("failed", other)}
    assert switched_off.judge(entry, wrong)[0].startswith("WRONG")


def test_check_refuses_undefined_names_and_a_failed_linter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "sample.py").write_text("x = 1\n")

    def check(expression: str) -> list[str]:
        edit = switched_off.Edit("src/sample.py", "1", expression)
        entry = replace(ENTRY, stack="none", edits=(edit,), expect=())
        monkeypatch.setattr(switched_off, "ENTRIES", {"sample": entry})
        return list(switched_off.check(tmp_path))

    assert check("len([])") == []
    [problem] = check("unknown_value  # noqa: F821")
    assert "sample: src/sample.py" in problem and "unknown_value" in problem

    def missing(*args: Any, **kwargs: Any) -> None:
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", missing)
    [problem] = check("len([])")
    assert "Ruff" in problem


def test_a_test_that_did_not_run_is_wrong(tmp_path: Path) -> None:
    other = junit(tmp_path, "").read_text().replace("test_y", "test_z")
    (tmp_path / "junit.xml").write_text(other)
    lines = switched_off.judge(ENTRY, switched_off.outcomes(tmp_path / "junit.xml"))
    assert lines == [f"WRONG: {NODE}: not run, expected failed on 'total <= BUDGET'"]


def test_a_test_expected_to_pass_must_pass(tmp_path: Path) -> None:
    entry = switched_off.SwitchedOff(
        issue=1, what="w", edits=(), stack="up", expect=(switched_off.Expect(NODE, None, "r"),)
    )
    passed = switched_off.judge(entry, switched_off.outcomes(junit(tmp_path, "")))
    failed = switched_off.judge(
        entry, switched_off.outcomes(junit(tmp_path, '<failure message="x">x</failure>'))
    )
    assert passed[0].startswith("ok") and failed[0].startswith("WRONG")


def test_a_name_outside_the_list_is_refused_before_anything_changes() -> None:
    done = subprocess.run(  # noqa: S603 - fixed command
        [sys.executable, str(SCRIPT), "run", "rm -rf /"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert done.returncode == 2
    assert "not a switched-off run" in done.stderr


# An entry on the Claude API

NAME = "thinking-signature-changed"
KEYED = switched_off.ENTRIES[NAME]
# The entries of the intent write in the kill runs, on the Claude API and the fake provider.
DUPLICATES = "intent-write-off-kills-claude"
KILLS_KEYED = switched_off.ENTRIES[DUPLICATES]
KILLS_FAKE = switched_off.ENTRIES["intent-write-off-kills"]
SENT, ANSWERED, REFUSED = switched_off.SENT, switched_off.ANSWERED, switched_off.REFUSED


def test_each_entry_on_the_claude_api_is_bounded() -> None:
    """Each by its own bound: the kill runs' here, the long-job harness's in its rules."""
    keyed = {name: e for name, e in switched_off.ENTRIES.items() if e.provider == "claude"}
    assert list(keyed) == [NAME, DUPLICATES, "long-notices-dropped"]
    assert (KEYED.model, KEYED.stack, KEYED.runs) == ("claude-fable-5-2", "kills", 5)
    assert KEYED.runs * switched_off.kill_rules().TOKEN_BUDGET == switched_off.KEYED_TOKEN_BOUND
    assert KEYED.record == switched_off.Refusals(test="failpoint after_tool_ran", at_least=3)
    assert switched_off.bound_problem(KEYED, KEYED.model) is None
    # The recorded run of the intent write: 5 jobs on Haiku (ADR 0039).
    assert (KILLS_KEYED.model, KILLS_KEYED.stack, KILLS_KEYED.runs) == (
        "claude-haiku-5-5",
        "kills",
        5,
    )
    assert (
        KILLS_KEYED.runs * switched_off.kill_rules().TOKEN_BUDGET == switched_off.KEYED_TOKEN_BOUND
    )
    assert KILLS_KEYED.record == switched_off.Duplicates(
        test="failpoint after_tool_ran", at_least=3
    )
    long = keyed["long-notices-dropped"]
    rules = switched_off.long_job_rules()
    assert (long.model, long.stack, long.runs) == ("claude-haiku-5-5", "long", 2)
    assert long.record == switched_off.Verdicts(control="PASS", fires=("R7", "R8", "R9"))
    assert rules.LONG_KEYED_TOKEN_BOUND == 15_000_000
    # Each model the entry runs on has a bound, and the entry's two jobs fit it.
    assert switched_off.models(long) == ("claude-haiku-5-5", "claude-sonnet-5-5")
    for model in switched_off.models(long):
        assert switched_off.bound_problem(long, model) is None
        assert long.runs * rules.SHORT.budget_cap <= rules.token_bound(model)
    for other in ("claude-opus-5-5", "", None):
        assert switched_off.bound_problem(long, other) == rules.NO_BOUND


IN_THE_CALL = KEYED.expect[0]
RANDOM_KILLS = replace(
    IN_THE_CALL, node="tests/kills/test_kill_runs.py::test_jobs_survive_a_kill_at_a_random_time"
)


@pytest.mark.parametrize(
    ("changed", "problem"),
    [
        (replace(KEYED, model="claude-haiku-5-5-x"), "the workflow offers no model"),
        (replace(KEYED, model=None), "the workflow offers no model None"),
        (replace(KEYED, stack="chaos"), "a run on the Claude API uses the kills or the long stack"),
        # The long stack on the Claude API is the long-job harness's, judged by two jobs.
        (replace(KEYED, stack="long"), "the long stack is judged by `Verdicts`"),
        (replace(KEYED, record=None), "is judged by its record"),
        (replace(KEYED, provider="fake"), "the fake provider takes no model"),
        (replace(KEYED, runs=6), "6 jobs may spend 300000 tokens, over 250000"),
        (replace(KEYED, runs=0), "`runs` is 0, not 1 to 40"),
        (replace(KEYED, runs=41), "`runs` is 41, not 1 to 40"),
        (
            replace(KEYED, expect=(replace(IN_THE_CALL, node="tests/chaos/test_kills.py::x"),)),
            "the kills stack runs tests/kills only",
        ),
        (replace(KEYED, expect=(RANDOM_KILLS,)), "is not the one test's"),
        (replace(KEYED, expect=(IN_THE_CALL, RANDOM_KILLS)), "is not the one test's"),
        (
            replace(KEYED, record=switched_off.Refusals("failpoint after_tool_intent", 3)),
            "is not the one test's",
        ),
        (replace(KEYED, record=switched_off.Refusals("random kills", 3)), "is not the one test's"),
        (
            replace(KEYED, record=switched_off.Refusals("failpoint after_tool_ran", 6)),
            "`at_least` is 6, not 1 to 5",
        ),
        (
            replace(KEYED, record=switched_off.Refusals("failpoint after_tool_ran", 0)),
            "`at_least` is 0, not 1 to 5",
        ),
        (
            replace(switched_off.ENTRIES["budget-off"], runs=5),
            "`runs` and `record` are for an entry of the kills stack, or of the long-job"
            " harness on the Claude API",
        ),
    ],
)
def test_an_entry_that_may_not_get_the_key_is_refused_by_the_check(
    changed: Any, problem: str
) -> None:
    assert switched_off.run_problems(KEYED) == []
    assert any(problem in found for found in switched_off.run_problems(changed))


def test_the_check_needs_the_counts_the_judge_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """A count renamed in the kill runs would otherwise be missed in the run that costs money."""
    rules = switched_off.kill_rules()
    monkeypatch.setattr(rules, "thinking_record", lambda runs: {SENT: 0, ANSWERED: 0})
    monkeypatch.setattr(switched_off, "kill_rules", lambda root=ROOT: rules)
    assert any(REFUSED in found for found in switched_off.run_problems(KEYED))


STOPPED = "failpoint after_tool_ran"


@pytest.mark.parametrize(
    ("changed", "problem"),
    [
        (replace(KILLS_KEYED, runs=6), "6 jobs may spend 300000 tokens, over 250000"),
        (replace(KILLS_KEYED, runs=0), "`runs` is 0, not 1 to 40"),
        (replace(KILLS_KEYED, runs=41), "`runs` is 41, not 1 to 40"),
        (replace(KILLS_KEYED, record=None), "is judged by its record"),
        (replace(KILLS_KEYED, record=switched_off.Verdicts()), "judged by `Refusals` or"),
        (replace(KILLS_KEYED, model="claude-haiku-5-5-x"), "the workflow offers no model"),
        (
            replace(
                KILLS_KEYED, expect=(replace(IN_THE_CALL, node="tests/chaos/test_kills.py::x"),)
            ),
            "the kills stack runs tests/kills only",
        ),
        (replace(KILLS_KEYED, expect=(RANDOM_KILLS,)), "is not the one test's"),
        (
            replace(KILLS_KEYED, record=switched_off.Duplicates("failpoint after_tool_intent", 3)),
            "is not the one test's",
        ),
        (
            replace(KILLS_KEYED, record=switched_off.Duplicates(STOPPED, 6)),
            "`at_least` is 6, not 1 to 5",
        ),
        (
            replace(KILLS_KEYED, record=switched_off.Duplicates(STOPPED, 0)),
            "`at_least` is 0, not 1 to 5",
        ),
        # On the fake provider every job shows the duplicate, and no other record judges it.
        (
            replace(KILLS_FAKE, record=switched_off.Duplicates(STOPPED, 3)),
            "on the fake provider every job shows the duplicate: `at_least` is 3, not 5",
        ),
        (
            replace(KILLS_FAKE, record=switched_off.Refusals(STOPPED, 3)),
            "the kills stack is judged by `Duplicates`, or by its tests alone",
        ),
        # The kill runner refuses a run of no jobs, with or without a record.
        (replace(KILLS_FAKE, runs=0, record=None), "`runs` is 0, not 1 to 40"),
        (
            replace(
                switched_off.ENTRIES["intent-write-off-chaos"], runs=5, record=KILLS_FAKE.record
            ),
            "`runs` and `record` are for an entry of the kills stack",
        ),
    ],
)
def test_an_entry_judged_by_its_duplicates_that_does_not_fit_is_refused_by_the_check(
    changed: Any, problem: str
) -> None:
    assert switched_off.run_problems(KILLS_KEYED) == []
    assert switched_off.run_problems(KILLS_FAKE) == []
    assert any(problem in found for found in switched_off.run_problems(changed))


def test_the_check_needs_the_counts_the_duplicates_judge_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rules = switched_off.kill_rules()
    monkeypatch.setattr(rules, "failpoint_record", lambda runs, fired: {"failpoint_fired": 0})
    monkeypatch.setattr(switched_off, "kill_rules", lambda root=ROOT: rules)
    assert any(switched_off.DUPLICATED in found for found in switched_off.run_problems(KILLS_FAKE))


# The edit of the entry

THINKING = {"type": "thinking", "thinking": "", "signature": "EuYBCkYIBxgC"}
SECOND = {"type": "thinking", "thinking": "", "signature": "Aq8xEuYB"}
UNTOUCHED = [
    {"type": "thinking", "thinking": ""},
    {"type": "thinking", "thinking": "", "signature": ""},
    {"type": "thinking", "thinking": "", "signature": None},
    {"type": "redacted_thinking", "data": "EuYB"},
    {"type": "text", "text": "Done.", "signature": "EuYB"},
    {"type": "tool_use", "id": "toolu_2", "name": "create_issue", "input": {"signature": "EuYB"}},
]


def stored_steps() -> list[Step]:
    def step(seq: int, kind: StepKind, payload: dict[str, Any]) -> Step:
        return Step(UUID(int=1), seq, kind, payload, 1, datetime(2026, 11, 21, tzinfo=UTC))

    read = {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "ci.log"}}
    return [
        step(1, StepKind.MODEL_RESPONSE, {"content": [THINKING, read], "stop_reason": "tool_use"}),
        step(
            2,
            StepKind.TOOL_RESULT,
            {"tool_use_id": "toolu_1", "content": "1 failed", "is_error": False},
        ),
        step(
            3,
            StepKind.MODEL_RESPONSE,
            {"content": [SECOND, *UNTOUCHED], "stop_reason": "tool_use"},
        ),
    ]


def test_the_edit_changes_the_first_character_of_each_signature_and_nothing_else() -> None:
    """The lines the entry puts into the worker, run on a conversation rebuilt from steps.

    An edit that changed nothing would let every job pass, and the run
    would report that the API answered a changed block.
    """
    (edit,) = KEYED.edits
    assert edit.new.startswith(edit.old)
    names: dict[str, Any] = {
        "replay": replay,
        "spec": SimpleNamespace(prompt="Read ci.log."),
        "steps": copy.deepcopy(stored_steps()),
    }
    exec(textwrap.dedent(edit.new), names)  # noqa: S102 - the list's own text
    changed = names["state"].messages
    plain = replay("Read ci.log.", copy.deepcopy(stored_steps())).messages
    assert changed[1]["content"][0]["signature"] == "AuYBCkYIBxgC"
    # A signature that starts with the character the others are given gets another.
    assert changed[3]["content"][0]["signature"] == "Bq8xEuYB"
    assert changed[3]["content"][1:] == UNTOUCHED
    changed[1]["content"][0]["signature"] = THINKING["signature"]
    changed[3]["content"][0]["signature"] = SECOND["signature"]
    assert changed == plain


# What starts a run


def test_an_entry_starts_only_on_its_own_provider_and_model() -> None:
    dispatch = switched_off.dispatch_problem
    assert dispatch(NAME, "claude", "claude-fable-5-2") is None
    assert dispatch(NAME, "claude", "claude-haiku-5-5") == (
        f"{NAME} runs on model claude-fable-5-2, not claude-haiku-5-5"
    )
    assert dispatch(NAME, "claude", None) == f"{NAME} runs on model claude-fable-5-2, not None"
    assert dispatch(NAME, "fake", None) == f"{NAME} runs on provider claude, not fake"
    assert dispatch("budget-off", "fake", None) is None
    # The model input is ignored on the fake provider.
    assert dispatch("budget-off", "fake", "claude-fable-5-2") is None
    assert dispatch("budget-off", "claude", "claude-fable-5-2") == (
        "budget-off runs on provider fake, not claude"
    )


@pytest.mark.parametrize(
    ("arguments", "status"),
    [
        (["dispatch", NAME, "claude", "claude-fable-5-2"], 0),
        (["dispatch", NAME, "claude", "claude-opus-5-5"], 1),
        (["dispatch", NAME, "fake"], 1),
        (["dispatch", "budget-off", "fake"], 0),
        (["dispatch", "budget-off", "claude", "claude-fable-5-2"], 1),
        (["dispatch", "no-such-run", "fake"], 2),
        (["rehearse", "no-such-run"], 2),
    ],
)
def test_the_dispatch_check_fails_a_start_that_is_not_the_entrys(
    arguments: list[str], status: int
) -> None:
    assert switched_off.main(arguments) == status


def test_a_run_on_the_claude_api_needs_to_be_asked_for() -> None:
    start = switched_off.start_problem
    assert start(NAME, "claude", rehearsal=False) is None
    assert "set SWITCHED_OFF_PROVIDER=claude" in (start(NAME, "fake", rehearsal=False) or "")
    assert "set SWITCHED_OFF_PROVIDER=claude" in (start(NAME, "Claude", rehearsal=False) or "")
    assert start("budget-off", "fake", rehearsal=False) is None
    assert "runs on the fake provider" in (start("budget-off", "claude", rehearsal=False) or "")


def test_only_an_entry_of_the_claude_api_is_rehearsed_and_never_with_the_key_asked_for() -> None:
    start = switched_off.start_problem
    assert start(NAME, "fake", rehearsal=True) is None
    assert "unset SWITCHED_OFF_PROVIDER" in (start(NAME, "claude", rehearsal=True) or "")
    assert "nothing to rehearse" in (start("budget-off", "fake", rehearsal=True) or "")


@pytest.mark.parametrize(
    ("name", "asked", "rehearsal"),
    [(NAME, None, False), (NAME, "claude", True), ("budget-off", "claude", False)],
)
def test_a_refused_start_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, name: str, asked: str | None, rehearsal: bool
) -> None:
    """The refusal comes before the checkout is read or edited and before any stack starts."""

    def reached(*args: str, **more: Any) -> str:
        raise AssertionError(f"the run went on: {args}")

    monkeypatch.setattr(switched_off, "_git", reached)
    monkeypatch.setattr(switched_off, "_sh", reached)
    monkeypatch.setattr(switched_off, "edited", reached)
    monkeypatch.setattr(switched_off, "edited_files", reached)
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)
    if asked is not None:
        monkeypatch.setenv("SWITCHED_OFF_PROVIDER", asked)
    assert switched_off.run(name, rehearsal=rehearsal) == 2


def test_an_entry_over_its_bound_is_refused_at_the_start_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A list that CI did not check still cannot start a run past the bound."""
    over = replace(KEYED, runs=6)
    monkeypatch.setitem(switched_off.ENTRIES, NAME, over)

    def reached(*args: str, **more: Any) -> str:
        raise AssertionError(f"the run went on: {args}")

    monkeypatch.setattr(switched_off, "_git", reached)
    monkeypatch.setattr(switched_off, "_sh", reached)
    monkeypatch.setattr(switched_off, "edited", reached)
    monkeypatch.setattr(switched_off, "edited_files", reached)
    monkeypatch.setenv("SWITCHED_OFF_PROVIDER", "claude")
    assert switched_off.run(NAME) == 2
    assert switched_off.main(["dispatch", NAME, "claude", "claude-fable-5-2"]) == 1
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER")
    assert switched_off.run(NAME, rehearsal=True) == 2


# Jobs an earlier run left unfinished, before a start with the key


def keyed_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: int | None
) -> tuple[list[list[str]], list[dict[str, str]]]:
    """`run(NAME)` on the Claude API with the count stubbed; anything past the count fails."""
    commands: list[list[str]] = []
    counted: list[dict[str, str]] = []

    def reached(*args: Any, **more: Any) -> Any:
        raise AssertionError(f"the run went on: {args}")

    def unfinished_jobs(env: Any) -> int | None:
        counted.append(dict(env))
        return left

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", lambda *args, env: commands.append(list(args)))
    monkeypatch.setattr(switched_off.subprocess, "run", reached)
    monkeypatch.setattr(switched_off, "run_tests", reached)
    monkeypatch.setattr(switched_off, "edited_files", reached)
    monkeypatch.setattr(switched_off, "unfinished_jobs", unfinished_jobs)
    monkeypatch.setenv("SWITCHED_OFF_PROVIDER", "claude")
    monkeypatch.setenv("CLAUDE_API_KEY", "sk-ant-not-a-key")
    assert switched_off.run(NAME) == 2
    return commands, counted


def test_a_keyed_start_on_a_database_with_unfinished_jobs_is_refused_before_any_edit_or_stack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    commands, counted = keyed_start(tmp_path, monkeypatch, 2)
    assert commands == []
    assert list(tmp_path.iterdir()) == []
    assert "not started: 2 jobs of an earlier run are not final" in capsys.readouterr().err
    # The count runs with no key.
    assert len(counted) == 1
    assert not {"CLAUDE_API_KEY", "ANTHROPIC_API_KEY"} & counted[0].keys()


def test_a_keyed_start_whose_jobs_cannot_be_counted_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    commands, _ = keyed_start(tmp_path, monkeypatch, None)
    assert commands == []
    assert list(tmp_path.iterdir()) == []
    assert "not started: the jobs of the kept database could not be counted" in (
        capsys.readouterr().err
    )


def counting(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, tuple[int, str]]
) -> list[list[str]]:
    """`subprocess.run` answering the count's commands by a word each holds; records them."""
    calls: list[list[str]] = []

    def answer(args: Any, **more: Any) -> Any:
        calls.append(list(args))
        word = next(word for word in answers if word in " ".join(args))
        returncode, stdout = answers[word]
        return SimpleNamespace(returncode=returncode, stdout=stdout)

    monkeypatch.setattr(switched_off.subprocess, "run", answer)
    return calls


def test_the_jobs_that_are_not_final_are_counted_with_postgres_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = counting(
        monkeypatch, {"--wait": (0, ""), "to_regclass": (0, "t\n"), "count(": (0, "3\n")}
    )
    assert switched_off.unfinished_jobs({"PATH": "/usr/bin"}) == 3
    start, table, count = calls
    assert start == ["docker", "compose", "-f", "docker-compose.yml", "up", "--wait", "postgres"]
    for psql in (table, count):
        assert psql[:8] == [*start[:4], "exec", "-T", "postgres", "psql"]
        assert psql[psql.index("--username") + 1] == "runtime"
    assert count[-1] == switched_off.UNFINISHED
    # The statuses the count leaves out are the store's final ones.
    assert set(re.findall(r"'(\w+)'", switched_off.UNFINISHED)) == {
        status.value for status in FINAL_STATUSES
    }


def test_the_count_takes_the_jobs_that_are_not_final_and_no_other() -> None:
    """The SQL itself, on a table with one job in each of the store's statuses."""
    with contextlib.closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE jobs (status TEXT NOT NULL)")
        db.executemany("INSERT INTO jobs VALUES (?)", [(status.value,) for status in JobStatus])
        ((counted,),) = db.execute(switched_off.UNFINISHED).fetchall()
    assert counted == len(JobStatus) - len(FINAL_STATUSES) == 4


def test_a_database_without_a_jobs_table_holds_no_unfinished_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = counting(monkeypatch, {"--wait": (0, ""), "to_regclass": (0, "f\n")})
    assert switched_off.unfinished_jobs({}) == 0
    assert len(calls) == 2


@pytest.mark.parametrize(
    "answers",
    [
        {"--wait": (1, "")},
        {"--wait": (0, ""), "to_regclass": (2, "")},
        {"--wait": (0, ""), "to_regclass": (0, "")},
        {"--wait": (0, ""), "to_regclass": (0, "t\n"), "count(": (1, "")},
        {"--wait": (0, ""), "to_regclass": (0, "t\n"), "count(": (0, "count\n")},
    ],
    ids=["no-postgres", "no-psql", "no-answer", "count-failed", "not-a-number"],
)
def test_a_count_whose_command_failed_is_none(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, tuple[int, str]]
) -> None:
    counting(monkeypatch, answers)
    assert switched_off.unfinished_jobs({}) is None


def test_a_count_without_docker_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_docker(args: Any, **more: Any) -> Any:
        raise FileNotFoundError(args[0])

    monkeypatch.setattr(switched_off.subprocess, "run", no_docker)
    assert switched_off.unfinished_jobs({}) is None


def test_no_job_is_counted_on_the_fake_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    def counted(env: Any) -> int:
        raise AssertionError("counted")

    monkeypatch.setattr(switched_off, "unfinished_jobs", counted)
    assert switched_off.unfinished_problem("fake", {}) is None
    monkeypatch.setattr(switched_off, "unfinished_jobs", lambda env: 0)
    assert switched_off.unfinished_problem("claude", {}) is None


@pytest.mark.parametrize(
    ("left", "code", "said"),
    [
        (0, 0, "no job of the kept database is unfinished"),
        (3, 2, "not started: 3 jobs of an earlier run are not final"),
        (None, 2, "not started: the jobs of the kept database could not be counted"),
    ],
)
def test_the_unfinished_command_refuses_while_a_job_is_not_final(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    left: int | None,
    code: int,
    said: str,
) -> None:
    counted: list[dict[str, str]] = []

    def unfinished_jobs(env: Any) -> int | None:
        counted.append(dict(env))
        return left

    monkeypatch.setattr(switched_off, "unfinished_jobs", unfinished_jobs)
    for name in ("CLAUDE_API_KEY", "ANTHROPIC_API_KEY", "LONG_JOB_SEED"):
        monkeypatch.setenv(name, "made-up")
    assert switched_off.main(["unfinished"]) == code
    out, err = capsys.readouterr()
    assert said in (out if code == 0 else err)
    # The count gets neither key nor the seed.
    assert len(counted) == 1
    assert not {"CLAUDE_API_KEY", "ANTHROPIC_API_KEY", "LONG_JOB_SEED"} & counted[0].keys()


# The three keyed make targets, each with a stub docker and a stub uv. Each
# answer of the stub docker: (output of the table check, output of the count),
# an exit code 1 for None.
KEY = "sk-ant-made-up-for-the-count"
KEYED_TARGETS = {
    "up-claude": [],
    "kills-claude": ["KILLS_MODEL=claude-haiku-5-5"],
    "long-job-claude": ["LONG_JOB_MODEL=claude-haiku-5-5"],
}


def keyed_target(
    tmp_path: Path, target: str, table: str, count: str | None
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run a keyed make target with stubs; return its result and the commands it ran.

    make runs in `tmp_path` with the Makefile named, so a docker that the stub
    failed to shadow finds no compose file there and starts nothing. The stub
    uv runs this script for real and records every other command it is given.
    """
    stub = tmp_path / "bin"
    stub.mkdir()
    log = tmp_path / "commands"
    keys = "key=${CLAUDE_API_KEY:+claude}${ANTHROPIC_API_KEY:+anthropic}"
    answer = "exit 1" if count is None else f"echo {count}"
    (stub / "docker").write_text(
        "#!/bin/sh\n"
        f'echo "docker $* {keys}" >> {log}\n'
        f'case "$*" in *to_regclass*) echo {table};; *"count("*) {answer};; esac\n'
    )
    (stub / "uv").write_text(
        "#!/bin/sh\n"
        f'echo "uv $* {keys}" >> {log}\n'
        f'case "$4" in scripts/switched_off.py) shift 4; exec {sys.executable} {SCRIPT} "$@";;'
        " esac\n"
    )
    for program in ("docker", "uv"):
        (stub / program).chmod(0o755)
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in ("CLAUDE_API_KEY", "ANTHROPIC_API_KEY")
        and not name.startswith(("KILLS_", "LONG_JOB_", "MAKE"))
    }
    done = subprocess.run(  # noqa: S603 - fixed program and targets
        [  # noqa: S607
            "make",
            "--no-print-directory",
            "-f",
            str(ROOT / "Makefile"),
            target,
            *KEYED_TARGETS[target],
        ],
        cwd=tmp_path,
        env={
            **environment,
            "PATH": f"{stub}:{os.environ['PATH']}",
            "DOCKER_GID": "0",
            "CLAUDE_API_KEY": KEY,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return done, log.read_text().splitlines() if log.exists() else []


def started(commands: list[str]) -> list[str]:
    """The stack starts among the commands: the count's Postgres-only start is not one."""
    return [
        line for line in commands if line.startswith("docker compose") and " up --build" in line
    ]


@pytest.mark.parametrize("target", list(KEYED_TARGETS))
@pytest.mark.parametrize(
    ("count", "said"),
    [
        ("2", "not started: 2 jobs of an earlier run are not final"),
        (None, "not started: the jobs of the kept database could not be counted"),
    ],
    ids=["unfinished", "not-counted"],
)
def test_a_keyed_make_target_refuses_before_its_stack_while_a_job_is_not_final(
    tmp_path: Path, target: str, count: str | None, said: str
) -> None:
    done, commands = keyed_target(tmp_path, target, "t", count)
    assert done.returncode != 0
    assert said in done.stderr
    assert started(commands) == []
    counts = [line for line in commands if "scripts/switched_off.py unfinished" in line]
    assert len(counts) == 1
    # Postgres started alone, then the two questions to it, all without the key.
    after = commands[commands.index(counts[0]) + 1 :]
    assert [line.split(" up ", 1)[-1].split()[:2] for line in after[:1]] == [["--wait", "postgres"]]
    assert len(after) == 3
    assert [line for line in [counts[0], *after] if not line.endswith(" key=")] == []
    assert KEY not in done.stdout + done.stderr


@pytest.mark.parametrize("target", list(KEYED_TARGETS))
@pytest.mark.parametrize(
    ("table", "count"), [("t", "0"), ("f", None)], ids=["none-left", "new-volume"]
)
def test_a_keyed_make_target_starts_its_stack_after_a_count_of_none(
    tmp_path: Path, target: str, table: str, count: str | None
) -> None:
    """A new volume has no `jobs` table, as on each machine of the Manual runs workflow."""
    done, commands = keyed_target(tmp_path, target, table, count)
    assert done.returncode == 0, done.stderr
    (start,) = started(commands)
    counts = [i for i, line in enumerate(commands) if "scripts/switched_off.py unfinished" in line]
    assert counts and counts[0] < commands.index(start)
    assert KEY not in done.stdout + done.stderr


# The environment of a run

INHERITED = {
    "PATH": "/usr/bin",
    "DOCKER_GID": "999",
    "CLAUDE_API_KEY": "sk-ant-not-a-key",
    "ANTHROPIC_API_KEY": "sk-ant-not-a-key-either",
    "SWITCHED_OFF_PROVIDER": "claude",
    "KILLS_PROVIDER": "claude",
    "KILLS_MODEL": "claude-opus-5-5",
    "KILLS_RUNS": "20",
    "KILLS_FAILPOINT_RUNS": "9",
    "KILLS_JOB_LIMIT": "40",
    "KILLS_WINDOW": "7.82",
    "KILLS_SEED": "1",
    "FAILPOINT": "after_claim",
    "SUMMARY_TRIGGER": "2800",
    "LONG_SCENARIO_DIR": "/srv/scenarios",
    "FAILPOINT_SUMMARY": "1",
    "FAKE_TRACKER_FIRST_ISSUE": "200000",
}
LONG_SETTINGS = (
    "SUMMARY_TRIGGER",
    "LONG_SCENARIO_DIR",
    "FAILPOINT_SUMMARY",
    "FAKE_TRACKER_FIRST_ISSUE",
)


def test_a_run_on_the_claude_api_gets_its_settings_from_the_entry_alone() -> None:
    env = switched_off.child_environment(KEYED, "claude", INHERITED)
    assert env == {
        "PATH": "/usr/bin",
        "DOCKER_GID": "999",
        "CLAUDE_API_KEY": "sk-ant-not-a-key",
        "KILLS_PROVIDER": "claude",
        "KILLS_MODEL": "claude-fable-5-2",
        "KILLS_RUNS": "5",
        "KILLS_FAILPOINT_RUNS": "5",
        "KILLS_JOB_LIMIT": "5",
    }
    # The kill runner takes these settings, and refuses a sixth job.
    chosen = switched_off.kill_rules().settings(env)
    assert (chosen.provider, chosen.model, chosen.failpoint_runs) == (
        "claude",
        "claude-fable-5-2",
        5,
    )
    assert chosen.refusal(5) is not None


def test_a_rehearsal_and_a_run_on_the_fake_provider_get_no_key() -> None:
    env = switched_off.child_environment(KEYED, "fake", INHERITED)
    assert env == {
        "PATH": "/usr/bin",
        "DOCKER_GID": "999",
        "KILLS_PROVIDER": "fake",
        "KILLS_RUNS": "5",
        "KILLS_FAILPOINT_RUNS": "5",
        "KILLS_JOB_LIMIT": "5",
    }
    chosen = switched_off.kill_rules().settings(env)
    assert (chosen.provider, chosen.refusal(5) is not None) == ("fake", True)
    other = switched_off.child_environment(switched_off.ENTRIES["budget-off"], "fake", INHERITED)
    assert other == {"PATH": "/usr/bin", "DOCKER_GID": "999"}


def test_a_run_on_the_long_stack_gets_its_settings_empty_whatever_it_inherits() -> None:
    """Empty, not left out: a variable that is set beats the same name in `.env`."""
    entry = replace(ENTRY, stack="long")
    env = switched_off.child_environment(entry, "fake", INHERITED)
    empty = dict.fromkeys(("FAILPOINT", *LONG_SETTINGS), "")
    assert env == {"PATH": "/usr/bin", "DOCKER_GID": "999", **empty}
    # The same with nothing inherited.
    assert switched_off.child_environment(entry, "fake", {}) == empty


@pytest.mark.parametrize("stack", ["none", "up", "chaos", "kills", "lab"])
def test_a_run_on_another_stack_gets_no_setting_of_the_long_stack(stack: str) -> None:
    entry = replace(ENTRY, stack=stack)
    env = switched_off.child_environment(entry, "fake", INHERITED)
    assert not {"FAILPOINT", *LONG_SETTINGS} & env.keys()
    assert {"PATH": "/usr/bin", "DOCKER_GID": "999"}.items() <= env.items()


def test_the_scripts_own_git_commands_never_get_the_key() -> None:
    # The kill runner's own git and docker commands do get it: they run in the tests.
    assert switched_off.without_keys(INHERITED).keys() == INHERITED.keys() - {
        "CLAUDE_API_KEY",
        "ANTHROPIC_API_KEY",
    }


@pytest.mark.parametrize("diff", [False, True], ids=["status", "diff"])
def test_git_receives_only_listed_variables(monkeypatch: pytest.MonkeyPatch, diff: bool) -> None:
    kept = {"HOME": "/home/example", "PATH": "/bin", "UV_CACHE_DIR": "/home/example/cache"}
    caller = dict.fromkeys(
        (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_CONFIG_COUNT",
            "GIT_EXTERNAL_DIFF",
            "CLAUDE_API_KEY",
            "ANTHROPIC_API_KEY",
            "LONG_JOB_SEED",
        ),
        "example",
    )
    monkeypatch.setattr(os, "environ", caller | kept)
    seen = []

    def capture(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append((args, kwargs["env"]))
        return subprocess.CompletedProcess(args, 0, stdout="")

    monkeypatch.setattr(subprocess, "run", capture)

    def group(args: list[str], env: dict[str, str]) -> int:
        seen.append((args, env))
        return 0

    monkeypatch.setattr(switched_off, "in_own_group", group)
    if diff:
        switched_off._git_diff(["sample.py"])
        command = ["git", "--no-pager", "diff", "--", "sample.py"]
    else:
        switched_off._git("status")
        command = ["git", "status"]
    assert seen == [(command, kept)]


# Names a shell or `.env` may hold that change where the tests look, what compose reads,
# or what the workers call. None of them is passed on.
UNLISTED = {
    "PYTEST_ADDOPTS": "-k nothing",
    "RUNTIME_API_URL": "http://127.0.0.1:9",
    "FAKE_TRACKER_URL": "http://127.0.0.1:9",
    "COMPOSE_FILE": "docker-compose.yml:compose/docker-compose.claude.yml",
    "CLAUDE_MODEL": "claude-opus-5-5",
    "POSTGRES_PASSWORD": "not-the-volumes-password",
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
    "UNLISTED": "x",
}
LISTED = {
    "PATH": "/usr/bin",
    "HOME": "/home/runner",
    "DOCKER_GID": "999",
    "DOCKER_HOST": "unix:///run/docker.sock",
    "DOCKER_CONFIG": "/home/runner/.docker",
    "DOCKER_CONTEXT": "default",
    "CI": "true",
    "GITHUB_ACTIONS": "true",
    "TMPDIR": "/home/runner/work/_temp",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "UV_CACHE_DIR": "/home/runner/.cache/uv",
}


def set_by_the_run(entry: Any, provider: str) -> set[str]:
    """The names a run of the entry sets itself, written out here from the entry's fields."""
    names = {"CLAUDE_API_KEY"} if provider == "claude" else set()
    if entry.stack == "kills":
        names |= {"KILLS_PROVIDER", "KILLS_RUNS", "KILLS_FAILPOINT_RUNS", "KILLS_JOB_LIMIT"}
        names |= {"KILLS_MODEL"} if provider == "claude" else set()
    if entry.stack == "long":
        names |= {"FAILPOINT", *LONG_SETTINGS}
    if isinstance(entry.record, switched_off.Verdicts):
        names |= {"LONG_JOB_PROVIDER", "LONG_JOB_MODE", "LONG_JOB_PHASE"}
        names |= {"LONG_JOB_MODEL", "LONG_JOB_SEED"} if provider == "claude" else set()
    return names


@pytest.mark.parametrize("provider", ["fake", "claude"])
def test_a_name_nobody_listed_reaches_neither_the_stack_nor_the_tests(provider: str) -> None:
    given = {**INHERITED, **UNLISTED, "LONG_JOB_SEED": "00112233"}
    for name, entry in switched_off.ENTRIES.items():
        env = switched_off.child_environment(entry, provider, given)
        assert not UNLISTED.keys() & env.keys(), name
        passed = {key for key in env if key in LISTED or key.startswith("UV_")}
        assert env.keys() - passed <= set_by_the_run(entry, provider), name


@pytest.mark.parametrize("provider", ["fake", "claude"])
def test_the_listed_names_pass_on_with_their_values(provider: str) -> None:
    assert len(switched_off.PASSED_ON) == 11
    assert set(switched_off.PASSED_ON) | {"UV_CACHE_DIR"} == LISTED.keys()
    for name, entry in switched_off.ENTRIES.items():
        env = switched_off.child_environment(entry, provider, {**UNLISTED, **LISTED})
        assert LISTED.items() <= env.items(), name


def test_a_run_passes_no_compose_file_to_its_stack_or_its_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A COMPOSE_FILE in the shell would add the Claude overlay to a stack on the fake."""
    entry = switched_off.ENTRIES["tool-timeout-off"]
    for edit in entry.edits:
        (tmp_path / edit.path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / edit.path).write_text((ROOT / edit.path).read_text())
    envs: list[tuple[list[str], dict[str, str]]] = []

    def sh(*args: str, env: Any) -> None:
        envs.append((list(args), dict(env)))

    def pytest_run(args: list[str], **more: Any) -> int:
        envs.append((list(args), dict(more["env"])))
        return 1

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", sh)
    monkeypatch.setattr(switched_off, "run_tests", pytest_run)
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)
    monkeypatch.setenv("COMPOSE_FILE", UNLISTED["COMPOSE_FILE"])

    assert switched_off.run("tool-timeout-off") == 1
    commands = [args for args, _ in envs]
    assert ["make", "up"] in commands
    assert PYTEST in [args[:5] for args in commands]
    assert [args for args, env in envs if "COMPOSE_FILE" in env] == []


# How a run starts its tests. `--no-env-file`: a UV_ENV_FILE passed on with the other
# `UV_*` names would load a file's names, PYTEST_ADDOPTS or COMPOSE_FILE too, into them.
PYTEST = ["uv", "run", "--frozen", "--no-env-file", "pytest"]


def test_neither_a_run_nor_a_phase_of_the_long_job_entry_loads_an_env_file_into_its_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded(tmp_path, switched_off.ENTRIES["tool-timeout-off"])
    started: list[list[str]] = []

    def pytest_run(args: list[str], **more: Any) -> int:
        started.append(list(args))
        return 1

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", lambda *args, env: None)
    monkeypatch.setattr(switched_off, "run_tests", pytest_run)
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)
    switched_off.run("tool-timeout-off")
    switched_off.run_phase(switched_off.ENTRIES["long-notices-dropped"], "fake", "control")
    assert [args[:5] for args in started] == [PYTEST, PYTEST]


# The record of a run

HEAD = "0123456789abcdef0123456789abcdef01234567"
# As run 44901355863 recorded it, with another request id.
REFUSAL = (
    "model call failed: provider answered 400: Error code: 400 - {'type': 'error', 'error':"
    " {'type': 'invalid_request_error', 'message': 'messages.3.content.0: Invalid `signature`"
    " in `thinking` block'}, 'request_id': 'req_test'}"
)
AS_LISTED = [f"ok: {IN_THE_CALL.node}: failed, expected failed on 'assert not failures'"]


def record(**changes: Any) -> dict[str, Any]:
    """The record of a run in which four of five jobs sent a changed block and were refused."""
    return {
        "test": "failpoint after_tool_ran",
        "commit": "0123456 (uncommitted changes)",
        "provider": "Claude API",
        "model": "claude-fable-5-2",
        "runs": 5,
        "failed_runs": 4,
        "problems": 4,
        SENT: 4,
        ANSWERED: 0,
        REFUSED: 4,
        "errors_of_failed_jobs": [REFUSAL],
        "verdict": "failed",
        **changes,
    }


def judged(
    found: dict[str, Any], tests: list[str] | None = None, trouble: list[str] | None = None
) -> tuple[str, list[str]]:
    verdict, reasons = switched_off.judge_record(
        KEYED,
        AS_LISTED if tests is None else tests,
        [] if trouble else [found],
        trouble or [],
        head=HEAD,
        rules=switched_off.kill_rules(),
    )
    return verdict, reasons


def few(refused: int) -> dict[str, Any]:
    return record(**{SENT: refused, REFUSED: refused, "failed_runs": refused, "problems": refused})


@pytest.mark.parametrize(
    ("found", "verdict", "reason"),
    [
        (record(), "PASS", "every job that sent a changed block was refused"),
        (few(5), "PASS", "5 sent a rebuilt thinking block"),
        (few(3), "PASS", "3 of them were refused"),
        (few(2), "INCONCLUSIVE", "2 jobs sent a changed block, fewer than 3"),
        (
            {**few(0), "verdict": "passed", "errors_of_failed_jobs": []},
            "INCONCLUSIVE",
            "0 jobs sent a changed block, fewer than 3",
        ),
        (record(verdict="void", void="the wall clock moved +9.0 s"), "INCONCLUSIVE", "void"),
        # One job was answered and passed; three were refused.
        (
            {**few(3), SENT: 4, ANSWERED: 1},
            "FINDING",
            "the API answered 1 jobs that sent a changed block",
        ),
        # One job was answered and failed afterwards.
        (record(**{ANSWERED: 1, REFUSED: 3}), "FINDING", "the API answered 1 jobs"),
        (record(failed_runs=5), "FINDING", "a job failed another way"),
        # A refused job with a second problem, such as two takeovers.
        (record(problems=5), "FINDING", "a job failed another way"),
        (record(**{SENT: 5}), "FINDING", "a job failed another way"),
        (
            record(
                **{REFUSED: 0},
                errors_of_failed_jobs=[
                    REFUSAL + " The block is bound to a different conversation."
                ],
            ),
            "FINDING",
            "replay changed the conversation, not only the signature",
        ),
        (record(verdict="passed"), "FINDING", "the test did not end as the list says"),
        (record(model="claude-opus-5-5"), "INCONCLUSIVE", "the record's model"),
        (record(provider="fake provider"), "INCONCLUSIVE", "the record's provider"),
        (record(runs=20), "INCONCLUSIVE", "the record's runs is 20, not 5"),
        (record(commit="fedcba9 (uncommitted changes)"), "INCONCLUSIVE", "the record's commit"),
        (record(commit=""), "INCONCLUSIVE", "the record's commit"),
        (record(commit="0123456"), "INCONCLUSIVE", "no mark of the edited checkout"),
        (record(**{REFUSED: None}), "INCONCLUSIVE", f"no count {REFUSED}"),
        (record(**{ANSWERED: False}), "INCONCLUSIVE", f"no count {ANSWERED}"),
        (record(**{SENT: "4"}), "INCONCLUSIVE", f"no count {SENT}"),
    ],
)
def test_a_run_on_the_claude_api_is_judged_by_its_record(
    found: dict[str, Any], verdict: str, reason: str
) -> None:
    got, reasons = judged(found)
    assert got == verdict, reasons
    assert any(reason in line for line in reasons), reasons


def test_a_record_without_a_count_is_not_judged() -> None:
    found = record()
    del found["problems"]
    assert judged(found)[0] == "INCONCLUSIVE"


def test_refusals_do_not_pass_a_run_whose_test_did_not_fail_as_listed() -> None:
    wrong = [f"WRONG: {IN_THE_CALL.node}: error, expected failed on 'assert not failures'"]
    assert judged(record(), tests=wrong)[0] == "FINDING"
    assert judged(record(), tests=["WRONG: pytest wrote no results"])[0] == "FINDING"


def test_a_run_without_its_one_record_is_inconclusive() -> None:
    got, reasons = judged(record(), trouble=["the run left 0 new directories in .kills, not one"])
    assert (got, reasons) == (
        "INCONCLUSIVE",
        ["no record to judge: the run left 0 new directories in .kills, not one"],
    )


def test_the_api_s_words_are_printed_with_every_verdict() -> None:
    assert f"a failed job's error: {REFUSAL}" in judged(record())[1]
    assert f"a failed job's error: {REFUSAL}" in judged(record(failed_runs=5))[1]


# The record of a run judged by its duplicates

FIRED, DUPLICATED = switched_off.FIRED, switched_off.DUPLICATED
DUPLICATES_LISTED = [
    f"ok: {switched_off.AFTER_TOOL_RAN}: failed, expected failed on 'assert not failures'"
]


def stopped(fired: Any = 5, duplicated: Any = 5, **changes: Any) -> dict[str, Any]:
    """A record of a run on Haiku: the failpoint stopped each job once, each left two issues."""
    return {
        "test": STOPPED,
        "commit": "0123456 (uncommitted changes)",
        "provider": "Claude API",
        "model": "claude-haiku-5-5",
        "runs": 5,
        FIRED: fired,
        DUPLICATED: duplicated,
        "failed_runs": 5,
        "problems": 10,
        "verdict": "failed",
        **changes,
    }


def on_the_fake(fired: Any = 5, duplicated: Any = 5, **changes: Any) -> dict[str, Any]:
    fake = {"provider": "fake provider", "model": "ci-triage-slow"}
    return stopped(fired, duplicated, **{**fake, **changes})


def duplicates_judged(
    found: dict[str, Any],
    entry: Any = KILLS_KEYED,
    tests: list[str] | None = None,
    trouble: list[str] | None = None,
) -> tuple[str, list[str]]:
    verdict, reasons = switched_off.judge_duplicates(
        entry,
        DUPLICATES_LISTED if tests is None else tests,
        [] if trouble else [found],
        trouble or [],
        head=HEAD,
        provider=entry.provider,
        rules=switched_off.kill_rules(),
    )
    return verdict, reasons


@pytest.mark.parametrize(
    ("found", "verdict", "reason"),
    [
        (stopped(), "PASS", "every stop left two issues for one call"),
        # Two jobs never reached the failpoint: on a real model, 3 of 5 still pass.
        (stopped(3, 3), "PASS", "the failpoint stopped a worker 3 times; 3 jobs"),
        (stopped(2, 2), "INCONCLUSIVE", "2 jobs show two issues, fewer than 3"),
        (stopped(0, 0), "INCONCLUSIVE", "0 jobs show two issues, fewer than 3"),
        # A stop that left one issue is a finding, before the floor is asked.
        (stopped(5, 4), "FINDING", "left no job stopped once with two issues for one call: 1;"),
        (stopped(2, 1), "FINDING", "left no job stopped once with two issues for one call: 1;"),
        # A job stopped twice: its stops are not all in the count.
        (stopped(6, 5), "FINDING", "or a job stopped twice"),
        # A void comes first.
        (stopped(5, 0, verdict="void", void="the wall clock moved +9.0 s"), "INCONCLUSIVE", "void"),
        # Enough duplicates and a test that passed: it does not see them.
        (stopped(verdict="passed"), "FINDING", "the test did not end as the list says"),
        # Too few comes first.
        (stopped(2, 2, verdict="passed"), "INCONCLUSIVE", "fewer than 3"),
        (stopped(model="claude-opus-5-5"), "INCONCLUSIVE", "the record's model"),
        (stopped(provider="fake provider"), "INCONCLUSIVE", "the record's provider"),
        (stopped(runs=20), "INCONCLUSIVE", "the record's runs is 20, not 5"),
        (stopped(commit="0123456"), "INCONCLUSIVE", "no mark of the edited checkout"),
        (stopped(duplicated=None), "INCONCLUSIVE", f"no count {DUPLICATED}"),
        (stopped(fired=True), "INCONCLUSIVE", f"no count {FIRED}"),
    ],
)
def test_a_run_judged_by_its_duplicates_takes_the_first_verdict_that_holds(
    found: dict[str, Any], verdict: str, reason: str
) -> None:
    got, reasons = duplicates_judged(found)
    assert got == verdict, reasons
    assert any(reason in line for line in reasons), reasons


def test_a_run_without_its_record_or_its_listed_test_does_not_pass_on_duplicates() -> None:
    """A job not final in time raises before the record is written: no record, INCONCLUSIVE.

    A record of enough duplicates beside a test that ended otherwise is a finding.
    """
    no_record = ["the run left 0 new directories in .kills, not one"]
    assert duplicates_judged(stopped(), trouble=no_record) == (
        "INCONCLUSIVE",
        [f"no record to judge: {no_record[0]}"],
    )
    wrong = [
        f"WRONG: {switched_off.AFTER_TOOL_RAN}: error, expected failed on 'assert not failures'"
    ]
    assert duplicates_judged(stopped(), tests=wrong)[0] == "FINDING"


@pytest.mark.parametrize(
    ("found", "verdict"),
    [
        (on_the_fake(), "PASS"),
        # The fake provider answers every job alike: one job short is not a pass.
        (on_the_fake(4, 4), "INCONCLUSIVE"),
        (on_the_fake(5, 4), "FINDING"),
        (stopped(), "INCONCLUSIVE"),
    ],
)
def test_the_entry_of_the_fake_provider_passes_only_when_every_job_shows_the_duplicate(
    found: dict[str, Any], verdict: str
) -> None:
    assert duplicates_judged(found, entry=KILLS_FAKE)[0] == verdict


@pytest.mark.parametrize(
    ("found", "verdict", "reason"),
    [
        (on_the_fake(), "REHEARSAL OK", "On the fake provider. Not a result."),
        (on_the_fake(4, 4), "REHEARSAL WRONG", "4 jobs show two issues, fewer than 5"),
        (on_the_fake(5, 4), "REHEARSAL WRONG", "judged as on the fake provider: FINDING"),
        (stopped(), "REHEARSAL WRONG", "the record's provider"),
    ],
)
def test_a_rehearsal_of_the_entry_on_haiku_wants_every_job_to_show_the_duplicate(
    found: dict[str, Any], verdict: str, reason: str
) -> None:
    """The edit acts on the fake provider too, so the rehearsal is held to the fake's floor."""
    got, reasons = switched_off.rehearse_duplicates(
        KILLS_KEYED, DUPLICATES_LISTED, [found], [], head=HEAD, rules=switched_off.kill_rules()
    )
    assert got == verdict, reasons
    assert any(reason in line for line in reasons), reasons


def test_each_judge_of_the_kill_runs_takes_its_own_record_only() -> None:
    rules = switched_off.kill_rules()
    with pytest.raises(ValueError, match="`Refusals`"):
        switched_off.judge_record(KILLS_KEYED, [], [stopped()], [], head=HEAD, rules=rules)
    with pytest.raises(ValueError, match="`Duplicates`"):
        switched_off.judge_duplicates(
            KEYED, [], [record()], [], head=HEAD, provider="claude", rules=rules
        )


def results(directory: Path, name: str, *lines: Any) -> None:
    (directory / name).mkdir(parents=True)
    text = "".join(line if isinstance(line, str) else json.dumps(line) + "\n" for line in lines)
    (directory / name / "results.jsonl").write_text(text)


OTHER = {"test": "failpoint after_tool_intent", "verdict": "passed"}


def test_only_the_record_the_run_left_is_read(tmp_path: Path) -> None:
    """`.kills` keeps earlier runs. A record of one of them is not this run's."""
    results(tmp_path, "2026-11-19T215549Z", record(model="an earlier run"))
    before = {"2026-11-19T215549Z"}
    read = switched_off.new_records
    assert read(tmp_path, before, "failpoint after_tool_ran") == (
        [],
        [f"the run left 0 new directories in {tmp_path.name}, not one"],
    )
    results(tmp_path, "2026-11-21T120000Z", OTHER, record())
    assert read(tmp_path, before, "failpoint after_tool_ran") == ([record()], [])
    results(tmp_path, "2026-11-21T120001Z", record())
    assert read(tmp_path, before, "failpoint after_tool_ran") == (
        [],
        [f"the run left 2 new directories in {tmp_path.name}, not one"],
    )
    assert read(tmp_path / "missing", set(), "failpoint after_tool_ran")[0] == []


@pytest.mark.parametrize(
    ("lines", "problem"),
    [
        ((), "has 0 records of 'failpoint after_tool_ran', not one"),
        ((OTHER,), "has 0 records of 'failpoint after_tool_ran', not one"),
        ((record(), record()), "has 2 records of 'failpoint after_tool_ran', not one"),
        ((record(), "not json\n"), "is not JSON"),
    ],
)
def test_a_run_that_did_not_leave_exactly_one_record_has_none(
    tmp_path: Path, lines: tuple[Any, ...], problem: str
) -> None:
    results(tmp_path, "2026-11-21T120000Z", *lines)
    found, trouble = switched_off.new_records(tmp_path, set(), "failpoint after_tool_ran")
    assert found == []
    assert len(trouble) == 1
    assert problem in trouble[0]


def test_a_directory_without_results_has_no_record(tmp_path: Path) -> None:
    (tmp_path / "2026-11-21T120000Z").mkdir()
    assert switched_off.new_records(tmp_path, set(), "failpoint after_tool_ran") == (
        [],
        ["2026-11-21T120000Z has no results.jsonl"],
    )


def test_a_test_that_failed_and_whose_teardown_failed_is_an_error(tmp_path: Path) -> None:
    """How pytest writes a void run: two cases for one test. The failure alone would pass."""
    name = "test_jobs_survive_their_worker_stopping_inside_the_call[after_tool_ran]"
    case = f'<testcase classname="tests.kills.test_kill_runs" name="{name}">'
    path = tmp_path / "junit.xml"
    path.write_text(
        '<testsuites><testsuite name="pytest">'
        f'{case}<failure message="AssertionError">&gt;   assert not failures</failure></testcase>'
        f'{case}<error message="failed on teardown">void run</error></testcase>'
        "</testsuite></testsuites>"
    )
    lines = switched_off.judge(KEYED, switched_off.outcomes(path))
    assert lines == [f"WRONG: {IN_THE_CALL.node}: error, expected failed on 'assert not failures'"]
    # The other order too.
    cases = path.read_text().split(case)
    path.write_text(case.join([cases[0], cases[2].replace("</testsuite></testsuites>", ""),
                               cases[1] + "</testsuite></testsuites>"]))  # fmt: skip
    assert switched_off.judge(KEYED, switched_off.outcomes(path)) == lines


# The rehearsal


def rehearsed_record(**changes: Any) -> dict[str, Any]:
    fake = {"provider": "fake provider", "model": "ci-triage-slow", "verdict": "passed"}
    none = {SENT: 0, ANSWERED: 0, REFUSED: 0, "failed_runs": 0, "problems": 0}
    return record(**{**fake, **none, "errors_of_failed_jobs": [], **changes})


def rehearsed(
    found: dict[str, Any], result: str = "passed", trouble: list[str] | None = None
) -> tuple[str, list[str]]:
    verdict, reasons = switched_off.judge_rehearsal(
        KEYED,
        {IN_THE_CALL.node: (result, "")} if result != "not run" else {},
        [] if trouble else [found],
        trouble or [],
        head=HEAD,
        rules=switched_off.kill_rules(),
    )
    return verdict, reasons


def test_a_rehearsal_is_right_only_when_nothing_was_sent_and_nothing_failed() -> None:
    assert rehearsed(rehearsed_record()) == (
        "REHEARSAL OK",
        [
            "5 jobs on the fake provider: none sent a rebuilt thinking block, all passed."
            " Not a result."
        ],
    )


@pytest.mark.parametrize(
    ("found", "result", "reason"),
    [
        (rehearsed_record(), "failed", "failed, expected passed"),
        (rehearsed_record(), "error", "error, expected passed"),
        (rehearsed_record(), "not run", "not run, expected passed"),
        (rehearsed_record(verdict="failed"), "passed", "verdict is 'failed', not 'passed'"),
        (
            rehearsed_record(verdict="void", void="the wall clock moved +9.0 s"),
            "passed",
            "verdict is 'void' (the wall clock moved +9.0 s)",
        ),
        (rehearsed_record(failed_runs=1), "passed", "failed_runs is 1, not 0"),
        (rehearsed_record(problems=1), "passed", "problems is 1, not 0"),
        (rehearsed_record(**{SENT: 1}), "passed", f"{SENT} is 1, not 0"),
        (rehearsed_record(**{REFUSED: None}), "passed", f"{REFUSED} is None, not 0"),
        (rehearsed_record(provider="Claude API"), "passed", "the record's provider"),
        (rehearsed_record(model="claude-fable-5-2"), "passed", "the record's model"),
        (rehearsed_record(runs=4), "passed", "the record's runs is 4, not 5"),
        (rehearsed_record(commit="fedcba9"), "passed", "the record's commit"),
        (rehearsed_record(commit="0123456"), "passed", "no mark of the edited checkout"),
    ],
)
def test_a_rehearsal_that_went_any_other_way_is_wrong(
    found: dict[str, Any], result: str, reason: str
) -> None:
    verdict, reasons = rehearsed(found, result)
    assert verdict == "REHEARSAL WRONG"
    assert any(reason in line for line in reasons), reasons


def test_a_rehearsal_without_its_one_record_is_wrong() -> None:
    assert rehearsed(rehearsed_record(), trouble=["no record"]) == (
        "REHEARSAL WRONG",
        ["no record"],
    )


# The workflow: which job a run reaches, and which step gets the key


def job(name: str) -> str:
    """The text of one job of the workflow."""
    lines = WORKFLOW.splitlines()
    start = lines.index(f"  {name}:")
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i][:2] == "  " and lines[i][2:3].strip()),
        len(lines),
    )
    return "\n".join(lines[start:end])


def steps(name: str) -> list[str]:
    """The steps of a job, each with the comment lines that follow it."""
    return ("\n" + job(name).split("    steps:\n", 1)[1]).split("\n      - ")[1:]


def index(found: list[str], text: str) -> int:
    (at,) = [i for i, step in enumerate(found) if text in step]
    return at


# Every way a job can name a secret.
SECRET_FORMS = ("secrets.", "secrets[", "toJSON(secrets", "secrets: inherit")


def test_the_job_on_the_fake_provider_holds_no_secret() -> None:
    fake = job("fake")
    assert not [form for form in SECRET_FORMS if form in fake]
    # The job with the key names its secret one way only.
    assert not [form for form in SECRET_FORMS[1:] if form in WORKFLOW]
    assert "environment:" not in fake
    assert "SWITCHED_OFF_PROVIDER" not in fake
    # Two jobs hold the key, in six steps and in five.
    assert job("claude").count("secrets.") == 6
    assert job("long-job").count("secrets.") == 5
    assert WORKFLOW.count("secrets.") == 6 + 5
    assert WORKFLOW.count("environment: claude-api") == 2


def test_a_rehearsal_never_reaches_the_job_with_the_key() -> None:
    assert (
        "    if: >-\n"
        "      (inputs.provider == 'fake' || inputs.suite == 'switched-off-rehearsal'\n"
        "      || inputs.suite == 'notify-timing')\n"
        "      && inputs.suite != 'switched-off-all'\n"
    ) in job("fake")
    assert (
        "    if: >-\n"
        "      inputs.provider == 'claude' && inputs.suite != 'switched-off-rehearsal'\n"
        "      && inputs.suite != 'switched-off-all' && inputs.suite != 'notify-timing'\n"
        "      && inputs.suite != 'long-job'\n"
    ) in job("claude")
    assert "make switched-off-rehearsal" in job("fake")
    assert "rehears" not in job("claude").split("    steps:")[1]


def test_the_timed_notification_run_never_reaches_the_job_with_the_key() -> None:
    # Its `if` is pinned with the rehearsal's above: the fake job takes it
    # whatever provider was picked, and the job with the key never does.
    assert "make notify-timing" in job("fake")
    assert "notify-timing" not in job("claude").split("    steps:")[1]


def test_the_key_reaches_a_step_only_after_the_refusals() -> None:
    claude = steps("claude")
    # No secret outside a step: not in the job's own `env`.
    assert "secrets." not in job("claude").split("    steps:")[0]
    with_key = [i for i, step in enumerate(claude) if "secrets." in step]
    off_main = index(claude, "name: Refuse a switched-off run off main")
    entry = index(claude, 'switched_off.py dispatch "$SWITCHED_OFF" claude "$MODEL"')
    assert off_main == 0
    assert "if: inputs.suite == 'switched-off' && github.ref != 'refs/heads/main'" in claude[0]
    assert "if: inputs.suite == 'switched-off'\n" in claude[entry]
    assert off_main < entry < min(with_key)
    run = index(claude, "SWITCHED_OFF_PROVIDER: claude")
    assert run in with_key
    assert "if: inputs.suite == 'switched-off'\n" in claude[run]
    assert "\n          make switched-off\n" in claude[run]


def test_the_job_on_the_fake_provider_checks_the_entry_before_it_runs_it() -> None:
    fake = steps("fake")
    entry = index(fake, 'switched_off.py dispatch "$SWITCHED_OFF" fake')
    assert entry < index(fake, "\n          make switched-off\n")
    assert "if: inputs.suite == 'switched-off' && github.ref != 'refs/heads/main'" in "".join(fake)


def test_the_reviewer_sees_which_entry_gets_the_key() -> None:
    name = job("claude").split("    if:")[0]
    assert "format('switched-off {0}', inputs.switched_off)" in name


# Edits, stacks and the list of the fake provider


def test_two_edits_of_one_file_both_land_in_the_lists_order(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\ny = 2\n")
    first = switched_off.Edit("a.py", "x = 1\n", "x = 3\n")
    second = switched_off.Edit("a.py", "y = 2\n", "y = 4\n")
    assert switched_off.edited_files((first, second), tmp_path) == {"a.py": "x = 3\ny = 4\n"}
    # Each edit must occur once in the text the edits before it left.
    again = switched_off.Edit("a.py", "x = 1\n", "x = 5\n")
    with pytest.raises(ValueError, match="0 times"):
        switched_off.edited_files((first, again), tmp_path)


def test_the_check_reads_an_entrys_edits_of_one_file_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each edit by itself matches the file once; the second no longer matches after the first."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_x.py").write_text("def test_y():\n    assert x\n")
    edits = (
        switched_off.Edit("src/a.py", "x = 1\n", "x = 2\n"),
        switched_off.Edit("src/a.py", "x = 1\n", "x = 3\n"),
    )
    entry = replace(ENTRY, stack="none", edits=edits, expect=(switched_off.Expect(NODE, "x"),))
    monkeypatch.setattr(switched_off, "ENTRIES", {"twice": entry})
    assert switched_off.check(tmp_path) == [
        "twice: src/a.py: the edit's text occurs 0 times, not once"
    ]
    monkeypatch.setattr(switched_off, "ENTRIES", {"once": replace(entry, edits=edits[:1])})
    assert switched_off.check(tmp_path) == []


TWO_TESTS = """\
LIMIT = 5


def test_y():
    total = 9
    assert total <= LIMIT


def test_z():
    assert total <= BUDGET
"""


def test_an_assertion_only_in_another_test_of_the_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_x.py").write_text(TWO_TESTS)
    elsewhere = replace(ENTRY, stack="none")
    monkeypatch.setattr(switched_off, "ENTRIES", {"elsewhere": elsewhere})
    assert switched_off.check(tmp_path) == [
        f"elsewhere: {NODE} has no 'total <= BUDGET': not in the test, a function of its"
        " file it calls, or a constant of its file either names"
    ]
    own = replace(elsewhere, expect=(switched_off.Expect(NODE, "assert total <= LIMIT"),))
    monkeypatch.setattr(switched_off, "ENTRIES", {"own": own})
    assert switched_off.check(tmp_path) == []


HELPERS = """\
import pytest

from .helpers import imported

PARTS = ("the job " "did not end", "unread")
MESSAGE = "a stuck job"


def helper(done):
    assert done, PARTS


def nested(gone):
    assert gone


def uncalled():
    assert never


def calls_nested():
    nested(False)


@pytest.mark.parametrize("case", ["a"])
def test_y(case):
    helper(case)
    calls_nested()
    imported()
    assert case, MESSAGE
"""


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("assert case, MESSAGE", True),
        # A function of the file the test calls, and a constant that one names.
        ("assert done, PARTS", True),
        # Its value: a message split over lines is found.
        ("the job did not end", True),
        ("a stuck job", True),
        # Only what the test calls itself, not what a helper calls.
        ("assert gone", False),
        ("assert never", False),
        # A helper from another file is not read.
        ("assert imported_done", False),
    ],
)
def test_an_assertion_counts_in_the_test_what_it_calls_and_the_constants_either_names(
    tmp_path: Path, text: str, found: bool
) -> None:
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_x.py").write_text(HELPERS)
    (tmp_path / "tests" / "unit" / "helpers.py").write_text(
        "def imported():\n    assert imported_done\n"
    )
    problem = switched_off.expect_problem(switched_off.Expect(f"{NODE}[a]", text), tmp_path)
    assert (problem is None) is found, problem


SHADOWED = """\
import pytest

LIMIT = "assert under_limit"


def helper(*args):
    assert in_helper


def test_y(helper):
    helper()
"""


def test_a_name_the_test_binds_is_not_read_as_a_function_of_its_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The test calls its fixture `helper`, not the file's `helper`: the entry is refused."""
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_x.py").write_text(SHADOWED)
    entry = replace(ENTRY, stack="none", expect=(switched_off.Expect(NODE, "assert in_helper"),))
    monkeypatch.setattr(switched_off, "ENTRIES", {"shadowed": entry})
    assert switched_off.check(tmp_path) == [
        f"shadowed: {NODE} has no 'assert in_helper': not in the test, a function of its"
        " file it calls, or a constant of its file either names"
    ]


@pytest.mark.parametrize(
    "body",
    [
        "def test_y(*helper):\n    helper()",
        "def test_y(**helper):\n    helper()",
        "def test_y(x, /, *, helper):\n    helper()",
        "def test_y():\n    helper = print\n    helper()",
        "def test_y():\n    helper: object = print\n    helper()",
        "def test_y():\n    for helper in [print]:\n        helper()",
        "def test_y():\n    with open('x') as helper:\n        helper()",
        "def test_y():\n    if (helper := print):\n        helper()",
        "def test_y():\n    [helper() for helper in [print]]",
        "def test_y():\n    import helper\n    helper()",
        "def test_y():\n    from os import sep as helper\n    helper()",
        "def test_y():\n    try:\n        pass\n    except Exception as helper:\n        helper()",
        "def test_y():\n    def helper():\n        pass\n    helper()",
        "def test_y():\n    class helper:\n        pass\n    helper()",
        "def test_y():\n    match 1:\n        case helper:\n            helper()",
        "def test_y():\n    match [1]:\n        case [*helper]:\n            helper()",
        "def test_y():\n    match {}:\n        case {**helper}:\n            helper()",
        "def test_y[helper]():\n    helper()",
        # A constant's name, bound in the test: the constant is not read either.
        "def test_y():\n    LIMIT = 1\n    assert LIMIT",
        # Nor in the helper it calls.
        "def test_y():\n    helper()\n\n\ndef helper():\n    LIMIT = 1\n    assert LIMIT",
        # Bound in a nested function only: it counts for the whole test, so the lookup
        # reads less, never more.
        "def test_y():\n    helper()\n    def inner(helper):\n        pass",
    ],
)
def test_no_name_the_test_binds_is_looked_up_at_the_top_of_its_file(body: str) -> None:
    source = SHADOWED.replace("def test_y(helper):\n    helper()\n", body + "\n")
    texts = switched_off.searched(source, "test_y")
    assert texts is not None
    assert not any("in_helper" in text or "under_limit" in text for text in texts), texts


@pytest.mark.parametrize(
    ("body", "text"),
    [
        ("def test_y():\n    helper()", "in_helper"),
        ("def test_y(other):\n    helper(other)", "in_helper"),
        ("def test_y():\n    assert LIMIT", "under_limit"),
    ],
)
def test_a_name_the_test_does_not_bind_is_still_looked_up(body: str, text: str) -> None:
    source = SHADOWED.replace("def test_y(helper):\n    helper()\n", body + "\n")
    texts = switched_off.searched(source, "test_y")
    assert texts is not None
    assert any(text in found for found in texts), texts


COMMENTED = '''\
def helper(done):
    """assert helper_doc"""
    assert done  # assert helper_comment


def test_y():
    """Ünïcode first. assert doc_only"""
    # assert comment_only
    helper(True)
    assert x == "éééé"  # éé assert trailing_comment
    assert real_one
'''


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("assert real_one", True),
        ("assert done", True),
        # Code before a comment on a line of wide characters is kept whole: tokenize
        # counts characters, the tree counts bytes.
        ('assert x == "éééé"', True),
        # No assertion prints a docstring or a comment.
        ("assert doc_only", False),
        ("assert comment_only", False),
        ("assert trailing_comment", False),
        ("assert helper_doc", False),
        ("assert helper_comment", False),
    ],
)
def test_a_docstring_or_a_comment_is_no_assertion(tmp_path: Path, text: str, found: bool) -> None:
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_x.py").write_text(COMMENTED)
    problem = switched_off.expect_problem(switched_off.Expect(NODE, text), tmp_path)
    assert (problem is None) is found, problem


# A line break of str.splitlines that Python's own parser does not count, in a string
# and a comment above the test; and a line that ends at a lone \r, which tokenize only
# sees when it reads with newline="".
@pytest.mark.parametrize(
    "source",
    [
        f'X = "a{sep}b"  # {sep}\n\n\ndef test_y():\n    """assert doc_only"""\n'
        "    # assert comment_only\n    assert real_one\n"
        for sep in ("\x0c", "\x0b", "\x1c", "\x85", "\u2028")
    ]
    + [
        'X = 1\r# note\r\r\rdef test_y():\r    """assert doc_only"""\r'
        "    # assert comment_only\r    assert real_one\r"
    ],
)
def test_a_blank_lands_on_the_line_the_tree_counts(source: str) -> None:
    texts = switched_off.searched(source, "test_y")
    assert texts is not None
    assert any("assert real_one" in text for text in texts)
    assert not any("doc_only" in text or "comment_only" in text for text in texts), texts


def test_a_test_file_that_is_not_python_or_lacks_the_test_is_a_problem(tmp_path: Path) -> None:
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    expect = switched_off.Expect(NODE, "assert")
    (tmp_path / "tests" / "unit" / "test_x.py").write_text("def test_y(:\n")
    assert switched_off.expect_problem(expect, tmp_path) == (
        "tests/unit/test_x.py cannot be read as Python: invalid syntax, line 1"
    )
    # A function of that name inside a class or another function is not the test.
    (tmp_path / "tests" / "unit" / "test_x.py").write_text(
        "class T:\n    def test_y(self):\n        assert x\n"
    )
    assert switched_off.expect_problem(expect, tmp_path) == f"no test {NODE}"
    assert switched_off.expect_problem(expect, tmp_path / "missing") == f"no test {NODE}"


def test_pytest_collects_every_listed_test() -> None:
    assert switched_off.uncollected() == []


def test_a_listed_parameter_that_no_longer_exists_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_x.py").write_text(
        textwrap.dedent(
            """\
            import pytest

            @pytest.mark.parametrize("case", ["new"])
            def test_y(case):
                assert case
            """
        )
    )
    stale = f"{NODE}[old]"
    entry = replace(ENTRY, expect=(switched_off.Expect(stale, "assert"),))
    monkeypatch.setattr(switched_off, "ENTRIES", {"stale": entry})
    assert switched_off.uncollected(tmp_path) == [f"pytest collects no test {stale}"]

    current = replace(ENTRY, expect=(switched_off.Expect(f"{NODE}[new]", "assert"),))
    monkeypatch.setattr(switched_off, "ENTRIES", {"current": current})
    assert switched_off.uncollected(tmp_path) == []


def test_a_listed_file_pytest_cannot_collect_is_a_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_x.py").write_text("def test_y(:\n")
    entry = replace(ENTRY, expect=(switched_off.Expect(NODE, "assert"),))
    monkeypatch.setattr(switched_off, "ENTRIES", {"broken": entry})
    problems = switched_off.uncollected(tmp_path)
    assert len(problems) == 1
    problem = problems[0]
    assert problem.startswith("pytest could not collect the listed tests: exit ")
    assert "tests/unit/test_x.py" in problem


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("PYTEST_ADDOPTS", "-q"),
        ("PYTEST_ADDOPTS", "-v"),
        ("PYTEST_ADDOPTS", "-k nothing_matches"),
        ("PYTEST_PLUGINS", "no_such_plugin"),
    ],
)
def test_pytest_settings_in_the_environment_do_not_change_the_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_x.py").write_text("def test_y():\n    assert True\n")
    entry = replace(ENTRY, expect=(switched_off.Expect(NODE, "assert"),))
    monkeypatch.setattr(switched_off, "ENTRIES", {"listed": entry})
    monkeypatch.setenv(variable, value)
    assert switched_off.uncollected(tmp_path) == []


def test_a_listed_file_with_no_tests_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_x.py").write_text("x = 1\n")
    entry = replace(ENTRY, expect=(switched_off.Expect(NODE, "assert"),))
    monkeypatch.setattr(switched_off, "ENTRIES", {"empty": entry})
    assert switched_off.uncollected(tmp_path) == [
        "pytest could not collect the listed tests: exit 5: no tests collected"
    ]


def test_the_check_command_fails_on_a_test_pytest_does_not_collect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(switched_off, "check", list)
    monkeypatch.setattr(switched_off, "uncollected", lambda: ["pytest collects no test x"])
    assert switched_off.main(["check"]) == 1


def test_an_edit_of_a_migration_is_made_like_one_of_the_source() -> None:
    """Both of the entry's edits land in the one migration file, and nothing else changes."""
    entry = switched_off.ENTRIES["refusal-triggers-off"]
    path = switched_off.CHAIN_MIGRATION
    assert path.startswith("migrations/")
    texts = switched_off.edited_files(entry.edits)
    assert list(texts) == [path]
    before = (ROOT / path).read_text()
    assert before.count("CREATE TRIGGER steps_no_") == 2
    assert texts[path].count("CREATE TRIGGER steps_no_") == 0
    assert texts[path].count('"SELECT 1"  # switched off') == 2
    compile(texts[path], path, "exec")


@pytest.mark.parametrize(
    ("stack", "provider", "commands"),
    [
        ("none", "fake", []),
        ("up", "fake", [["make", "up"]]),
        ("long", "fake", [["make", "long-up"]]),
        (
            "chaos",
            "fake",
            [["docker", "compose", "-f", "docker-compose.yml",
              "-f", "compose/docker-compose.chaos.yml",
              "up", "--build", "--wait"]],
        ),
        (
            "kills",
            "fake",
            [["docker", "compose", "-f", "docker-compose.yml",
              "-f", "compose/docker-compose.kills.yml",
              "up", "--build", "--wait"]],
        ),
        (
            "kills",
            "claude",
            [["docker", "compose", "-f", "docker-compose.yml",
              "-f", "compose/docker-compose.kills.yml",
              "-f", "compose/docker-compose.claude.yml", "up", "--build", "--wait"]],
        ),
        # As `make long-job-claude`: the long stack with the Claude overlay.
        (
            "long",
            "claude",
            [["docker", "compose", "-f", "docker-compose.yml",
              "-f", "compose/docker-compose.long.yml",
              "-f", "compose/docker-compose.claude.yml", "up", "--build", "--wait"]],
        ),
        # As `make lab`: the lab's tests start the stack from these images.
        (
            "lab",
            "fake",
            [["docker", "compose", "-f", "docker-compose.yml",
              "-f", "compose/docker-compose.lab.yml",
              "build"]],
        ),
    ],
)  # fmt: skip
def test_each_stack_starts_as_its_make_target_does(
    stack: str, provider: str, commands: list[list[str]]
) -> None:
    assert switched_off.stack_commands(stack, provider) == commands


def test_a_stack_the_script_does_not_know_is_refused_and_every_entry_has_one_it_knows() -> None:
    with pytest.raises(ValueError, match="no stack 'lab2'"):
        switched_off.stack_commands("lab2", "fake")
    for entry in switched_off.ENTRIES.values():
        switched_off.stack_commands(entry.stack, entry.provider)


@pytest.mark.parametrize(
    ("stack", "node", "problem"),
    [
        ("none", "tests/integration/test_x.py::test_y", "stack 'none' runs tests/unit/ only"),
        ("none", "tests/lab/test_x.py::test_y", "stack 'none' runs tests/unit/ only"),
        ("lab", "tests/unit/test_x.py::test_y", "stack 'lab' runs tests/lab/ only"),
        ("lab", "tests/chaos/test_x.py::test_y", "stack 'lab' runs tests/lab/ only"),
        ("long", "tests/unit/test_x.py::test_y", "stack 'long' runs tests/long/ only"),
        ("long", "tests/chaos/test_x.py::test_y", "stack 'long' runs tests/long/ only"),
    ],
)
def test_a_run_with_no_stack_or_the_lab_names_only_the_tests_it_can_run(
    stack: str, node: str, problem: str
) -> None:
    fits = {
        "none": "tests/unit/test_x.py::test_y",
        "lab": "tests/lab/test_x.py::test_y",
        "long": "tests/long/test_x.py::test_y",
    }
    assert (
        switched_off.run_problems(
            replace(ENTRY, stack=stack, expect=(switched_off.Expect(fits[stack], "x"),))
        )
        == []
    )
    wrong = replace(ENTRY, stack=stack, expect=(switched_off.Expect(node, "x"),))
    assert any(problem in found for found in switched_off.run_problems(wrong))


def test_the_list_of_the_fake_provider_leaves_out_the_entries_of_the_claude_api(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = switched_off.names("fake")
    assert fake == [n for n, e in switched_off.ENTRIES.items() if e.provider == "fake"]
    assert NAME not in fake
    assert set(fake) | set(switched_off.names("claude")) == set(switched_off.ENTRIES)
    assert switched_off.main(["names", "fake"]) == 0
    assert json.loads(capsys.readouterr().out) == fake
    assert switched_off.main(["names", "claude"]) == 2


# The workflow: every entry of the fake provider, one job each

ALL = ("fake-names", "fake-entries")


def run_lines(name: str) -> list[str]:
    """The shell lines of a job's steps: each `run:` line and the block under it."""
    found, block = [], False
    for line in job(name).splitlines():
        if line.strip().startswith("run:"):
            found.append(line)
            # A literal or folded block: its lines are shell too.
            block = line.strip() in {f"run: {style}" for style in ("|", "|-", ">", ">-")}
        elif block and line.startswith("          "):
            found.append(line)
        else:
            block = False
    return found


def test_the_jobs_of_every_entry_hold_no_secret_and_read_no_input_but_the_suite() -> None:
    for name in ALL:
        text = job(name)
        assert not [form for form in SECRET_FORMS if form in text]
        assert "environment:" not in text
        assert "SWITCHED_OFF_PROVIDER" not in text
        assert [line for line in text.splitlines() if "inputs." in line] == [
            "    if: inputs.suite == 'switched-off-all'"
        ]
        # No expression is pasted into a shell line: values reach it through env.
        assert run_lines(name)
        assert not [line for line in run_lines(name) if "${{" in line]


def test_the_names_of_the_matrix_come_from_mains_list_of_the_fake_provider() -> None:
    names = steps("fake-names")
    assert index(names, "name: Refuse a switched-off run off main") == 0
    assert "if: github.ref != 'refs/heads/main'" in names[0]
    assert index(names, "switched_off.py names fake") > index(names, "actions/checkout@")
    entries = job("fake-entries")
    assert "    needs: fake-names\n" in entries
    assert "        entry: ${{ fromJSON(needs.fake-names.outputs.names || '[\"\"]') }}\n" in entries
    assert "      fail-fast: false\n" in entries
    assert "      SWITCHED_OFF: ${{ matrix.entry }}\n" in entries
    assert "    name: switched-off ${{ matrix.entry }} on the fake provider\n" in entries


def test_each_entry_is_refused_off_main_and_checked_before_it_runs() -> None:
    each = steps("fake-entries")
    assert index(each, "name: Refuse a switched-off run off main") == 0
    assert "if: github.ref != 'refs/heads/main'" in each[0]
    entry = index(each, 'switched_off.py dispatch "$SWITCHED_OFF" fake')
    assert "rehears" not in job("fake-entries")
    assert entry < index(each, "\n          make switched-off\n")


def seeded(tmp_path: Path, entry: Any) -> dict[str, str]:
    """Each file the entry edits, copied from the checkout to `tmp_path`: the originals."""
    originals = {edit.path: (ROOT / edit.path).read_text() for edit in entry.edits}
    for path, text in originals.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    return originals


# What a run that started a stack ends with.
ENDED = [
    ["docker", "compose", "-f", "docker-compose.yml", "down", "--remove-orphans"],
    ["docker", "image", "rm", "--force", "agent-runtime:dev"],
]


@pytest.mark.parametrize(
    ("name", "started"),
    [("tool-timeout-off", [["make", "up"]]), ("workspace-walk-stop-off", [])],
)
def test_a_run_makes_every_edit_and_starts_only_its_stack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, started: list[list[str]]
) -> None:
    """The edits are read from `tmp_path` and written there; nothing starts."""
    entry = switched_off.ENTRIES[name]
    originals = seeded(tmp_path, entry)
    commands: list[list[str]] = []
    while_tested: list[dict[str, str]] = []

    def sh(*args: str, env: Any) -> None:
        commands.append(list(args))

    def pytest_run(*args: Any, **more: Any) -> int:
        while_tested.append({path: (tmp_path / path).read_text() for path in originals})
        return 1

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", sh)
    monkeypatch.setattr(switched_off, "run_tests", pytest_run)
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)
    # No junit file: the run is wrong, and has edited the files and started its stack.
    assert switched_off.run(name) == 1
    assert commands[0][:3] == ["git", "--no-pager", "diff"]
    # A run that started a stack takes it down and removes its image; one with none does not.
    assert commands[1:] == started + (ENDED if started else [])
    expected = switched_off.edited_files(entry.edits, ROOT)
    assert while_tested == [expected]
    for edit in entry.edits:
        assert edit.new in expected[edit.path]
    # And the files are back.
    assert {path: (tmp_path / path).read_text() for path in originals} == originals


@pytest.mark.parametrize("fails", ["stack", "pytest"])
def test_a_run_that_raises_puts_the_files_back_before_it_stops_the_stack_and_removes_the_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """The start of the stack fails, or Ctrl-C stops pytest: the run raises, and still ends."""
    entry = switched_off.ENTRIES["refusal-triggers-off"]
    originals = seeded(tmp_path, entry)
    # Each command, and whether every edited file was back to its original then.
    happened: list[tuple[list[str], bool]] = []

    def back() -> bool:
        return all((tmp_path / path).read_text() == text for path, text in originals.items())

    def sh(*args: str, env: Any) -> None:
        happened.append((list(args), back()))
        if fails == "stack" and list(args) == ["make", "up"]:
            raise subprocess.CalledProcessError(2, list(args))

    def pytest_run(args: list[str], **more: Any) -> int:
        happened.append((list(args[:5]), back()))
        raise KeyboardInterrupt

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", sh)
    monkeypatch.setattr(switched_off, "run_tests", pytest_run)
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)

    raised = subprocess.CalledProcessError if fails == "stack" else KeyboardInterrupt
    with pytest.raises(raised):
        switched_off.run("refusal-triggers-off")
    assert {path: (tmp_path / path).read_text() for path in originals} == originals
    failed = ["make", "up"] if fails == "stack" else PYTEST
    at = [command for command, _ in happened].index(failed)
    # The edits were in place when it failed, and back before the stack was stopped.
    assert happened[at] == (failed, False)
    assert happened[at + 1 :] == [(ENDED[0], True), (ENDED[1], True)]


def test_a_run_that_fails_before_its_stack_starts_takes_no_stack_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The diff of the edits fails: no stack command ran, so a stack already up stays up."""
    entry = switched_off.ENTRIES["tool-timeout-off"]
    originals = seeded(tmp_path, entry)
    commands: list[list[str]] = []

    def sh(*args: str, env: Any) -> None:
        commands.append(list(args))
        if args[:2] == ("git", "--no-pager"):
            raise subprocess.CalledProcessError(128, list(args))

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", sh)
    monkeypatch.setattr(switched_off, "run_tests", lambda *a, **k: pytest.fail("tests ran"))
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)

    with pytest.raises(subprocess.CalledProcessError):
        switched_off.run("tool-timeout-off")
    assert [command[:3] for command in commands] == [["git", "--no-pager", "diff"]]
    assert {path: (tmp_path / path).read_text() for path in originals} == originals


@pytest.mark.parametrize(("name", "said"), [("refusal-triggers-off", True), ("budget-off", False)])
def test_a_run_that_edited_a_migration_says_make_clean_is_needed_and_deletes_no_volume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    said: bool,
) -> None:
    """The database keeps the schema the edited migration made. Only `make clean` deletes it."""
    seeded(tmp_path, switched_off.ENTRIES[name])
    commands: list[list[str]] = []
    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", lambda *args, env: commands.append(list(args)))
    monkeypatch.setattr(switched_off, "run_tests", lambda *a, **k: 1)
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)

    assert switched_off.run(name) == 1
    out = capsys.readouterr().out
    assert ("`make clean` deletes it with every job; this run deleted no volume." in out) is said
    assert commands[-2:] == ENDED
    assert [c for c in commands if {"--volumes", "-v"} & set(c) or "volume" in " ".join(c)] == []


def test_the_stack_goes_down_also_when_its_command_cannot_be_printed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After SIGHUP from a closed terminal, a write to it fails with EIO."""
    ran: list[list[str]] = []

    class Gone:
        def write(self, text: str) -> int:
            raise OSError(5, "Input/output error")

        def flush(self) -> None:
            raise OSError(5, "Input/output error")

    monkeypatch.setattr(switched_off.subprocess, "Popen", commands_that_end(ran))
    monkeypatch.setattr(sys, "stdout", Gone())
    switched_off._sh(*ENDED[0], env={})
    assert ran == [ENDED[0]]


def commands_that_end(ran: list[list[str]], status: int = 0) -> Any:
    """A stand-in for Popen: each command is listed in `ran` and ends with `status` at once.

    One started outside a session of its own fails the test: a terminal's
    Ctrl-C would reach it.
    """

    class Command:
        pid = 4242

        def __init__(self, args: list[str], **more: Any) -> None:
            assert more["start_new_session"] is True
            ran.append(list(args))

        def wait(self, timeout: float | None = None) -> int:
            return status

    return Command


def test_each_command_of_a_run_is_in_a_session_of_its_own_and_fails_on_its_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A terminal's Ctrl-C reaches the script alone, which stops the command or lets it end."""
    ran: list[list[str]] = []
    monkeypatch.setattr(switched_off.subprocess, "Popen", commands_that_end(ran, status=3))
    with pytest.raises(subprocess.CalledProcessError) as failed:
        switched_off._sh(*ENDED[0], env={})
    assert (failed.value.returncode, failed.value.cmd) == (3, ENDED[0])
    assert ran == [ENDED[0]]


def test_a_stop_that_fails_still_removes_the_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []

    def sh(*args: str, env: Any) -> None:
        commands.append(list(args))
        if list(args) == ENDED[0]:
            raise subprocess.CalledProcessError(1, list(args))

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_sh", sh)
    (tmp_path / "src").mkdir()
    with pytest.raises(subprocess.CalledProcessError):
        switched_off.end_run({"src/x.py": "original\n"}, True, {})
    assert commands == ENDED
    assert (tmp_path / "src/x.py").read_text() == "original\n"


def test_a_file_that_cannot_be_put_back_still_takes_the_stack_down_and_removes_the_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_sh", lambda *args, env: commands.append(list(args)))
    # Its folder is missing: the write raises.
    with pytest.raises(FileNotFoundError):
        switched_off.end_run({"src/x.py": "original\n"}, True, {})
    assert commands == ENDED


def test_a_file_that_cannot_be_put_back_still_lets_the_next_one_back_and_every_error_is_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first file's folder is missing and the stop fails: both are named, at the end."""
    commands: list[list[str]] = []

    def sh(*args: str, env: Any) -> None:
        commands.append(list(args))
        if list(args) == ENDED[0]:
            raise subprocess.CalledProcessError(1, list(args))

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_sh", sh)
    (tmp_path / "src").mkdir()
    (tmp_path / "src/y.py").write_text("edited\n")
    with pytest.raises(ExceptionGroup) as raised:
        switched_off.end_run({"gone/x.py": "original\n", "src/y.py": "original\n"}, True, {})
    assert (tmp_path / "src/y.py").read_text() == "original\n"
    assert commands == ENDED
    first, second = raised.value.exceptions
    assert isinstance(first, FileNotFoundError)
    assert first.filename == str(tmp_path / "gone/x.py")
    assert isinstance(second, subprocess.CalledProcessError)
    assert second.cmd == ENDED[0]


def test_a_stop_that_fails_after_an_edited_migration_still_says_make_clean_is_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def sh(*args: str, env: Any) -> None:
        if list(args) == ENDED[0]:
            raise subprocess.CalledProcessError(1, list(args))

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_sh", sh)
    (tmp_path / "migrations").mkdir()
    with pytest.raises(subprocess.CalledProcessError):
        switched_off.end_run({"migrations/x.py": "original\n"}, True, {})
    assert "`make clean` deletes it with every job" in capsys.readouterr().out


@pytest.fixture
def guarded() -> Iterator[None]:
    """Ctrl-C raises KeyboardInterrupt; SIGTERM and SIGHUP fail the test unless the script
    handles them. The handlers before are put back after."""
    before = {
        signal.SIGINT: signal.signal(signal.SIGINT, signal.default_int_handler),
        **{signum: signal.signal(signum, reached_the_test) for signum in STOPS},
    }
    try:
        yield
    finally:
        for signum, handler in before.items():
            signal.signal(signum, handler)


@pytest.mark.parametrize(
    "signum",
    [signal.SIGINT, signal.SIGTERM, signal.SIGHUP],
    ids=["SIGINT", "SIGTERM", "SIGHUP"],
)
@pytest.mark.usefixtures("guarded")
def test_a_signal_during_the_end_waits_until_the_stack_is_down_and_the_image_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signum: signal.Signals
) -> None:
    """Ctrl-C, a kill or a closed terminal while the stack goes down: it is raised after."""
    entry = switched_off.ENTRIES["tool-timeout-off"]
    originals = seeded(tmp_path, entry)
    commands: list[list[str]] = []

    def sh(*args: str, env: Any) -> None:
        if list(args) == ENDED[0]:
            os.kill(os.getpid(), signum)
            # Reached only when the signal did not cut the `down` short.
            commands.append(list(args))
        elif list(args) == ENDED[1]:
            commands.append(list(args))

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", sh)
    monkeypatch.setattr(switched_off, "run_tests", lambda *args, **more: 1)
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)

    with pytest.raises((KeyboardInterrupt, SystemExit)) as stopped:
        switched_off.run("tool-timeout-off")
    if signum == signal.SIGINT:
        assert type(stopped.value) is KeyboardInterrupt
    else:
        assert isinstance(stopped.value, SystemExit)
        assert stopped.value.code == 128 + signum
    assert commands == ENDED
    assert {path: (tmp_path / path).read_text() for path in originals} == originals
    # The handlers are put back.
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    assert all(signal.getsignal(stop) is reached_the_test for stop in STOPS)


def test_a_keyed_run_counts_and_ends_without_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stack's start gets the key, for the Claude overlay. The count and the end do not."""
    seeded(tmp_path, KEYED)
    calls: list[tuple[list[str], dict[str, str]]] = []

    def unfinished_jobs(env: Any) -> int:
        calls.append((["count"], dict(env)))
        return 0

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", lambda *args, env: calls.append((list(args), env)))
    monkeypatch.setattr(switched_off, "run_tests", lambda *args, **more: 1)
    monkeypatch.setattr(switched_off, "unfinished_jobs", unfinished_jobs)
    monkeypatch.setenv("SWITCHED_OFF_PROVIDER", "claude")
    monkeypatch.setenv("CLAUDE_API_KEY", "sk-ant-not-a-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-not-a-key-either")
    monkeypatch.setenv("LONG_JOB_SEED", "00112233")

    assert switched_off.run(NAME) == 1
    commands = [args for args, _ in calls]
    assert commands[0] == ["count"]
    assert commands[-2:] == ENDED
    assert "CLAUDE_API_KEY" in calls[2][1]  # the stack's start
    for _, env in [calls[0], *calls[-2:]]:
        assert not {"CLAUDE_API_KEY", "ANTHROPIC_API_KEY", "LONG_JOB_SEED"} & env.keys()


# Ctrl-C during the tests: they end before the run does


def interrupted_tests(
    monkeypatch: pytest.MonkeyPatch, events: list[tuple[Any, ...]], cuts: int = 1
) -> None:
    """The tests' process as `run_tests` starts it, with its first `cuts` waits cut by Ctrl-C.

    Each start, wait and signal to its group lands in `events`. Asked with
    signal 0, the group answers that every process of it has gone.
    """

    class Tests:
        pid = 4242

        def __init__(self, args: list[str], **more: Any) -> None:
            events.append(("tests started", more["start_new_session"]))

        def wait(self, timeout: float | None = None) -> int:
            nonlocal cuts
            if cuts:
                cuts -= 1
                events.append(("Ctrl-C",))
                raise KeyboardInterrupt
            events.append(("waited",))
            return -2

    def killpg(group: int, signum: int) -> None:
        assert group == Tests.pid
        if signum == 0:
            raise ProcessLookupError
        events.append(("signal", signal.Signals(signum).name))

    monkeypatch.setattr(switched_off.subprocess, "Popen", Tests)
    monkeypatch.setattr(switched_off.os, "killpg", killpg)


@pytest.mark.parametrize("name", ["tool-timeout-off", "long-notices-dropped"])
def test_after_ctrl_c_the_tests_have_ended_before_the_run_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A run, and the long-job entry's phase: SIGINT to the tests' group, a wait, the end."""
    entry = switched_off.ENTRIES[name]
    seeded(tmp_path, entry)
    events: list[tuple[Any, ...]] = []
    interrupted_tests(monkeypatch, events)
    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", lambda *args, env: events.append(("sh", list(args))))
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)

    with pytest.raises(KeyboardInterrupt):
        switched_off.run(name, rehearsal=entry.provider == "claude")
    at = [event[0] for event in events].index("tests started")
    assert events[at:] == [
        # In a session of their own: a Ctrl-C at the terminal reaches the script alone.
        ("tests started", True),
        ("Ctrl-C",),
        ("signal", "SIGINT"),
        ("waited",),
        *[("sh", command) for command in ENDED],
    ]


def test_a_second_ctrl_c_kills_the_tests_and_still_waits_for_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[Any, ...]] = []
    interrupted_tests(monkeypatch, events, cuts=2)
    with pytest.raises(KeyboardInterrupt):
        switched_off.run_tests(PYTEST, env={})
    assert [event[0] for event in events] == [
        "tests started",
        "Ctrl-C",
        "signal",
        "Ctrl-C",
        "signal",
        "waited",
    ]
    assert [event[1] for event in events if event[0] == "signal"] == ["SIGINT", "SIGKILL"]


def test_a_stack_start_cut_by_ctrl_c_is_stopped_and_waited_for_as_the_tests_are(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No part of the start runs on while the run takes its stack down."""
    events: list[tuple[Any, ...]] = []
    interrupted_tests(monkeypatch, events)
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    with pytest.raises(KeyboardInterrupt):
        switched_off._sh("make", "up", env={})
    assert events == [("tests started", True), ("Ctrl-C",), ("signal", "SIGINT"), ("waited",)]


def test_tests_that_ended_just_as_ctrl_c_came_still_end_the_run_as_ctrl_c_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No group is left to signal: the run still raises Ctrl-C, after its stack went down."""
    seeded(tmp_path, switched_off.ENTRIES["tool-timeout-off"])
    events: list[tuple[Any, ...]] = []
    interrupted_tests(monkeypatch, events)

    def gone(group: int, signum: int) -> None:
        events.append(("no group", signum))
        raise ProcessLookupError

    monkeypatch.setattr(switched_off.os, "killpg", gone)
    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", lambda *args, env: events.append(("sh", list(args))))
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)

    with pytest.raises(KeyboardInterrupt):
        switched_off.run("tool-timeout-off")
    at = [event[0] for event in events].index("tests started")
    assert events[at:] == [
        ("tests started", True),
        ("Ctrl-C",),
        ("no group", signal.SIGINT),
        ("waited",),
        ("no group", 0),
        *[("sh", command) for command in ENDED],
    ]


# Stands for `uv run pytest`: starts its child, the tests, and ends at once on SIGINT.
UV = """
import os, signal, subprocess, sys, time
signal.signal(signal.SIGINT, lambda *_: os._exit(130))
subprocess.Popen([sys.executable, "-c", sys.argv[1], *sys.argv[2:]])
time.sleep(600)
"""
# A teardown that traps SIGINT and keeps working for a second, as a `docker compose up` does.
TRAPS = """
import os, pathlib, signal, sys, time
marks, stop = pathlib.Path(sys.argv[1]), []
signal.signal(signal.SIGINT, lambda *_: stop.append(True))
(marks / "ready").write_text(str(os.getpid()))
while not stop:
    time.sleep(0.05)
time.sleep(1)
(marks / "ended").write_text("")
"""
# One that ignores SIGINT.
IGNORES = """
import os, pathlib, signal, sys, time
signal.signal(signal.SIGINT, signal.SIG_IGN)
(pathlib.Path(sys.argv[1]) / "ready").write_text(str(os.getpid()))
time.sleep(600)
"""


def reached_the_test(signum: int, frame: object) -> None:
    raise AssertionError(f"{signal.Signals(signum).name} reached the test, not the script")


@pytest.fixture
def real_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., list[subprocess.Popen[bytes]]]]:
    """Make `run_tests` start UV with a grandchild in place of pytest; signal once it is ready.

    The signal, SIGINT unless named, is sent to this process only, as a
    terminal's Ctrl-C reaches the script and not the tests' own session.
    SIGINT raises KeyboardInterrupt here even when pytest was started with
    it ignored. SIGTERM and SIGHUP fail the test unless the script handles
    them. The grandchild writes its marks to `tmp_path / "marks"`.
    """
    marks = tmp_path / "marks"
    marks.mkdir()
    real = subprocess.Popen
    started: list[subprocess.Popen[bytes]] = []
    over = threading.Event()

    def start(grandchild: str, signum: int = signal.SIGINT) -> list[subprocess.Popen[bytes]]:
        def popen(args: list[str], **more: Any) -> subprocess.Popen[bytes]:
            started.append(real([sys.executable, "-c", UV, grandchild, str(marks)], **more))
            return started[-1]

        def send() -> None:
            deadline = time.monotonic() + 60
            while not (marks / "ready").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            if not over.is_set():
                os.kill(os.getpid(), signum)

        monkeypatch.setattr(switched_off.subprocess, "Popen", popen)
        threading.Thread(target=send, daemon=True).start()
        return started

    before = {
        signal.SIGINT: signal.signal(signal.SIGINT, signal.default_int_handler),
        **{signum: signal.signal(signum, reached_the_test) for signum in STOPS},
    }
    try:
        yield start
    finally:
        over.set()
        for tests in started:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(tests.pid, signal.SIGKILL)
            tests.kill()
            tests.wait()
        if (marks / "ready").exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int((marks / "ready").read_text()), signal.SIGKILL)
        for signum, handler in before.items():
            signal.signal(signum, handler)


# A kill and a closed terminal.
STOPS = (signal.SIGTERM, signal.SIGHUP)


def down_after_the_teardown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """`run` of an entry with a stack, stubbed but for its tests: whether TRAPS had ended at
    the `down`."""
    seeded(tmp_path, switched_off.ENTRIES["tool-timeout-off"])
    ended_at_the_down: list[bool] = []

    def sh(*args: str, env: Any) -> None:
        if list(args) == ENDED[0]:
            ended_at_the_down.append((tmp_path / "marks" / "ended").exists())

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", sh)
    monkeypatch.setattr(switched_off, "STOP_WAIT", 20.0)
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)
    return ended_at_the_down


def test_after_ctrl_c_a_process_of_the_tests_that_traps_it_has_ended_before_the_stack_goes_down(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    real_tests: Callable[..., list[subprocess.Popen[bytes]]],
) -> None:
    """Real processes: the tests' own child outlives their first process, and is waited for."""
    ended_at_the_down = down_after_the_teardown(tmp_path, monkeypatch)
    real_tests(TRAPS)
    with pytest.raises(KeyboardInterrupt):
        switched_off.run("tool-timeout-off")
    assert ended_at_the_down == [True]


@pytest.mark.parametrize("signum", STOPS, ids=[signum.name for signum in STOPS])
def test_a_kill_or_a_closed_terminal_ends_the_tests_as_ctrl_c_does_before_the_stack_goes_down(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    real_tests: Callable[..., list[subprocess.Popen[bytes]]],
    signum: signal.Signals,
) -> None:
    """SIGTERM or SIGHUP to the script while the tests run; it then exits 128 + the signal."""
    ended_at_the_down = down_after_the_teardown(tmp_path, monkeypatch)
    real_tests(TRAPS, signum)
    with pytest.raises(SystemExit) as stopped:
        switched_off.run("tool-timeout-off")
    assert stopped.value.code == 128 + signum
    assert ended_at_the_down == [True]
    # Its handler is put back.
    assert signal.getsignal(signum) is reached_the_test


@pytest.mark.parametrize(
    ("name", "start"),
    [("tool-timeout-off", ["make", "up"]), ("long-notices-dropped", ["make", "long-up"])],
)
@pytest.mark.parametrize("signum", STOPS, ids=[signum.name for signum in STOPS])
@pytest.mark.usefixtures("guarded")
def test_a_kill_or_a_closed_terminal_during_the_stack_start_ends_the_run_as_ctrl_c_does(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    start: list[str],
    signum: signal.Signals,
) -> None:
    """A run, and the long-job entry's control: files back, stack down, image removed."""
    entry = switched_off.ENTRIES[name]
    originals = seeded(tmp_path, entry)
    commands: list[list[str]] = []
    # Whether every edited file was back to its original at each command.
    back: list[bool] = []

    def sh(*args: str, env: Any) -> None:
        commands.append(list(args))
        back.append(all((tmp_path / p).read_text() == t for p, t in originals.items()))
        if list(args) == start:
            os.kill(os.getpid(), signum)

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", sh)
    monkeypatch.setattr(switched_off, "run_tests", lambda *a, **k: pytest.fail("tests ran"))
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)

    with pytest.raises(SystemExit) as stopped:
        switched_off.run(name, rehearsal=entry.provider == "claude")
    assert stopped.value.code == 128 + signum
    assert commands[-3:] == [start, *ENDED]
    assert back[-2:] == [True, True]
    assert {path: (tmp_path / path).read_text() for path in originals} == originals
    assert signal.getsignal(signum) is reached_the_test


def test_a_signal_the_script_ignores_stays_ignored_through_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As under `nohup`: a closed terminal stops neither the start, the tests nor the end."""
    seeded(tmp_path, switched_off.ENTRIES["tool-timeout-off"])
    seen: list[tuple[str, Any]] = []

    def sh(*args: str, env: Any) -> None:
        seen.append((args[1], signal.getsignal(signal.SIGHUP)))

    def pytest_run(*args: Any, **more: Any) -> int:
        seen.append(("tests", signal.getsignal(signal.SIGHUP)))
        return 1

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", sh)
    monkeypatch.setattr(switched_off, "run_tests", pytest_run)
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        assert switched_off.run("tool-timeout-off") == 1
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, before)
    ignored = signal.SIG_IGN
    assert seen == [
        ("--no-pager", ignored),
        ("up", ignored),
        ("tests", ignored),
        ("compose", ignored),
        ("image", ignored),
    ]


def test_tests_that_ignore_sigint_are_killed_after_the_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    real_tests: Callable[..., list[subprocess.Popen[bytes]]],
) -> None:
    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "STOP_WAIT", 0.5)
    started = real_tests(IGNORES)
    with pytest.raises(KeyboardInterrupt):
        switched_off.run_tests(["uv", "run"], env=dict(os.environ))
    # No process of the group is left.
    (tests,) = started
    with pytest.raises(ProcessLookupError):
        os.killpg(tests.pid, 0)


def test_a_group_still_there_after_sigkill_is_named_before_the_stack_goes_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A stand-in group that never ends, as a process stuck in the kernel: one line names it."""
    seeded(tmp_path, switched_off.ENTRIES["tool-timeout-off"])
    printed_at_the_down: list[str] = []

    class Tests:
        pid = 4242

        def __init__(self, args: list[str], **more: Any) -> None:
            self.cut = False

        def wait(self, timeout: float | None = None) -> int:
            if not self.cut:
                self.cut = True
                raise KeyboardInterrupt
            raise subprocess.TimeoutExpired("pytest", timeout or 0)

    def sh(*args: str, env: Any) -> None:
        if list(args) == ENDED[0]:
            printed_at_the_down.append(capsys.readouterr().out)

    monkeypatch.setattr(switched_off.subprocess, "Popen", Tests)
    monkeypatch.setattr(switched_off.os, "killpg", lambda group, signum: None)
    monkeypatch.setattr(switched_off, "STOP_WAIT", 0.01)
    monkeypatch.setattr(switched_off, "KILL_WAIT", 0.01)
    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", sh)
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)

    with pytest.raises(KeyboardInterrupt):
        switched_off.run("tool-timeout-off")
    (out,) = printed_at_the_down
    left = [line for line in out.splitlines() if "4242" in line]
    assert left == [
        "process group 4242 still has a process 0.01 s after SIGKILL;"
        " the run's end starts all the same"
    ]


def test_the_workflow_reads_the_repository_only_and_keeps_no_credentials() -> None:
    """One `permissions` block, the top-level one, and each checkout drops its token."""
    assert "\npermissions:\n  contents: read\n\njobs:\n" in WORKFLOW
    assert WORKFLOW.count("permissions:") == 1
    lines = WORKFLOW.splitlines()
    checkouts = [i for i, line in enumerate(lines) if "actions/checkout@" in line]
    assert len(checkouts) == 5
    for at in checkouts:
        assert [line.strip() for line in lines[at + 1 : at + 3]] == [
            "with:",
            "persist-credentials: false",
        ]


# What an edit may change, and what an entry may be called


@pytest.mark.parametrize(
    "path",
    [
        "/home/runner/work/src/runtime/worker/agent.py",
        "src/../tests/unit/test_backoff.py",
        "tests/unit/test_backoff.py",
        "scripts/switched_off.py",
    ],
)
def test_an_edit_outside_the_code_and_its_migrations_is_refused(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = replace(ENTRY, edits=(switched_off.Edit(path, "x", "y"),))
    problem = f"an edit may change src/ or migrations/ only, not {path!r}"
    assert problem in switched_off.run_problems(entry)
    # The check names it without reading the file.
    monkeypatch.setattr(switched_off, "ENTRIES", {"outside": entry})
    monkeypatch.setattr(switched_off, "edited_files", lambda *a: pytest.fail("read"))
    assert f"outside: {problem}" in switched_off.check()


@pytest.mark.parametrize(
    ("name", "stack", "path", "before", "after"),
    [
        (
            "worker-call-start-off",
            "none",
            "src/runtime/tools/sandboxed.py",
            "        began = time.monotonic() if call.started is None else call.started\n",
            "        began = time.monotonic()  # switched off\n",
        ),
        (
            "resume-off-two-calls",
            "chaos",
            "src/runtime/worker/agent.py",
            "    state = replay(spec.prompt, steps)\n",
            "    state = replay(spec.prompt, [])  # switched off\n",
        ),
    ],
)
def test_worker_start_and_two_call_controls_change_one_line(
    name: str, stack: str, path: str, before: str, after: str
) -> None:
    entry = switched_off.ENTRIES[name]
    assert (entry.provider, entry.stack) == ("fake", stack)
    source = (ROOT / path).read_text()
    assert source.count(before) == 1
    assert switched_off.edited_files(entry.edits) == {path: source.replace(before, after)}


@pytest.mark.parametrize(
    ("name", "path", "assertions"),
    [
        (
            "worker-call-start-off",
            "tests/unit/test_sandboxed_call_start.py",
            [
                (
                    "test_a_slow_write_of_the_intent_leaves_no_container_past_the_takeovers_wait",
                    "assert all(latest_end(settings, start) <= waited_until"
                    " for start in docker.starts)",
                ),
            ],
        ),
        (
            "resume-off-two-calls",
            "tests/chaos/test_two_calls.py",
            [
                (
                    "test_jobs_with_two_calls_in_one_response_survive_a_kill_at_a_random_time",
                    "assert not failures",
                ),
                (
                    "test_a_job_with_two_calls_in_one_response_survives_its_worker_stopping_at_the_"
                    "failpoint[create_issue-after_tool_result]",
                    "assert problems(run.steps, [FIRST, STOPS[tool, failpoint]]) == []",
                ),
            ],
        ),
    ],
)
def test_worker_start_and_two_call_controls_require_the_named_assertions(
    tmp_path: Path, name: str, path: str, assertions: list[tuple[str, str]]
) -> None:
    entry = switched_off.ENTRIES[name]
    assert entry.expect == tuple(
        switched_off.Expect(f"{path}::{test}", statement) for test, statement in assertions
    )
    report = tmp_path / "result.xml"
    for outcome in ("named", "other", "context", "error"):
        suite = ET.Element("testsuite")
        for test, statement in assertions:
            case = ET.SubElement(
                suite, "testcase", classname=path[:-3].replace("/", "."), name=test
            )
            if outcome == "error":
                ET.SubElement(case, "error", message="fixture failed")
            else:
                failure = ET.SubElement(case, "failure", message="AssertionError: assert False")
                failure.text = {
                    "named": f">   {statement}",
                    "other": ">   assert healthy",
                    "context": f"    {statement}\n>   assert healthy",
                }[outcome]
        ET.ElementTree(suite).write(report)
        lines = switched_off.judge(entry, switched_off.outcomes(report))
        verdict = "ok" if outcome == "named" else "WRONG"
        assert [line.partition(":")[0] for line in lines] == [verdict] * len(assertions)


def test_every_entry_edits_the_code_or_its_migrations_only() -> None:
    assert len(switched_off.ENTRIES) == 68
    for entry in switched_off.ENTRIES.values():
        assert switched_off.edit_path_problems(entry) == []
    paths = {edit.path for e in switched_off.ENTRIES.values() for edit in e.edits}
    assert switched_off.CHAIN_MIGRATION in paths


def test_a_test_outside_its_suite_by_a_dot_dot_part_is_refused() -> None:
    sneaky = "tests/unit/../integration/test_x.py::test_y"
    for stack in ("none", "lab"):
        node = sneaky.replace("unit", "lab") if stack == "lab" else sneaky
        entry = replace(ENTRY, stack=stack, expect=(switched_off.Expect(node, "x"),))
        assert any("only, not" in found for found in switched_off.run_problems(entry))


@pytest.mark.parametrize("name", ["Budget-off", "budget off", "budget_off", "x;rm", ""])
def test_an_entry_name_outside_the_pattern_is_refused(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setattr(switched_off, "ENTRIES", {name: switched_off.ENTRIES["budget-off"]})
    assert switched_off.check() == [
        f"{name!r}: a name is lowercase letters, digits and hyphens only"
    ]


# A rehearsal: every step on the fake provider, captured here, none run


def test_a_rehearsal_starts_the_kill_runs_on_the_fake_provider_and_passes_on_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded(tmp_path, KEYED)
    calls: list[tuple[list[str], dict[str, str]]] = []

    def sh(*args: str, env: Any) -> None:
        calls.append((list(args), dict(env)))

    def pytest_run(args: list[str], **more: Any) -> int:
        calls.append((list(args), dict(more["env"])))
        return 0

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", sh)
    monkeypatch.setattr(switched_off, "run_tests", pytest_run)
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)
    monkeypatch.setenv("CLAUDE_API_KEY", "sk-ant-not-a-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-not-a-key-either")
    # No record and no junit file: a wrong rehearsal, after every step ran.
    assert switched_off.run(NAME, rehearsal=True) == 1
    commands = [args for args, _ in calls]
    assert commands[1][:3] == ["docker", "compose", "-f"]
    assert commands[2][:5] == PYTEST
    # It ends as a run does: the stack down and the image removed.
    assert commands[3:] == ENDED
    assert not [args for args in commands if "compose/docker-compose.claude.yml" in args]
    for _, env in calls:
        assert not {"CLAUDE_API_KEY", "ANTHROPIC_API_KEY"} & env.keys()
    assert [env["KILLS_PROVIDER"] for _, env in calls[1:]] == ["fake"] * 4


def test_a_rehearsal_counts_no_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """It runs on the fake provider: no worker holds a key, and no docker call counts."""

    def counted(env: Any) -> int:
        raise AssertionError("a rehearsal counted the jobs")

    monkeypatch.setattr(switched_off, "unfinished_jobs", counted)
    test_a_rehearsal_starts_the_kill_runs_on_the_fake_provider_and_passes_on_no_key(
        tmp_path, monkeypatch
    )


FAILED_AS_LISTED = (
    '<testsuites><testsuite name="pytest"><testcase classname="tests.kills.test_kill_runs"'
    ' name="test_jobs_survive_their_worker_stopping_inside_the_call[after_tool_ran]">'
    '<failure message="AssertionError">&gt;   assert not failures</failure>'
    "</testcase></testsuite></testsuites>"
)


@pytest.mark.parametrize(
    ("name", "rehearsal", "verdict"),
    [("intent-write-off-kills", False, "PASS"), (DUPLICATES, True, "REHEARSAL OK")],
)
def test_a_run_by_duplicates_runs_the_kill_runs_on_the_fake_provider_and_reads_its_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    rehearsal: bool,
    verdict: str,
) -> None:
    """The entry of the fake provider, and a rehearsal of the one on Haiku: the same steps."""
    seeded(tmp_path, switched_off.ENTRIES[name])
    calls: list[tuple[list[str], dict[str, str]]] = []

    def sh(*args: str, env: Any) -> None:
        calls.append((list(args), dict(env)))

    def pytest_run(args: list[str], **more: Any) -> int:
        calls.append((list(args), dict(more["env"])))
        directory = tmp_path / ".kills" / "2026-11-30T000000Z"
        directory.mkdir(parents=True)
        (directory / "results.jsonl").write_text(json.dumps(on_the_fake()) + "\n")
        (tmp_path / switched_off.JUNIT).write_text(FAILED_AS_LISTED)
        return 1

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", sh)
    monkeypatch.setattr(switched_off, "run_tests", pytest_run)
    monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)
    monkeypatch.setenv("CLAUDE_API_KEY", "sk-ant-not-a-key")
    assert switched_off.run(name, rehearsal=rehearsal) == 0
    out = capsys.readouterr().out
    assert f"ok: {switched_off.AFTER_TOOL_RAN}: failed" in out
    assert f"\n{verdict}: {name}\n" in out
    commands = [args for args, _ in calls]
    assert commands[1][-4:] == ["compose/docker-compose.kills.yml", "up", "--build", "--wait"]
    assert commands[-2:] == ENDED
    for _, env in calls:
        assert not {"CLAUDE_API_KEY", "ANTHROPIC_API_KEY"} & env.keys()
    assert {(env["KILLS_PROVIDER"], env["KILLS_RUNS"]) for _, env in calls[1:]} == {("fake", "5")}
