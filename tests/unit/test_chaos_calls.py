"""The pass line of each tool call in the chaos tests, checked on made-up logs.

The chaos tests run it on the logs of jobs whose worker was killed or
stopped at a failpoint. Here each rule gets a log that passes and one that
breaks only that rule.
"""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

CALLS = Path(__file__).resolve().parents[1] / "chaos" / "calls.py"
READ, ISSUE = "toolu_read", "toolu_issue"


@pytest.fixture(scope="module")
def calls() -> ModuleType:
    spec = importlib.util.spec_from_file_location("chaos_calls", CALLS)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered before it runs: the dataclasses in it look their module up.
    sys.modules["chaos_calls"] = module
    spec.loader.exec_module(module)
    return module


def response(*ids: str, epoch: int = 1) -> dict[str, Any]:
    """A response that asks for a call per id: `read_file` for READ, else `create_issue`."""
    content: list[dict[str, Any]] = [{"type": "text", "text": "Reading the log."}]
    for call in ids:
        name = "read_file" if call == READ else "create_issue"
        content.append({"type": "tool_use", "id": call, "name": name, "input": {}})
    payload = {"content": content, "stop_reason": "tool_use" if ids else "end_turn"}
    return {"kind": "model_response", "lease_epoch": epoch, "payload": payload}


def intent(call: str, epoch: int) -> dict[str, Any]:
    return {"kind": "tool_intent", "lease_epoch": epoch, "payload": {"tool_use_id": call}}


def result(call: str, epoch: int, **more: Any) -> dict[str, Any]:
    payload = {"tool_use_id": call, "content": "done", "is_error": False, **more}
    return {"kind": "tool_result", "lease_epoch": epoch, "payload": payload}


def ran(call: str, epoch: int) -> list[dict[str, Any]]:
    return [intent(call, epoch), result(call, epoch)]


# Both calls of one response, run once each by the first claim.
UNINTERRUPTED = [response(READ, ISSUE), *ran(READ, 1), *ran(ISSUE, 1), response(epoch=1)]


def expected(calls: ModuleType, second: dict[str, Any]) -> list[Any]:
    """The first call at epoch 1 alone, and the second call as given."""
    return [
        calls.Call("read_file", intents=(1,), results=(1,)),
        calls.Call("create_issue", **second),
    ]


def test_calls_run_once_each_pass(calls: ModuleType) -> None:
    assert calls.problems(UNINTERRUPTED) == []
    assert calls.problems(UNINTERRUPTED, expected(calls, {"intents": (1,), "results": (1,)})) == []


def test_calls_are_read_in_the_order_the_model_asked(calls: ModuleType) -> None:
    found = calls.calls(UNINTERRUPTED)
    assert list(found) == [READ, ISSUE]
    assert found[ISSUE] == calls.Call("create_issue", intents=(1,), results=(1,))


def test_a_first_call_run_again_by_the_worker_that_took_over_has_two_results(
    calls: ModuleType,
) -> None:
    """What a takeover leaves that runs every call of the response again."""
    log = [response(READ, ISSUE), *ran(READ, 1), *ran(READ, 2), *ran(ISSUE, 2)]
    assert calls.problems(log) == [f"{READ} (read_file): 2 results, not 1"]


def test_a_call_with_no_result_is_named(calls: ModuleType) -> None:
    log = [response(READ, ISSUE), *ran(READ, 1), intent(ISSUE, 1)]
    assert calls.problems(log) == [f"{ISSUE} (create_issue): 0 results, not 1"]


@pytest.mark.parametrize("step", [intent, result])
def test_a_step_for_a_call_no_response_asked_for_is_named(calls: ModuleType, step: Any) -> None:
    log = [*UNINTERRUPTED, step("toolu_other", 1)]
    kind = "tool_intent" if step is intent else "tool_result"
    assert calls.problems(log) == [f"a {kind} for toolu_other, which no response asked for"]


@pytest.mark.parametrize(
    ("log", "second"),
    [
        # Stopped between the calls: the second runs at the next epoch alone.
        (
            [response(READ, ISSUE), *ran(READ, 1), *ran(ISSUE, 2)],
            {"intents": (2,), "results": (2,)},
        ),
        # Stopped after the second call's intent: the check found nothing, it ran again.
        (
            [response(READ, ISSUE), *ran(READ, 1), intent(ISSUE, 1), *ran(ISSUE, 2)],
            {"intents": (1, 2), "results": (2,)},
        ),
        # Stopped after the second call ran: its result is recovered at the next epoch.
        (
            [
                response(READ, ISSUE),
                *ran(READ, 1),
                intent(ISSUE, 1),
                result(ISSUE, 2, recovered=True),
            ],
            {"intents": (1,), "results": (2,), "recovered": True},
        ),
    ],
    ids=["between-the-calls", "after-the-intent", "after-the-run"],
)
def test_the_epochs_of_each_call_must_be_the_expected_ones(
    calls: ModuleType, log: list[dict[str, Any]], second: dict[str, Any]
) -> None:
    assert calls.problems(log, expected(calls, second)) == []
    # The same log against an uninterrupted job's epochs: only the second call is named.
    found = calls.problems(log, expected(calls, {"intents": (1,), "results": (1,)}))
    assert len(found) == 1
    assert found[0].startswith(f"{ISSUE}: ")


def test_a_first_call_at_a_later_epoch_is_named(calls: ModuleType) -> None:
    log = [response(READ, ISSUE), intent(READ, 1), *ran(READ, 2), *ran(ISSUE, 2)]
    found = calls.problems(log, expected(calls, {"intents": (2,), "results": (2,)}))
    assert found == [
        f"{READ}: {calls.Call('read_file', (1, 2), (2,))},"
        f" expected {calls.Call('read_file', (1,), (1,))}"
    ]


def test_a_result_recovered_or_not_against_the_expected_one_is_named(calls: ModuleType) -> None:
    recovered = [response(READ, ISSUE), *ran(READ, 1), intent(ISSUE, 1)]
    recovered.append(result(ISSUE, 1, recovered=True))
    assert len(calls.problems(recovered, expected(calls, {"intents": (1,), "results": (1,)}))) == 1
    second = {"intents": (1,), "results": (1,), "recovered": True}
    assert len(calls.problems(UNINTERRUPTED, expected(calls, second))) == 1


def test_another_tool_than_expected_is_named(calls: ModuleType) -> None:
    want = [calls.Call("read_file", (1,), (1,)), calls.Call("read_file", (1,), (1,))]
    assert calls.problems(UNINTERRUPTED, want) == [
        f"{ISSUE}: {calls.Call('create_issue', (1,), (1,))},"
        f" expected {calls.Call('read_file', (1,), (1,))}"
    ]


def test_fewer_or_more_calls_than_expected_are_named(calls: ModuleType) -> None:
    one = [response(READ), *ran(READ, 1), response(epoch=1)]
    assert calls.problems(one, expected(calls, {"intents": (1,), "results": (1,)})) == [
        "1 calls, expected 2"
    ]
    assert calls.problems(UNINTERRUPTED, expected(calls, {})[:1]) == ["2 calls, expected 1"]


@pytest.mark.parametrize(
    ("log", "count"),
    [
        (UNINTERRUPTED, 0),
        # The next claim starts the second call: the job changed hands between them.
        ([response(READ, ISSUE), *ran(READ, 1), *ran(ISSUE, 2)], 1),
        # The first call is interrupted and run again: the gap came after the takeover.
        ([response(READ, ISSUE), intent(READ, 1), *ran(READ, 2), *ran(ISSUE, 2)], 0),
        # A takeover between two responses is no gap between the calls of one.
        ([response(READ), *ran(READ, 1), response(ISSUE, epoch=2), *ran(ISSUE, 2)], 0),
        # A second call that never started.
        ([response(READ, ISSUE), *ran(READ, 1)], 0),
    ],
    ids=["no-takeover", "between", "in-the-first-call", "between-responses", "not-started"],
)
def test_a_takeover_between_two_calls_of_one_response_is_counted(
    calls: ModuleType, log: list[dict[str, Any]], count: int
) -> None:
    assert calls.taken_over_between_calls(log) == count
