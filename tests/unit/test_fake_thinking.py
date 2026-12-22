"""The fake provider's thinking blocks: their stream, their signature, and the check on them."""

import asyncio
import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
import pytest
from fastapi.testclient import TestClient

from fake_provider.app import create_app
from fake_provider.messages import estimate_tokens
from fake_provider.scenario import Scenario, parse_scenario

LOCAL = "http://localhost"
HEADERS = {"x-api-key": "test", "anthropic-version": "2026-10-21"}
MODEL = "thinks"
THINKING = {"type": "thinking"}
# The API's text for a request without the beta header, after the block's place.
REFUSED = (
    "Invalid `signature` in `thinking` block. The block is bound to a different conversation."
    ' Remove the block, or set `thinking.block_binding.prefix_mismatch_behavior` to "drop_block".'
    " That setting requires the `thinking-binding-controls-2026-08-01` value in the"
    " `anthropic-beta` header."
)
SYSTEM = [{"type": "text", "text": "Build apps."}]
TOOLS = [
    {"name": "Bash", "description": "Run a command.", "input_schema": {"type": "object"}},
    {"name": "Read", "description": "Read a file.", "input_schema": {"type": "object"}},
]
TOOL_HINT = [{"type": "text", "text": "Use Bash."}]
type Body = dict[str, Any]


def call(command: str) -> Body:
    return {"type": "tool_use", "name": "Bash", "input": {"command": command, "timeout": 5}}


def scenario(*turns: list[Body]) -> Scenario:
    script = {"turn_from": "last_call", "turns": [{"content": content} for content in turns]}
    return parse_scenario(json.dumps(script))


# Turn 2 thinks twice, the second time after its text.
TURNS = scenario(
    [THINKING, call("one")],
    [THINKING, {"type": "text", "text": "Now two."}, THINKING, call("two")],
    [THINKING, call("three")],
    [THINKING, {"type": "text", "text": "Done."}],
)
# The thinking blocks of the whole conversation below, as `messages.{i}.content.{j}`.
PLACES = [(1, 0), (3, 0), (3, 2), (5, 0)]


def client(found: Scenario = TURNS) -> TestClient:
    return TestClient(create_app({MODEL: found}), base_url=LOCAL)


def body(messages: list[Body], **changes: Any) -> Body:
    fields = {"model": MODEL, "max_tokens": 1000, "system": SYSTEM, "tools": TOOLS}
    return {**fields, "messages": messages, **changes}


def post(fake: TestClient, sent: Body, session: str | None = None) -> httpx2.Response:
    named = {} if session is None else {"x-claude-code-session-id": session}
    response: httpx2.Response = fake.post("/v1/messages", json=sent, headers={**HEADERS, **named})
    return response


def results(answer: Body) -> Body:
    """The user message that answers each tool call of `answer`."""
    calls = [block for block in answer["content"] if block["type"] == "tool_use"]
    return {
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": block["id"], "content": "ok"} for block in calls
        ],
    }


def turn(fake: TestClient, messages: list[Body]) -> list[Body]:
    """`messages` with the fake's next answer and the results of its calls."""
    response = post(fake, body(messages))
    assert response.status_code == 200, response.text
    answer = response.json()
    return [*messages, {"role": "assistant", "content": answer["content"]}, results(answer)]


def conversation(fake: TestClient, turns: int = 3) -> list[Body]:
    messages: list[Body] = [{"role": "user", "content": "Build it."}]
    for _ in range(turns):
        messages = turn(fake, messages)
    return messages


def copy(messages: list[Body]) -> Any:
    return json.loads(json.dumps(messages))


def without_thinking(messages: list[Body], among: list[tuple[int, int]] = PLACES) -> list[Body]:
    kept = copy(messages)
    for i, j in sorted(among, reverse=True):
        assert kept[i]["content"].pop(j)["type"] == "thinking"
    return list(kept)


def refused_at(response: httpx2.Response) -> tuple[int, int]:
    """The place a 400 names. Its text is the API's to the letter."""
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error"
    place, text = error["message"].split(": ", 1)
    assert text == REFUSED
    messages, i, content, j = place.split(".")
    assert (messages, content) == ("messages", "content")
    return int(i), int(j)


# The wire format


def test_a_thinking_block_streams_an_empty_text_and_then_its_signature() -> None:
    fake = client()
    sent = body([{"role": "user", "content": "Build it."}])
    whole = post(fake, sent).json()
    block = whole["content"][0]
    assert block == {"type": "thinking", "thinking": "", "signature": block["signature"]}
    assert len(block["signature"]) == 64
    records = post(fake, {**sent, "stream": True}).text.strip().split("\n\n")
    events = [json.loads(record.split("\n")[1].removeprefix("data: ")) for record in records]
    assert [event["type"] for event in events[:3]] == [
        "message_start",
        "ping",
        "content_block_start",
    ]
    assert events[2:7] == [
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": "", "signature": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": block["signature"]},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {**whole["content"][1], "input": {}},
        },
    ]


def test_the_real_sdk_reads_the_blocks_from_the_stream() -> None:
    async def run() -> anthropic.types.Message:
        transport = httpx2.ASGITransport(app=create_app({MODEL: TURNS}))
        async with httpx2.AsyncClient(transport=transport) as http:
            sdk = anthropic.AsyncAnthropic(
                api_key="k", base_url=LOCAL, http_client=http, max_retries=0
            )
            async with sdk.messages.stream(
                model=MODEL, max_tokens=1000, messages=[{"role": "user", "content": "go"}]
            ) as stream:
                return await stream.get_final_message()

    message = asyncio.run(run())
    whole = post(
        client(),
        {"model": MODEL, "max_tokens": 1000, "messages": [{"role": "user", "content": "go"}]},
    ).json()
    assert [block.model_dump(exclude_none=True) for block in message.content] == whole["content"]


# The bytes of these answers before the fake knew thinking blocks.
PLAIN = """\
event: message_start
data: {"type": "message_start", "message": {"id": "msg_fake_thinks_00", "type": "message", \
"role": "assistant", "model": "thinks", "content": [], "stop_reason": null, \
"stop_sequence": null, "usage": {"input_tokens": 20, "output_tokens": 1, \
"cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}}

event: ping
data: {"type": "ping"}

event: content_block_start
data: {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}

event: content_block_delta
data: {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi."}}

event: content_block_stop
data: {"type": "content_block_stop", "index": 0}

event: content_block_start
data: {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", \
"id": "toolu_fake_thinks_00_01", "name": "Bash", "input": {}}}

event: content_block_delta
data: {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", \
"partial_json": "{\\"command\\": \\"ls\\""}}

event: content_block_delta
data: {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", \
"partial_json": "}"}}

event: content_block_stop
data: {"type": "content_block_stop", "index": 1}

event: message_delta
data: {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": null}, \
"usage": {"output_tokens": 33}}

event: message_stop
data: {"type": "message_stop"}

"""


def test_a_scenario_without_thinking_answers_byte_for_byte_as_before() -> None:
    plain = scenario(
        [
            {"type": "text", "text": "Hi."},
            {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}},
        ]
    )
    sent = {"model": MODEL, "max_tokens": 100, "messages": [{"role": "user", "content": "go"}]}
    assert post(client(plain), {**sent, "stream": True}).text == PLAIN


def test_an_answer_cut_at_max_tokens_holds_no_thinking() -> None:
    cut = post(client(), body([{"role": "user", "content": "Build it."}], max_tokens=20)).json()
    assert cut["stop_reason"] == "max_tokens"
    assert [block["type"] for block in cut["content"]] == ["text"]


def test_a_signature_counts_toward_the_answers_tokens() -> None:
    fake, messages = client(), [{"role": "user", "content": "Build it."}]
    whole = post(fake, body(messages)).json()
    tokens = whole["usage"]["output_tokens"]
    assert tokens == estimate_tokens(whole["content"])
    assert post(fake, body(messages, max_tokens=tokens)).json() == whole
    assert post(fake, body(messages, max_tokens=tokens - 1)).json()["stop_reason"] == "max_tokens"


# The check


def test_the_same_request_gets_the_same_signatures_and_each_block_its_own() -> None:
    messages = conversation(client())
    assert messages == conversation(client())
    held = [messages[i]["content"][j]["signature"] for i, j in PLACES]
    assert len(set(held)) == len(PLACES)


def test_a_conversation_that_only_grows_passes() -> None:
    fake = client()
    response = post(fake, body(conversation(fake)))
    assert response.status_code == 200
    assert response.json()["content"][1] == {"type": "text", "text": "Done."}


def as_blocks(messages: Any) -> None:
    messages[0]["content"] = [{"type": "text", "text": "Build it."}]


def with_marks(messages: Any) -> None:
    for message in messages[1:]:
        message["content"][-1]["cache_control"] = {"type": "ephemeral"}


def with_other_key_order(messages: Any) -> None:
    used = messages[1]["content"][1]
    used["input"] = dict(reversed(used["input"].items()))


def with_an_answer_in_two_messages(messages: Any) -> None:
    content = messages[3]["content"]
    messages[3:4] = [
        {"role": "assistant", "content": content[:1]},
        {"role": "assistant", "content": content[1:]},
    ]


def with_text_in_a_block(messages: Any) -> None:
    messages[3]["content"][2]["thinking"] = "Two follows one."


def with_a_message_at_the_end(messages: Any) -> None:
    messages.append({"role": "system", "content": "It is midnight."})


@pytest.mark.parametrize(
    "change",
    [
        as_blocks,
        with_marks,
        with_other_key_order,
        with_an_answer_in_two_messages,
        with_text_in_a_block,
        with_a_message_at_the_end,
    ],
)
def test_a_change_the_api_does_not_count_passes(change: Callable[[Any], None]) -> None:
    fake = client()
    messages = copy(conversation(fake))
    change(messages)
    assert post(fake, body(messages)).status_code == 200


@pytest.mark.parametrize(
    "fields",
    [
        {"max_tokens": 900, "metadata": {"user_id": "u"}, "output_config": {"effort": "low"}},
        {"system": [{**SYSTEM[0], "cache_control": {"type": "ephemeral"}}]},
        {"system": "Build apps."},
        {"tools": [TOOLS[0], {**TOOLS[1], "cache_control": {"type": "ephemeral"}}]},
        {"tools": [*TOOLS, {"name": "Later", "defer_loading": True}]},
    ],
    ids=["parameters", "system-mark", "system-string", "tool-mark", "deferred-tool"],
)
def test_a_field_the_api_does_not_compare_passes(fields: Body) -> None:
    fake = client()
    assert post(fake, body(conversation(fake), **fields)).status_code == 200


@pytest.mark.parametrize(
    "left_out",
    [PLACES[:1], PLACES[:3], PLACES[3:], PLACES[1:], PLACES],
    ids=["oldest", "old-three", "newest", "new-three", "all"],
)
def test_the_oldest_the_newest_or_all_thinking_may_be_left_out(
    left_out: list[tuple[int, int]],
) -> None:
    fake = client()
    messages = without_thinking(conversation(fake), left_out)
    assert post(fake, body(messages)).status_code == 200


@pytest.mark.parametrize(
    "fields",
    [
        {"system": [{"type": "text", "text": "Build apps. Today is Tuesday."}]},
        {"system": None},
        {"tools": [{**TOOLS[0], "description": "Run one command."}, TOOLS[1]]},
        {"tools": [*TOOLS, {"name": "New"}]},
        {"tools": TOOLS[::-1]},
        {"tools": None},
    ],
    ids=["system", "no-system", "tool", "new-tool", "tool-order", "no-tools"],
)
def test_a_changed_system_prompt_or_tool_refuses_the_first_block(fields: Body) -> None:
    fake = client()
    assert refused_at(post(fake, body(conversation(fake), **fields))) == PLACES[0]


def first_prompt(messages: Any) -> None:
    messages[0]["content"] = "Build it now."


def first_result(messages: Any) -> None:
    messages[2]["content"][0]["content"] = "changed"


def first_call(messages: Any) -> None:
    messages[1]["content"][1]["input"]["timeout"] = 6


def text_before_it(messages: Any) -> None:
    messages[3]["content"][1]["text"] = "Now 2."


def inserted_message(messages: Any) -> None:
    messages.insert(3, {"role": "system", "content": "Hurry."})


def middle_block(messages: Any) -> None:
    del messages[3]["content"][0]


def middle_turn(messages: Any) -> None:
    del messages[3]["content"][2], messages[3]["content"][0]


def moved_block(messages: Any) -> None:
    content = messages[3]["content"]
    content[0], content[2] = content[2], content[0]


def made_up_signature(messages: Any) -> None:
    messages[5]["content"][0]["signature"] = "EqoBCkgIAR"


def cut_signature(messages: Any) -> None:
    block = messages[1]["content"][0]
    block["signature"] = block["signature"][:40]


def no_signature(messages: Any) -> None:
    del messages[1]["content"][0]["signature"]


@pytest.mark.parametrize(
    ("change", "place"),
    [
        (first_prompt, (1, 0)),
        # Only the thinking after a change is refused.
        (first_result, (3, 0)),
        (first_call, (3, 0)),
        (text_before_it, (3, 2)),
        (inserted_message, (4, 0)),
        # What follows a block that is gone: the run has a gap.
        (middle_block, (3, 1)),
        (middle_turn, (5, 0)),
        (moved_block, (3, 0)),
        (made_up_signature, (5, 0)),
        (cut_signature, (1, 0)),
        (no_signature, (1, 0)),
    ],
)
def test_a_block_sent_back_after_a_change_is_refused(
    change: Callable[[Any], None], place: tuple[int, int]
) -> None:
    fake = client()
    messages = copy(conversation(fake))
    change(messages)
    for stream in (False, True):
        assert refused_at(post(fake, body(messages, stream=stream))) == place
    # The change alone is no reason: without the thinking the request passes.
    for message in messages:
        if isinstance(message["content"], list):
            message["content"] = [b for b in message["content"] if b["type"] != "thinking"]
    assert post(fake, body(messages)).status_code == 200


def test_a_request_refused_for_a_thinking_block_keeps_its_input_estimate() -> None:
    fake = client()
    sent = body(conversation(fake, turns=1), system="Build a game.")
    assert refused_at(post(fake, sent)) == (1, 0)
    size = estimate_tokens({key: sent[key] for key in ("system", "tools", "messages")})
    assert fake.get("/_fake/requests").json()[-1]["input_estimate"] == size


def attributed(mark: str, *others: Body) -> list[Body]:
    """The CLI's first `system` block, with a mark made from the conversation, then others."""
    text = f"x-anthropic-billing-header: cc_version=2.1.354.{mark}; cc_entrypoint=sdk-cli;"
    return [{"type": "text", "text": text}, *others]


def test_the_clis_attribution_never_counts_where_it_comes_first() -> None:
    fake = client()
    start = {"system": attributed("086", *SYSTEM)}
    first = [{"role": "user", "content": "Build it."}]
    answer = post(fake, body(first, **start)).json()
    messages = [*first, {"role": "assistant", "content": answer["content"]}, results(answer)]
    for system in (start["system"], attributed("1f4", *SYSTEM), SYSTEM):
        assert post(fake, body(messages, system=system)).status_code == 200
    # Behind another block it is text of the prompt, and so is what stands after it.
    for system in ([*SYSTEM, *attributed("086")], attributed("086"), attributed("086", *TOOL_HINT)):
        assert refused_at(post(fake, body(messages, system=system))) == (1, 0)


@pytest.mark.parametrize("part", ["system", "tools"])
@pytest.mark.parametrize(
    "shape", [["Build apps."], [None], [{"text": 5}], {"text": "x"}, 5, {}, 0, False]
)
def test_a_prompt_of_another_shape_is_answered_and_counts(part: str, shape: Any) -> None:
    """The fake checks the shape of neither part: such a request gets its answer."""
    fake = client()
    first = [{"role": "user", "content": "Build it."}]
    answered = post(fake, body(first, **{part: shape}))
    assert answered.status_code == 200
    answer = answered.json()
    messages = [*first, {"role": "assistant", "content": answer["content"]}, results(answer)]
    assert post(fake, body(messages, **{part: shape})).status_code == 200
    # Another value is a change, and so is none, sent as null or left out.
    left_out = body(messages)
    del left_out[part]
    for changed in (body(messages), body(messages, **{part: None}), left_out):
        assert refused_at(post(fake, changed)) == (1, 0)


def test_the_role_of_an_earlier_message_counts() -> None:
    fake = client()
    start = [{"role": "user", "content": "Build it."}, {"role": "user", "content": "Be quick."}]
    messages = turn(fake, start)
    assert post(fake, body(messages)).status_code == 200
    messages[1] = {**messages[1], "role": "system"}
    assert refused_at(post(fake, body(messages))) == (2, 0)


# The fault


def test_a_stale_fault_refuses_the_blocks_of_one_request_for_good_and_no_later_one() -> None:
    fake = client()
    fault = {"model": MODEL, "count": 1, "kind": "stale_thinking"}
    assert fake.put("/_fake/fault", json=fault).status_code == 204
    # The first request holds no block, so it does not take the fault.
    messages = conversation(fake, turns=1)
    assert refused_at(post(fake, body(messages))) == (1, 0)
    # The fault is used up. The block stays refused.
    assert refused_at(post(fake, body(messages))) == (1, 0)

    later = turn(fake, without_thinking(messages, PLACES[:1]))
    later = turn(fake, later)
    assert later[3]["content"][0]["type"] == "thinking"
    assert post(fake, body(later)).status_code == 200
    # The old block put back is refused, whatever else the request holds.
    back = copy(later)
    back[1]["content"].insert(0, messages[1]["content"][0])
    assert refused_at(post(fake, body(back))) == (1, 0)

    log = fake.get("/_fake/requests").json()
    assert [(entry["status"], entry.get("fault")) for entry in log] == [
        (200, None),
        (400, "stale_thinking"),
        (400, None),
        (200, None),
        (200, None),
        (200, None),
        (400, None),
    ]
    assert log[1]["error"] == log[2]["error"] == f"messages.1.content.0: {REFUSED}"


def test_a_stale_fault_lets_the_first_requests_that_hold_thinking_through() -> None:
    fake = client()
    fault = {"model": MODEL, "count": 1, "after": 2, "kind": "stale_thinking"}
    assert fake.put("/_fake/fault", json=fault).status_code == 204
    # The first request holds no block and does not count. The next two get their answers.
    messages = conversation(fake, turns=3)
    assert refused_at(post(fake, body(messages))) == (1, 0)
    assert post(fake, body(without_thinking(messages))).status_code == 200
    log = fake.get("/_fake/requests").json()
    assert [entry.get("fault") for entry in log] == [None, None, None, "stale_thinking", None]


def test_a_stale_fault_counts_the_requests_that_hold_thinking() -> None:
    fake = client()
    messages = conversation(fake, turns=2)
    fake.put("/_fake/fault", json={"model": MODEL, "count": 2, "kind": "stale_thinking"})
    # Not taken: no thinking, and a request the fake refuses for another reason.
    assert post(fake, body(without_thinking(messages, PLACES[:3]))).status_code == 200
    assert "tool_use ids" in post(fake, body([*messages[:-1], messages[0]])).text
    # Taken by the request with the oldest block alone, then by the whole conversation.
    assert refused_at(post(fake, body(messages[:3]))) == (1, 0)
    assert refused_at(post(fake, body(without_thinking(messages, PLACES[:1])))) == (3, 0)
    newest = without_thinking(messages, PLACES[:2])
    assert refused_at(post(fake, body(newest))) == (3, 1)
    log = fake.get("/_fake/requests").json()
    assert [entry.get("fault") for entry in log[-5:]] == [
        None,
        None,
        "stale_thinking",
        "stale_thinking",
        None,
    ]


@pytest.mark.parametrize(
    "change", [first_prompt, middle_block, made_up_signature, cut_signature, no_signature]
)
def test_a_request_that_is_refused_anyway_leaves_the_fault(change: Callable[[Any], None]) -> None:
    fake = client()
    messages = conversation(fake)
    fake.put("/_fake/fault", json={"model": MODEL, "count": 1, "kind": "stale_thinking"})
    changed = copy(messages)
    change(changed)
    refused_at(post(fake, body(changed)))
    # Taken by the next one, whose blocks would pass.
    refused_at(post(fake, body(messages)))
    log = fake.get("/_fake/requests").json()
    assert [entry.get("fault") for entry in log[-2:]] == [None, "stale_thinking"]


def without_its_version(headers: dict[str, str]) -> dict[str, str]:
    return {name: value for name, value in headers.items() if name != "anthropic-version"}


def without_its_key(headers: dict[str, str]) -> dict[str, str]:
    return {name: value for name, value in headers.items() if name != "x-api-key"}


@pytest.mark.parametrize(("change", "status"), [(without_its_version, 400), (without_its_key, 401)])
def test_a_request_refused_for_its_headers_leaves_the_fault_and_its_blocks(
    change: Callable[[dict[str, str]], dict[str, str]], status: int
) -> None:
    fake = client()
    messages = conversation(fake)
    fake.put("/_fake/fault", json={"model": MODEL, "count": 1, "kind": "stale_thinking"})
    refused = fake.post("/v1/messages", json=body(messages), headers=change(HEADERS))
    assert (refused.status_code, "signature" in refused.text) == (status, False)
    refused_at(post(fake, body(messages)))
    log = fake.get("/_fake/requests").json()
    assert [entry.get("fault") for entry in log[-2:]] == [None, "stale_thinking"]


def test_a_request_in_a_busy_window_leaves_the_fault() -> None:
    fake = client()
    messages = conversation(fake)
    fake.put("/_fake/fault", json={"model": MODEL, "count": 1, "kind": "stale_thinking"})
    fake.put("/_fake/busy", json={"seconds": 60, "status": 529})
    assert post(fake, body(messages)).status_code == 529
    fake.delete("/_fake/busy")
    refused_at(post(fake, body(messages)))
    log = fake.get("/_fake/requests").json()
    assert [entry.get("fault") for entry in log[-2:]] == [None, "stale_thinking"]


def test_a_request_with_a_stale_block_leaves_the_next_fault() -> None:
    fake = client()
    messages = conversation(fake, turns=1)
    fake.put("/_fake/fault", json={"model": MODEL, "count": 2, "kind": "stale_thinking"})
    refused_at(post(fake, body(messages)))
    refused_at(post(fake, body(messages)))
    # New thinking, since the stale block is left out.
    later = turn(fake, without_thinking(messages, PLACES[:1]))
    refused_at(post(fake, body(later)))
    log = fake.get("/_fake/requests").json()
    faults = [entry.get("fault") for entry in log[-4:]]
    assert faults == ["stale_thinking", None, None, "stale_thinking"]


def test_a_stale_block_after_a_good_one_is_refused() -> None:
    fake = client()
    messages = conversation(fake, turns=2)
    fake.put("/_fake/fault", json={"model": MODEL, "count": 1, "kind": "stale_thinking"})
    # The request that takes the fault leaves the oldest block out, so that one stays good.
    assert refused_at(post(fake, body(without_thinking(messages, PLACES[:1])))) == (3, 0)
    assert refused_at(post(fake, body(messages))) == (3, 0)


def test_a_stale_fault_refuses_the_blocks_of_one_session_alone() -> None:
    """Two jobs with the same words hold blocks with the same signature."""
    fake = client()
    messages = conversation(fake, turns=1)
    fake.put("/_fake/fault", json={"model": MODEL, "count": 1, "kind": "stale_thinking"})
    assert refused_at(post(fake, body(messages), "one")) == (1, 0)
    assert post(fake, body(messages), "two").status_code == 200
    # The other session is handed the block anew. That lifts nothing for the first.
    assert post(fake, body(messages[:1]), "two").status_code == 200
    assert refused_at(post(fake, body(messages), "one")) == (1, 0)


def test_a_stale_fault_refuses_the_blocks_for_one_model_alone() -> None:
    fake = TestClient(create_app({MODEL: TURNS, "thinks-too": TURNS}), base_url=LOCAL)
    messages = conversation(fake, turns=1)
    fake.put("/_fake/fault", json={"model": MODEL, "count": 1, "kind": "stale_thinking"})
    assert refused_at(post(fake, body(messages))) == (1, 0)
    assert post(fake, body(messages, model="thinks-too")).status_code == 200
    # The other model hands the same block out. That lifts nothing for the first.
    assert post(fake, body(messages[:1], model="thinks-too")).status_code == 200
    assert refused_at(post(fake, body(messages))) == (1, 0)


def test_a_stale_block_is_good_again_once_handed_out_anew_or_the_faults_are_cleared() -> None:
    fake = client()
    messages = conversation(fake, turns=1)
    fault = {"model": MODEL, "count": 1, "kind": "stale_thinking"}
    fake.put("/_fake/fault", json=fault)
    refused_at(post(fake, body(messages)))
    # The same first call gets the same block, as a new one.
    assert post(fake, body(conversation(fake, turns=1))).status_code == 200

    fake.put("/_fake/fault", json=fault)
    refused_at(post(fake, body(messages)))
    assert fake.delete("/_fake/fault").status_code == 204
    assert post(fake, body(messages)).status_code == 200


@pytest.mark.parametrize("extra", [{"status": 400}, {"seconds": 1}, {"retry_after": 1}])
def test_a_stale_fault_takes_no_other_field(extra: Body) -> None:
    fault = {"model": MODEL, "count": 1, "kind": "stale_thinking", **extra}
    assert client().put("/_fake/fault", json=fault).status_code == 422
