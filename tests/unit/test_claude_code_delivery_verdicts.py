"""Each rule of the delivery run's nine lines by itself, on a record that is good in all else."""

from typing import Any

import pytest
from test_claude_code_delivery import good, later_kill

from claude_code_delivery import record as r
from claude_code_delivery import settings, verdicts


def failed(record: r.Record) -> list[str]:
    return [name for name, reasons in verdicts.judge(record).items() if reasons]


ONE_SKILL = {"app-builder": "first"}
# One broken rule each: the line it belongs to, and the fields that break it.
RULES: dict[str, tuple[str, dict[str, Any]]] = {
    "two posts made two jobs": ("submission", {"submission.posts": 2, "submission.jobs": 2}),
    "the job has no id": ("submission", {"submission.job_id": None}),
    "the answer came after the request": ("takeover", {"kills.0.answered_seq": 5}),  # its seq is 4
    "no kill": ("takeover", {"kills": []}),
    "no report at the kill": ("takeover", {"kills.0.report_bytes": 0}),
    "no session file at the kill": ("takeover", {"kills.0.session_bytes": 0}),
    "the request is another claim's": ("takeover", {"kills.0.request_seq": 6}),  # of claim 2
    "no session id": ("takeover", {"starts.0.session": "", "starts.1.session": ""}),
    "an owner was never seen": ("takeover", {"starts.0.owner": ""}),
    "earlier charges counted twice": ("takeover", {"calls.2.tokens_used": 180}),  # not 90
    "an error result": ("limits", {"end.is_error": True}),
    "no result": ("limits", {"end.is_error": None}),
    "the agent ended for memory": ("limits", {"end.oom_killed": True, "end.exit_code": 137}),
    "nothing said about memory": ("limits", {"end.oom_killed": None}),
    "no yes or no about memory": ("limits", {"end.oom_killed": "unknown"}),
    "an exit code that is no number": ("limits", {"end.exit_code": False}),
    "fewer tokens than the answers": ("limits", {"end.tokens_used": 19}),  # not 20
    "tokens that are not the usage's": ("limits", {"calls.0.usage.input_tokens": 4}),
    "one skill instead of two": (
        "skills",
        {
            "skills.repository": ONE_SKILL,
            "starts.0.skills": ONE_SKILL,
            "starts.1.skills": ONE_SKILL,
        },
    ),
    "the pull request has no number": ("forge", {"forge.pull_number": None}),
    "a push of a third claim": ("forge", {"operations.0.epoch": 3}),
    "more passes than runs": ("tests", {"tests.runs": 0}),
    # -1: the run ended before the count or the scan.
    "the containers were not counted": ("after", {"end.containers_left": -1}),
    "the key holders were not counted": ("after", {"key.holders_before": -1}),
    "a third key holder after the run": ("after", {"key.holders_after": 3}),
    "nothing was scanned": ("after", {"key.hits": -1}),
}


@pytest.mark.parametrize("rule", RULES)
def test_one_broken_rule_fails_its_line_and_no_other(rule: str) -> None:
    line, fields = RULES[rule]
    record = good()
    for path, value in fields.items():
        part: Any = record
        *parents, last = path.split(".")
        for parent in parents:
            part = part[int(parent) if parent.isdigit() else parent]
        part[last] = value
    assert failed(record) == [line]


def test_an_intent_of_a_claim_before_the_killed_one_fails_the_takeover() -> None:
    record = later_kill()  # It killed claim 2.
    record["operations"].append(
        r.Operation(seq=0, epoch=1, name="other", operation_id="c", results=1, ok=True)
    )
    assert failed(record) == ["takeover"]


def test_a_run_without_a_call_is_not_within_its_limits() -> None:
    record = good()
    record["calls"], record["end"]["tokens_used"] = [], 0
    assert verdicts.limits(record)


def test_a_test_of_the_job_that_ran_out_of_memory_fails_no_line() -> None:
    record = good()
    record["end"]["oom_killed"] = True
    assert not failed(record)


@pytest.mark.parametrize("field", ["exit_code", "is_error", "oom_killed"])
def test_a_record_without_a_word_on_the_end_fails_its_limits_and_no_other_line(field: str) -> None:
    record: Any = good()
    del record["end"][field]
    assert failed(record) == ["limits"]


def test_an_executable_file_is_a_regular_one() -> None:
    record = good()
    record["delivery"]["files"][3]["mode"] = "100755"
    assert not failed(record)


# Each section and the lines that read it. A run that ended early lacks some sections, not all.
READERS = {
    "preflight": ["submission"],
    "submission": ["submission"],
    "starts": ["takeover", "skills"],
    "calls": ["takeover", "limits"],
    "operations": ["takeover", "forge"],
    "end": ["takeover", "limits", "after"],
    "skills": ["skills"],
    "forge": ["forge"],
    "delivery": ["delivery"],
    "tests": ["tests"],
    "answer": ["answer"],
    "key": ["after"],
}


@pytest.mark.parametrize(
    ("left", "held"),
    [(0.001, True), (30, True), (0, False), (-5, False), (31, False), (None, False)],
)
def test_the_killed_worker_held_the_lease_when_it_ended(left: float | None, held: bool) -> None:
    record = good()
    del record["kills"][0]["lease_left"]
    if left is not None:  # Docker did not say when it ended.
        record["kills"][0]["lease_left"] = left
    text = "A killed worker was not confirmed to hold the lease when it ended."
    problems = [each for each in verdicts.judge(record).values() if each]
    assert problems == ([] if held else [[text]])


@pytest.mark.parametrize("section", READERS)
def test_a_missing_section_fails_every_line_that_reads_it(section: str) -> None:
    record: Any = good()
    del record[section]
    assert failed(record) == READERS[section]


@pytest.mark.parametrize("model", settings.USD_PER_MILLION)
def test_the_cost_uses_and_names_the_rates_of_its_model(model: str) -> None:
    rates = settings.USD_PER_MILLION[model]
    answer: Any = {"cut": False, "answered": True, "usage": dict.fromkeys(rates, 1_000_000)}
    cut: Any = {"cut": True, "answered": True, "input_bound": 1_000_000, "max_tokens": 1_000_000}
    found = verdicts.cost([answer, cut], stopped=False, model=model)
    assert found["usd_per_million"] == rates
    assert found["reported_usd"] == pytest.approx(sum(rates.values()))
    dearest = rates["cache_creation_input_tokens"] + rates["output_tokens"]
    assert found["uncertain_usd"] == pytest.approx(dearest)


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
        record["thinking"] = [found]
    text = "A resumed session did not send all earlier thinking back as it was."
    assert [each for each in verdicts.judge(record).values() if each] == [[text]]
    # On the API nothing shows what a request held: the run is not judged by it.
    record["run"]["provider"] = "claude"
    assert not any(verdicts.judge(record).values())


def test_a_cut_answer_after_the_kill_is_no_answer() -> None:
    record = good()
    (whole,) = (c for c in record["calls"] if c["epoch"] == 2 and c["status"] == 200)
    whole["cut"] = True
    text = "Claim 2 has no successful answer."
    assert [each for each in verdicts.judge(record).values() if each] == [[text]]
