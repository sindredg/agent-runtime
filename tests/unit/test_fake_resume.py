"""The fake provider and a Claude Code session: system messages, and a turn that survives resume."""

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fake_provider.app import create_app, default_scenarios
from fake_provider.requests import turn_after_last_call
from fake_provider.scenario import Scenario, parse_scenario

LOCAL = "http://localhost"
HEADERS = {"x-api-key": "test", "anthropic-version": "2026-10-21"}
PROMPT: dict[str, Any] = {"role": "user", "content": [{"type": "text", "text": "Build the app."}]}
# Claude Code sends its environment as a system message: a list of text
# blocks in one request, a plain string in the next.
SYSTEM_BLOCKS: dict[str, Any] = {
    "role": "system",
    "content": [{"type": "text", "text": "# Environment"}],
}
SYSTEM_TEXT: dict[str, Any] = {"role": "system", "content": "# Environment"}


def call(name: str, command: str) -> dict[str, Any]:
    return {"type": "tool_use", "name": name, "input": {"command": command}}


def script(turn_from: str | None = None) -> Scenario:
    """Three tool calls, the second one slow in a real session, then the end."""
    more = {} if turn_from is None else {"turn_from": turn_from}
    return parse_scenario(
        json.dumps(
            {
                "turns": [
                    {"content": [{"type": "text", "text": "Step one."}, call("Bash", "ls")]},
                    {"content": [call("Bash", "sleep 20")]},
                    {"content": [call("Write", "done.txt")]},
                    {"content": [{"type": "text", "text": "Done."}]},
                ],
                **more,
            }
        )
    )


def client(scenario: Scenario) -> TestClient:
    return TestClient(create_app({"build": scenario}), base_url=LOCAL)


def send(fake: TestClient, messages: list[dict[str, Any]]) -> dict[str, Any]:
    response = fake.post(
        "/v1/messages",
        json={"model": "build", "max_tokens": 1000, "messages": messages},
        headers=HEADERS,
    )
    assert response.status_code == 200, response.text
    answer: dict[str, Any] = response.json()
    return answer


def turns_served(fake: TestClient) -> list[int]:
    return [entry["turn"] for entry in fake.get("/_fake/requests").json()]


def answered(answer: dict[str, Any], text: str = "ok") -> list[dict[str, Any]]:
    """The answer as the client sends it back, and the user message with its results."""
    results = [
        {"type": "tool_result", "tool_use_id": block["id"], "content": text}
        for block in answer["content"]
        if block["type"] == "tool_use"
    ]
    return [
        {"role": "assistant", "content": answer["content"]},
        {"role": "user", "content": results},
    ]


def replay(fake: TestClient) -> list[dict[str, Any]]:
    """A session that is killed during its second tool call and resumed, as Claude Code sends it.

    On resume the interrupted call gets a result that says its outcome is
    unknown, then an assistant message the client adds itself, then the prompt.
    Returns the answers, in order.
    """
    first = send(fake, [PROMPT, SYSTEM_BLOCKS])
    so_far = [PROMPT, SYSTEM_TEXT, *answered(first)]
    second = send(fake, so_far)
    resumed = [
        *so_far,
        *answered(second, "Tool call interrupted: its outcome is unknown."),
        {"role": "assistant", "content": [{"type": "text", "text": "No response requested."}]},
        PROMPT,
    ]
    third = send(fake, resumed)
    answers = [first, second, third]
    if third["stop_reason"] == "tool_use":
        answers.append(send(fake, [*resumed, *answered(third)]))
    return answers


# System messages


def test_a_system_message_between_turns_and_at_the_end_changes_no_turn() -> None:
    for scenario in (script(), script("last_call")):
        fake = client(scenario)
        first = send(fake, [PROMPT])
        plain = send(fake, [PROMPT, *answered(first)])
        with_system = send(
            fake, [SYSTEM_TEXT, PROMPT, SYSTEM_BLOCKS, *answered(first), SYSTEM_TEXT]
        )
        # The input count differs: it is taken over the request as sent.
        assert with_system["id"] == plain["id"]
        assert with_system["content"] == plain["content"]
        assert turns_served(fake) == [0, 1, 1]


def test_a_request_that_ends_with_a_system_message_gets_the_first_turn() -> None:
    fake = client(script())
    for system in (SYSTEM_BLOCKS, SYSTEM_TEXT):
        send(fake, [PROMPT, system])
    assert turns_served(fake) == [0, 0]


@pytest.mark.parametrize(
    "content",
    [
        [{"type": "tool_result", "tool_use_id": "toolu_x", "content": "ok"}],
        [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": ""}}],
        [
            {"type": "text", "text": "fine"},
            {"type": "tool_use", "id": "t", "name": "x", "input": {}},
        ],
        [{"text": "a block without a type"}],
    ],
)
def test_a_system_message_with_a_block_other_than_text_is_refused(
    content: list[dict[str, Any]],
) -> None:
    fake = client(script())
    response = fake.post(
        "/v1/messages",
        json={
            "model": "build",
            "max_tokens": 100,
            "messages": [PROMPT, {"role": "system", "content": content}],
        },
        headers=HEADERS,
    )
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert error["message"] == "messages.1: a system message holds text blocks only"


@pytest.mark.parametrize(
    "messages",
    [
        [SYSTEM_TEXT],
        [SYSTEM_TEXT, {"role": "assistant", "content": "hi"}, SYSTEM_TEXT],
        [PROMPT, {"role": "assistant", "content": "hi"}, SYSTEM_TEXT],
    ],
)
def test_the_messages_without_the_system_ones_must_still_start_and_end_with_a_user(
    messages: list[dict[str, Any]],
) -> None:
    response = client(script()).post(
        "/v1/messages",
        json={"model": "build", "max_tokens": 100, "messages": messages},
        headers=HEADERS,
    )
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_a_pairing_error_names_the_message_by_its_place_in_the_request_as_sent() -> None:
    fake = client(script())
    first = send(fake, [PROMPT])
    response = fake.post(
        "/v1/messages",
        json={
            "model": "build",
            "max_tokens": 100,
            "messages": [PROMPT, SYSTEM_TEXT, *answered(first)[:1], SYSTEM_TEXT, PROMPT],
        },
        headers=HEADERS,
    )
    assert response.status_code == 400
    assert response.json()["error"]["message"].startswith(
        "messages.4: tool_use ids were found without tool_result blocks immediately after"
    )


def test_the_input_estimate_counts_the_system_messages_as_sent() -> None:
    fake = client(script())
    send(fake, [PROMPT])
    send(fake, [PROMPT, SYSTEM_TEXT])
    plain, with_system = (entry["input_estimate"] for entry in fake.get("/_fake/requests").json())
    assert with_system > plain


# The turn after the last call


def test_a_resumed_session_gets_each_scripted_turn_once_and_reaches_the_last() -> None:
    fake = client(script("last_call"))
    answers = replay(fake)
    assert turns_served(fake) == [0, 1, 2, 3]
    # The turn after the interrupted call is the next scripted one.
    assert [block["name"] for block in answers[2]["content"]] == ["Write"]
    assert answers[3]["content"] == [{"type": "text", "text": "Done."}]


def test_the_same_session_under_the_count_skips_a_turn() -> None:
    fake = client(script())
    answers = replay(fake)
    # The client's own assistant message moves the count one turn on: the
    # Write turn is never served and the session ends without it.
    assert turns_served(fake) == [0, 1, 3]
    assert answers[2]["content"] == [{"type": "text", "text": "Done."}]


@pytest.mark.parametrize("turn_from", [None, "last_call"])
def test_a_request_sent_again_after_a_cut_stream_gets_the_same_turn(turn_from: str | None) -> None:
    fake = client(script(turn_from))
    first = send(fake, [PROMPT])
    again = [PROMPT, *answered(first)]
    assert send(fake, again) == send(fake, again)
    assert turns_served(fake) == [0, 1, 1]


def test_an_extra_assistant_message_moves_nothing() -> None:
    fake = client(script("last_call"))
    first = send(fake, [PROMPT])
    extra = {"role": "assistant", "content": [{"type": "text", "text": "Still here."}]}
    send(fake, [PROMPT, *answered(first), extra, PROMPT, extra, PROMPT])
    assert turns_served(fake) == [0, 1]


def test_the_held_answer_comes_again_to_a_session_that_lost_its_worker() -> None:
    held = default_scenarios()["claude-code-held"]
    turns = [turn.model_copy(update={"delay_seconds": 0}) for turn in held.turns]
    fake = client(held.model_copy(update={"turns": turns}))
    # The command line closes the lost answer with a message of its own.
    lost = {"role": "assistant", "content": [{"type": "text", "text": "No response requested."}]}
    assert send(fake, [PROMPT, lost, PROMPT])["content"] == send(fake, [PROMPT])["content"]


def test_only_the_scenarios_own_ids_count() -> None:
    def assistant(*ids: str) -> dict[str, Any]:
        blocks = [{"type": "tool_use", "id": i, "name": "x", "input": {}} for i in ids]
        return {"role": "assistant", "content": [{"type": "text", "text": "x"}, *blocks]}

    def turn(*ids: str) -> int:
        return turn_after_last_call("build", [PROMPT, assistant(*ids), PROMPT])

    assert turn("toolu_fake_build_02_01") == 3
    assert turn("toolu_fake_build_02_00", "toolu_fake_build_05_01") == 6
    # The id's width grows past 99 turns.
    assert turn("toolu_fake_build_100_00") == 101
    # Another scenario whose name starts with this one's, or ends with it.
    assert turn("toolu_fake_build-two_04_00", "toolu_fake_re-build_04_00") == 0
    # A summary's call, an id the fake did not give, and an id cut short.
    assert turn("toolu_fake_build_summary_01", "toolu_01abc", "toolu_fake_build_04") == 0
    assert turn("toolu_fake_build_04_00_extra", "xtoolu_fake_build_04_00") == 0
    assert turn_after_last_call("build", [PROMPT]) == 0


# The scenario's rules for the mode

TOOL_TURN = {"content": [call("Bash", "ls")]}
TEXT_TURN = {"content": [{"type": "text", "text": "hi"}]}


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        (
            {"turns": [TOOL_TURN, TEXT_TURN, TEXT_TURN]},
            "every turn but the last must call a tool",
        ),
        (
            {"turns": [TEXT_TURN, TOOL_TURN]},
            "every turn but the last must call a tool",
        ),
        (
            {"turns": [TOOL_TURN, TEXT_TURN], "summary": {"text": "So far."}},
            "a scenario with a summary is not allowed",
        ),
    ],
)
def test_a_last_call_scenario_that_cannot_find_each_turn_again_is_refused(
    scenario: dict[str, Any], reason: str
) -> None:
    with pytest.raises(ValueError, match=reason):
        parse_scenario(json.dumps({**scenario, "turn_from": "last_call"}))
    # The same turns are fine under the count.
    assert parse_scenario(json.dumps(scenario)).turn_from == "assistant_count"


def test_a_last_call_scenario_may_end_on_a_call_or_on_text() -> None:
    for last in (TOOL_TURN, TEXT_TURN):
        parsed = parse_scenario(json.dumps({"turns": [TOOL_TURN, last], "turn_from": "last_call"}))
        assert parsed.turn_from == "last_call"


def test_an_unknown_turn_rule_is_refused() -> None:
    with pytest.raises(ValueError, match="turn_from"):
        parse_scenario(json.dumps({"turns": [TEXT_TURN], "turn_from": "marker"}))
