"""The pass line of each tool call, for a job whose response asks for more than one.

`verdict` in test_kills.py compares a job's last request with a run nobody
interrupted. These rules read the job's own log call by call: every call the
model asked for has one result, and its intents and its result were written
at the lease epochs a test expects.

Nothing in this module talks to the stack. The unit tests run it on made-up
step lists.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import pairwise
from typing import Any

# The steps of a call, besides the response that asked for it.
CALL_STEPS = ("tool_intent", "tool_result")


@dataclass(frozen=True)
class Call:
    """What a job's log holds for one tool call."""

    name: str
    # The lease epoch of each `tool_intent` of the call, in the log's order.
    intents: tuple[int, ...] = ()
    # The lease epoch of each `tool_result` of the call.
    results: tuple[int, ...] = ()
    # True when a result came from the tool's check: the tool did not run again.
    recovered: bool = False
    # The job's response that asked for the call, counted from 0. Not compared.
    response: int = field(default=0, compare=False)


def calls(steps: Sequence[Mapping[str, Any]]) -> dict[str, Call]:
    """Each call the model asked for, by its id, in the order it asked.

    An intent or a result whose id no response asked for is left out:
    `problems` names it.
    """
    found: dict[str, Call] = {}
    responses = 0
    for step in steps:
        payload = step["payload"]
        if step["kind"] == "model_response":
            for block in payload.get("content") or []:
                if block.get("type") == "tool_use":
                    found.setdefault(block["id"], Call(block["name"], response=responses))
            responses += 1
        elif step["kind"] in CALL_STEPS and payload["tool_use_id"] in found:
            call = found[payload["tool_use_id"]]
            epoch = step["lease_epoch"]
            if step["kind"] == "tool_intent":
                call = replace(call, intents=(*call.intents, epoch))
            else:
                recovered = call.recovered or payload.get("recovered") is True
                call = replace(call, results=(*call.results, epoch), recovered=recovered)
            found[payload["tool_use_id"]] = call
    return found


def problems(
    steps: Sequence[Mapping[str, Any]], expected: Sequence[Call] | None = None
) -> list[str]:
    """What is wrong with a job's calls. Empty when nothing is.

    Every call the model asked for has exactly one result, and every intent
    and result answers a call it asked for. With `expected`, the calls, in
    the order the model asked for them, are those: the same tools, with
    intents and results at the same epochs, recovered or not.
    """
    found = calls(steps)
    lines = [
        f"{call_id} ({call.name}): {len(call.results)} results, not 1"
        for call_id, call in found.items()
        if len(call.results) != 1
    ]
    lines += [
        f"a {step['kind']} for {step['payload']['tool_use_id']}, which no response asked for"
        for step in steps
        if step["kind"] in CALL_STEPS and step["payload"]["tool_use_id"] not in found
    ]
    if expected is not None:
        if len(found) != len(expected):
            lines.append(f"{len(found)} calls, expected {len(expected)}")
        lines += [
            f"{call_id}: {call}, expected {want}"
            for (call_id, call), want in zip(found.items(), expected, strict=False)
            if call != want
        ]
    return lines


def taken_over_between_calls(steps: Sequence[Mapping[str, Any]]) -> int:
    """The calls first run by a later claim than the one that stored the result before them.

    Both calls are of one response: the job changed hands in the gap
    between them. With no tool that waits for a person, a later claim is a
    takeover.
    """
    listed = list(calls(steps).values())
    return sum(
        1
        for before, after in pairwise(listed)
        if before.response == after.response
        and before.results
        and after.intents
        and after.intents[0] > before.results[-1]
    )
