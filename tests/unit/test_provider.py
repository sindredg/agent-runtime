"""The provider client's handling of failures, against a stubbed HTTP transport.

The successful path is tested against the fake provider over real HTTP in
tests/integration.
"""

import asyncio
import dataclasses
import json
import warnings
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest

from fake_provider.messages import encode_sse, stream_events
from runtime.config import WorkerConfig
from runtime.provider.base import ModelRequest, ModelResponse, ProviderError, Refusal
from runtime.provider.messages import (
    CLAUDE_API_URL,
    MAX_RETRY_AFTER,
    MAX_TOKEN_COUNT,
    NAME_LENGTH,
    AnthropicProvider,
    _thinking_tokens,
    _wrong_fields,
    retry_after,
)
from runtime.worker import __main__ as worker_main
from runtime.worker.__main__ import quiet_serializer_warnings

TOOL = {"name": "read_file", "input_schema": {"type": "object"}}
REQUEST = ModelRequest(
    model="m", max_tokens=100, messages=[{"role": "user", "content": "hi"}], user_id="job-1"
)
MESSAGE = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "m",
    "content": [{"type": "text", "text": "hello there, this is a longer text"}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 3, "output_tokens": 9},
}
STREAM = [encode_sse(event, data) for event, data in stream_events(MESSAGE)]


def complete(handler: Callable[[httpx2.Request], httpx2.Response]) -> ModelResponse:
    async def run() -> ModelResponse:
        http_client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
        provider = AnthropicProvider(
            api_key="k", base_url="http://provider", http_client=http_client
        )
        try:
            return await provider.complete(REQUEST)
        finally:
            await provider.aclose()

    return asyncio.run(run())


def sse(chunks: list[bytes]) -> httpx2.Response:
    return httpx2.Response(
        200, headers={"content-type": "text/event-stream"}, content=b"".join(chunks)
    )


def error(
    status: int,
    kind: str,
    headers: dict[str, str] | None = None,
    details: dict[str, str] | None = None,
) -> httpx2.Response:
    detail: dict[str, object] = {"type": kind, "message": "nope"}
    if details is not None:
        detail["details"] = details
    return httpx2.Response(status, json={"type": "error", "error": detail}, headers=headers)


def test_a_complete_stream_becomes_the_response() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return sse(STREAM)

    response = complete(handler)
    assert response == ModelResponse(
        id="msg_1",
        model="m",
        content=[{"type": "text", "text": "hello there, this is a longer text"}],
        stop_reason="end_turn",
        input_tokens=3,
        output_tokens=9,
    )
    sent = json.loads(seen[0].content)
    assert sent["stream"] is True
    assert sent["metadata"] == {"user_id": "job-1"}
    assert "system" not in sent
    assert "tools" not in sent
    assert "tool_choice" not in sent


@pytest.mark.parametrize(
    ("status", "kind", "retryable", "busy"),
    [
        (400, "invalid_request_error", False, False),
        (401, "authentication_error", False, False),
        (404, "not_found_error", False, False),
        (408, "timeout_error", True, False),
        (413, "request_too_large", False, False),
        (429, "rate_limit_error", True, True),
        (500, "api_error", True, False),
        (504, "timeout_error", True, False),
        (529, "overloaded_error", True, True),
    ],
)
def test_an_error_status_is_classified(status: int, kind: str, retryable: bool, busy: bool) -> None:
    """Only a rate limit and overload make the job wait (ADR 0018). The rest fail it."""
    with pytest.raises(ProviderError) as raised:
        complete(lambda request: error(status, kind))
    assert raised.value.status == status
    assert raised.value.retryable is retryable
    assert raised.value.busy is busy
    assert raised.value.retry_after is None


@pytest.mark.parametrize("status", [429, 529])
def test_a_busy_answer_carries_its_retry_after(status: int) -> None:
    kind = "rate_limit_error" if status == 429 else "overloaded_error"
    with pytest.raises(ProviderError) as raised:
        complete(lambda request: error(status, kind, headers={"retry-after": "5"}))
    assert raised.value.busy is True
    assert raised.value.retry_after == 5


def test_a_spend_cap_is_not_waited_out() -> None:
    """The Claude API's spend-cap 429 has the rate limit's type and no `retry-after`.

    Waiting does not lift it, so the job fails instead of waiting until its deadline.
    """
    capped = error(429, "rate_limit_error", details={"error_code": "enforced_spend_limit_reached"})
    with pytest.raises(ProviderError) as raised:
        complete(lambda request: capped)
    assert raised.value.status == 429
    assert raised.value.busy is False
    assert raised.value.retryable is False


def test_a_ramp_limit_429_is_waited_out() -> None:
    ramp = error(429, "rate_limit_error", details={"error_code": "ramp_limit_exceeded"})
    with pytest.raises(ProviderError) as raised:
        complete(lambda request: ramp)
    assert raised.value.busy is True


@pytest.mark.parametrize(
    ("header", "seconds"),
    [
        (None, None),
        ("5", 5),
        (" 12 ", 12),
        ("0", 0),
        ("1.5", 1.5),
        ("-1", None),
        ("soon", None),
        ("Wed, 18 Nov 2026 15:00:00 GMT", None),
        ("nan", None),
        ("inf", None),
        ("1e12", MAX_RETRY_AFTER),
    ],
)
def test_retry_after_is_read_as_seconds(header: str | None, seconds: float | None) -> None:
    assert retry_after(header) == seconds


def test_the_client_does_not_retry_by_itself() -> None:
    calls = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return error(429, "rate_limit_error")

    with pytest.raises(ProviderError):
        complete(handler)
    assert calls == 1


@pytest.mark.parametrize("keep", [1, 3, len(STREAM) - 2])
def test_a_stream_that_ends_early_is_an_error_not_a_short_answer(keep: int) -> None:
    """The stream stops before message_delta: nothing of the fragment is returned."""
    with pytest.raises(ProviderError) as raised:
        complete(lambda request: sse(STREAM[:keep]))
    assert raised.value.retryable is True
    assert raised.value.status is None


def test_a_connection_failure_is_retryable() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    with pytest.raises(ProviderError) as raised:
        complete(handler)
    assert raised.value.retryable is True
    assert raised.value.status is None


def stream_error(kind: str, details: dict[str, str] | None = None) -> bytes:
    detail: dict[str, object] = {"type": kind, "message": "nope"}
    if details is not None:
        detail["details"] = details
    return encode_sse("error", {"type": "error", "error": detail})


def test_a_spend_cap_inside_a_stream_is_not_waited_out() -> None:
    """The same test as for the 429 status: waiting does not lift a spend cap."""
    capped = stream_error("rate_limit_error", {"error_code": "enforced_spend_limit_reached"})
    with pytest.raises(ProviderError) as raised:
        complete(lambda request: sse([*STREAM[:3], capped]))
    assert raised.value.busy is False
    assert raised.value.retryable is False


@pytest.mark.parametrize(
    ("kind", "retryable", "busy"),
    [
        # Output may have begun, so the call can be billed: it falls under the caps.
        ("overloaded_error", True, False),
        ("api_error", True, False),
        ("rate_limit_error", True, False),
        ("invalid_request_error", False, False),
    ],
)
def test_an_error_event_inside_a_started_stream_is_classified_by_its_type(
    kind: str, retryable: bool, busy: bool
) -> None:
    """The HTTP status was 200. The error arrives as an event after some output."""
    with pytest.raises(ProviderError) as raised:
        complete(lambda request: sse([*STREAM[:3], stream_error(kind)]))
    assert raised.value.retryable is retryable
    assert raised.value.busy is busy
    assert raised.value.status is None
    assert kind in str(raised.value)


@pytest.mark.parametrize(
    "response",
    [
        sse([]),
        sse([encode_sse("ping", {"type": "ping"})]),
        sse([b"event: message_start\ndata: {not json\n\n"]),
        httpx2.Response(200, json={"hello": "not a stream"}),
        httpx2.Response(200, text="<html>a proxy's page</html>"),
        httpx2.Response(204),
        sse(
            [
                STREAM[0],
                encode_sse(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": 5,
                        "delta": {"type": "text_delta", "text": "x"},
                    },
                ),
            ]
        ),
        sse([encode_sse("message_start", {"type": "message_start", "message": "text"})]),
    ],
    ids=[
        "empty",
        "ping-only",
        "bad-json-line",
        "json-body",
        "html-body",
        "no-content",
        "delta-out-of-range",
        "message-is-a-string",
    ],
)
def test_a_200_that_is_not_a_message_stream_is_a_provider_error(response: httpx2.Response) -> None:
    with pytest.raises(ProviderError) as raised:
        complete(lambda request: response)
    assert raised.value.retryable is True
    assert raised.value.status is None


@pytest.mark.parametrize("fault", [AttributeError, IndexError])
def test_a_fault_in_building_the_request_is_not_taken_for_a_bad_answer(
    monkeypatch: pytest.MonkeyPatch, fault: type[Exception]
) -> None:
    """It would only fail again, so it is not sent again as a provider error."""

    def broken(**_: object) -> None:
        raise fault("a fault before anything was sent")

    async def run() -> None:
        http_client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda request: httpx2.Response(500))
        )
        provider = AnthropicProvider(
            api_key="k", base_url="http://provider", http_client=http_client
        )
        monkeypatch.setattr(provider._client.messages, "stream", broken)
        try:
            await provider.complete(REQUEST)
        finally:
            await provider.aclose()

    with pytest.raises(fault):
        asyncio.run(run())


def test_the_worker_keeps_a_serializer_warning_off_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The SDK dumps `message_start` with warnings on. A field of the wrong type is quoted."""
    marker = "explanation-quoted-by-a-warning"
    events = list(stream_events(MESSAGE))
    name, start = events[0]
    start["message"]["stop_details"] = {
        "type": "refusal",
        "category": "cyber",
        "explanation": [marker],
    }
    chunks = [encode_sse(name, start), *(encode_sse(n, d) for n, d in events[1:])]
    with warnings.catch_warnings():
        quiet_serializer_warnings()
        response = complete(lambda request: sse(chunks))
    assert response.stop_reason == MESSAGE["stop_reason"]
    assert marker not in capsys.readouterr().err


def test_the_worker_process_drops_serializer_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    async def nothing(config: object) -> None:
        return None

    monkeypatch.setattr(worker_main, "run", nothing)
    monkeypatch.setattr(worker_main, "configure_logging", lambda: None)
    monkeypatch.setattr(WorkerConfig, "from_env", staticmethod(lambda: None))
    with warnings.catch_warnings():
        worker_main.main()
        installed = [
            (action, message.pattern if message else None)
            for action, message, *_ in warnings.filters
        ]
    assert ("ignore", "Pydantic serializer warnings") in installed


def test_a_refusal_shows_no_explanation_in_its_repr() -> None:
    assert "secret words" not in repr(Refusal(category="cyber", explanation="secret words"))


def test_the_base_url_never_comes_from_the_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SDK reads ANTHROPIC_BASE_URL itself when given none. The client always gives one."""
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://somewhere-else:1")
    default = AnthropicProvider(api_key="k", base_url=None)
    assert str(default._client.base_url).rstrip("/") == CLAUDE_API_URL
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "")
    assert str(AnthropicProvider(api_key="k")._client.base_url).rstrip("/") == CLAUDE_API_URL
    chosen = AnthropicProvider(api_key="k", base_url="http://fake:8000")
    assert str(chosen._client.base_url).rstrip("/") == "http://fake:8000"


@pytest.mark.parametrize("error", [ValueError("bad argument"), TypeError("bad type")])
def test_an_error_that_a_second_try_cannot_fix_is_not_retryable(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """The SDK refuses to build the request. Sending it again would fail the same way."""

    async def run() -> None:
        provider = AnthropicProvider(api_key="k", base_url="http://provider")

        def refuse(**kwargs: object) -> None:
            raise error

        monkeypatch.setattr(provider._client.messages, "stream", refuse)
        try:
            await provider.complete(REQUEST)
        finally:
            await provider.aclose()

    with pytest.raises(ProviderError) as raised:
        asyncio.run(run())
    assert raised.value.retryable is False
    assert raised.value.status is None


# A refusal's details and the thinking count, as the SDK hands them over

LEFT_OUT = object()


def answered(
    *, stop_reason: str = "refusal", details: Any = LEFT_OUT, thinking: Any = LEFT_OUT
) -> ModelResponse:
    """The response to a stream whose `message_delta` carries these values as they are."""
    chunks = []
    for event, data in stream_events({**MESSAGE, "stop_reason": stop_reason}):
        if event == "message_delta":
            if details is not LEFT_OUT:
                data["delta"]["stop_details"] = details
            if thinking is not LEFT_OUT:
                data["usage"]["output_tokens_details"] = {"thinking_tokens": thinking}
        chunks.append(encode_sse(event, data))
    return complete(lambda request: sse(chunks))


def test_a_refusal_is_read_with_its_category_and_explanation() -> None:
    response = answered(details={"type": "refusal", "category": "cyber", "explanation": "why"})
    assert response.stop_reason == "refusal"
    assert response.refusal == Refusal(category="cyber", explanation="why")


def test_a_category_the_sdk_does_not_know_is_kept() -> None:
    details = {"type": "refusal", "category": "new_kind-2", "explanation": None}
    assert answered(details=details).refusal == Refusal("new_kind-2", None)


@pytest.mark.parametrize("details", [LEFT_OUT, None], ids=["left out", "null"])
def test_a_refusal_without_details_has_both_fields_null(details: Any) -> None:
    assert answered(details=details).refusal == Refusal(None, None)


def test_details_on_another_stop_reason_are_not_read() -> None:
    details = {"type": "refusal", "category": "cyber", "explanation": "why"}
    assert answered(stop_reason="end_turn", details=details).refusal is None


def test_an_ordinary_answer_has_no_refusal_and_no_thinking_count() -> None:
    response = complete(lambda request: sse(STREAM))
    assert response.refusal is None
    assert response.thinking_tokens is None


@pytest.mark.parametrize(
    "category",
    [
        7,
        True,
        ["cyber"],
        {"a": 1},
        "",
        "c" * 65,
        "CYBER",
        "cy ber",
        "cyber\n",
        "cy\x1b[31mber",
        "cy\x00ber",
        "cy\ud800ber",
        "cyb\u00e9r",
    ],
)
def test_a_category_that_is_not_a_short_name_is_dropped(category: Any) -> None:
    details = {"type": "refusal", "category": category, "explanation": "why"}
    assert answered(details=details).refusal == Refusal(None, "why")


def test_the_longest_category_is_kept() -> None:
    details = {"type": "refusal", "category": "c" * 64}
    assert answered(details=details).refusal == Refusal("c" * 64, None)


@pytest.mark.parametrize("explanation", [7, True, ["why"], {"a": 1}])
def test_an_explanation_that_is_not_text_is_dropped(explanation: Any) -> None:
    details = {"type": "refusal", "category": "cyber", "explanation": explanation}
    assert answered(details=details).refusal == Refusal("cyber", None)


@pytest.mark.parametrize("details", ["nonsense", 5, [1], True, {}, {"category": None}])
def test_details_of_another_shape_are_a_refusal_with_null_fields(details: Any) -> None:
    assert answered(details=details).refusal == Refusal(None, None)


def test_thinking_tokens_are_read() -> None:
    assert answered(stop_reason="end_turn", thinking=5).thinking_tokens == 5
    assert answered(stop_reason="end_turn", thinking=0).thinking_tokens == 0


def test_a_thinking_count_above_the_output_is_dropped() -> None:
    output = 9
    assert MESSAGE["usage"] == {"input_tokens": 3, "output_tokens": output}
    assert answered(stop_reason="end_turn", thinking=output).thinking_tokens == output
    assert answered(stop_reason="end_turn", thinking=output + 1).thinking_tokens is None
    assert answered(stop_reason="end_turn", thinking=10**30).thinking_tokens is None


@pytest.mark.parametrize("thinking", [-1, 1.5, "abc", [1], {"a": 1}, None])
def test_a_thinking_count_that_is_not_a_count_is_dropped(thinking: Any) -> None:
    assert answered(stop_reason="end_turn", thinking=thinking).thinking_tokens is None


@pytest.mark.parametrize("value", [True, False, -1, "5", 1.5, None, [1]])
def test_the_thinking_check_keeps_only_a_plain_count(value: Any) -> None:
    """Called directly: on a stream the SDK turns `true` and `"5"` into ints first."""
    usage = SimpleNamespace(output_tokens_details=SimpleNamespace(thinking_tokens=value))
    assert _thinking_tokens(usage) is None


@pytest.mark.parametrize("details", ["nonsense", 5, [1], {"other": 1}])
def test_usage_details_of_another_shape_have_no_thinking_count(details: Any) -> None:
    chunks = []
    for event, data in stream_events({**MESSAGE, "stop_reason": "end_turn"}):
        if event == "message_delta":
            data["usage"]["output_tokens_details"] = details
        chunks.append(encode_sse(event, data))
    assert complete(lambda request: sse(chunks)).thinking_tokens is None


# The id, the model, the stop reason and the token counts, as the SDK hands them over

MARKER = "provider-written-marker"


def message(**fields: Any) -> SimpleNamespace:
    """A message as the SDK's stream builds it: each field whatever the provider sent."""
    usage = SimpleNamespace(
        input_tokens=fields.pop("input_tokens", 3), output_tokens=fields.pop("output_tokens", 9)
    )
    return SimpleNamespace(
        **{"id": "msg_1", "model": "m", "stop_reason": "end_turn", **fields}, usage=usage
    )


def test_a_message_of_the_right_types_has_no_wrong_field() -> None:
    assert _wrong_fields(message()) == []
    assert _wrong_fields(message(input_tokens=0, output_tokens=MAX_TOKEN_COUNT)) == []
    assert _wrong_fields(message(id="i" * NAME_LENGTH, stop_reason="s" * 64)) == []


WRONG_COUNTS = [-1, True, False, 1.5, "5", None, [1], {"a": 1}, MAX_TOKEN_COUNT + 1, 10**30]


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens"])
@pytest.mark.parametrize("value", WRONG_COUNTS)
def test_a_token_count_that_is_not_a_count_is_named(field: str, value: Any) -> None:
    assert _wrong_fields(message(**{field: value})) == [f"usage.{field} ({type(value).__name__})"]


@pytest.mark.parametrize(
    "value", [None, 7, True, ["end_turn"], {"a": 1}, "", "End_Turn", "end turn", "s" * 65, "x\n"]
)
def test_a_stop_reason_that_is_not_a_short_word_is_named(value: Any) -> None:
    assert _wrong_fields(message(stop_reason=value)) == [f"stop_reason ({type(value).__name__})"]


@pytest.mark.parametrize("field", ["id", "model"])
@pytest.mark.parametrize(
    "value", [None, 7, ["m"], {"a": 1}, "", "n" * (NAME_LENGTH + 1), "m\x00", "m\ud800", "m\n"]
)
def test_an_id_or_model_that_is_not_a_short_text_is_named(field: str, value: Any) -> None:
    assert _wrong_fields(message(**{field: value})) == [f"{field} ({type(value).__name__})"]


def test_a_wrong_field_is_named_with_its_type_and_never_its_value() -> None:
    wrong = _wrong_fields(
        message(id={"a": MARKER}, stop_reason=MARKER * 100, input_tokens=[MARKER])
    )

    assert wrong == ["id (dict)", "stop_reason (str)", "usage.input_tokens (list)"]


def test_a_message_without_usage_names_both_counts() -> None:
    without = SimpleNamespace(id="i", model="m", stop_reason="end_turn", usage=None)

    assert _wrong_fields(without) == [
        "usage.input_tokens (NoneType)",
        "usage.output_tokens (NoneType)",
    ]


def streamed(change: Callable[[str, dict[str, Any]], None]) -> ModelResponse:
    """The response to a stream whose events `change` has edited."""
    chunks = []
    for event, data in stream_events(MESSAGE):
        change(event, data)
        chunks.append(encode_sse(event, data))
    return complete(lambda request: sse(chunks))


def set_in(event_name: str, path: list[str], value: Any) -> Callable[[str, dict[str, Any]], None]:
    def change(event: str, data: dict[str, Any]) -> None:
        if event == event_name:
            target = data
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value

    return change


STREAM_FIELDS = {
    "id": ("message_start", ["message", "id"]),
    "model": ("message_start", ["message", "model"]),
    "input_tokens": ("message_start", ["message", "usage", "input_tokens"]),
    "stop_reason": ("message_delta", ["delta", "stop_reason"]),
    "output_tokens": ("message_delta", ["usage", "output_tokens"]),
}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("input_tokens", -5),
        ("input_tokens", {"a": MARKER}),
        ("output_tokens", -5),
        ("output_tokens", [MARKER]),
        ("output_tokens", 10**30),
        ("stop_reason", {"a": MARKER}),
        ("stop_reason", [MARKER]),
        ("stop_reason", MARKER * 10_000),
        ("stop_reason", 7),
        ("id", {"a": MARKER}),
        ("id", MARKER * 100),
        ("model", [MARKER]),
    ],
)
def test_a_stream_with_a_field_of_the_wrong_type_is_a_provider_error(
    field: str, value: Any
) -> None:
    event, path = STREAM_FIELDS[field]

    # As in the worker: the SDK warns about a wrong type in the first event.
    with warnings.catch_warnings(), pytest.raises(ProviderError) as raised:
        quiet_serializer_warnings()
        streamed(set_in(event, path, value))

    assert raised.value.retryable is False
    assert MARKER not in str(raised.value)


def test_a_negative_count_cannot_lower_what_a_job_is_charged() -> None:
    """-5 in and 9 out would add up to 4, which is not negative and would be stored."""
    with pytest.raises(ProviderError) as raised:
        streamed(set_in("message_start", ["message", "usage", "input_tokens"], -5))

    assert str(raised.value) == (
        "not what a message holds: the response's usage.input_tokens (int)"
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [("id", "i" * 300), ("model", [MARKER]), ("stop_reason", "Not A Reason")],
)
def test_a_response_with_a_wrong_field_charges_the_tokens_it_reports(
    field: str, value: Any
) -> None:
    """Paid for and not usable: the job that fails on it is charged both counts."""
    event, path = STREAM_FIELDS[field]

    with warnings.catch_warnings(), pytest.raises(ProviderError) as raised:
        quiet_serializer_warnings()
        streamed(set_in(event, path, value))

    assert raised.value.retryable is False
    assert raised.value.tokens == 3 + 9


@pytest.mark.parametrize(("field", "value"), [("input_tokens", -5), ("output_tokens", 1.5)])
def test_a_response_with_a_wrong_count_charges_nothing(field: str, value: Any) -> None:
    """A count that cannot be read is not added to the other one."""
    event, path = STREAM_FIELDS[field]

    with warnings.catch_warnings(), pytest.raises(ProviderError) as raised:
        quiet_serializer_warnings()
        streamed(set_in(event, path, value))

    assert raised.value.tokens == 0


def test_a_response_without_a_content_list_charges_the_tokens_it_reports() -> None:
    """A stream with no content blocks after a message_start whose content is not a list."""
    chunks = []
    for event, data in stream_events(MESSAGE):
        if event.startswith("content_block"):
            continue
        if event == "message_start":
            data["message"]["content"] = None
        chunks.append(encode_sse(event, data))

    with pytest.raises(ProviderError) as raised:
        complete(lambda request: sse(chunks))

    assert str(raised.value) == "the response has no content list"
    assert raised.value.tokens == 3 + 9


INPUT_AT_START = ("message_start", ["message", "usage", "input_tokens"])
OUTPUT_AT_DELTA = ("message_delta", ["usage", "output_tokens"])


@pytest.mark.parametrize(
    ("where", "sent", "counted"),
    [
        (INPUT_AT_START, True, 1),
        (INPUT_AT_START, False, 0),
        (INPUT_AT_START, "5", 5),
        (INPUT_AT_START, 5.0, 5),
        (OUTPUT_AT_DELTA, True, 1),
        (OUTPUT_AT_DELTA, "5", 5),
        (OUTPUT_AT_DELTA, 5.0, 5),
    ],
)
def test_the_sdk_turns_a_streamed_boolean_or_whole_number_into_a_count(
    where: tuple[str, list[str]], sent: Any, counted: int
) -> None:
    """Converted before the check, so the check sees a valid count and it is charged."""
    event, path = where

    response = streamed(set_in(event, path, sent))

    field = "input_tokens" if "input_tokens" in path else "output_tokens"
    assert getattr(response, field) == counted
    assert type(getattr(response, field)) is int


@pytest.mark.parametrize("where", [INPUT_AT_START, OUTPUT_AT_DELTA])
@pytest.mark.parametrize("sent", [1.5, "1.5"])
def test_a_streamed_count_with_a_fraction_reaches_the_check_and_is_refused(
    where: tuple[str, list[str]], sent: Any
) -> None:
    event, path = where

    # As in the worker: the SDK warns about a wrong type in the first event.
    with warnings.catch_warnings(), pytest.raises(ProviderError) as raised:
        quiet_serializer_warnings()
        streamed(set_in(event, path, sent))

    field = "input_tokens" if "input_tokens" in path else "output_tokens"
    assert str(raised.value) == (
        f"not what a message holds: the response's usage.{field} ({type(sent).__name__})"
    )


@pytest.mark.parametrize(("sent", "counted"), [(42, 42), (None, 3)])
def test_an_input_count_on_message_delta_replaces_the_one_from_message_start(
    sent: Any, counted: int
) -> None:
    """The stream starts with 3. A null on message_delta keeps it."""
    response = streamed(set_in("message_delta", ["usage", "input_tokens"], sent))

    assert response.input_tokens == counted
    assert response.output_tokens == 9


def test_a_tool_choice_is_sent_when_set() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return sse(STREAM)

    async def run() -> None:
        http_client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
        provider = AnthropicProvider(
            api_key="k", base_url="http://provider", http_client=http_client
        )
        try:
            await provider.complete(
                dataclasses.replace(REQUEST, tool_choice={"type": "none"}, tools=(TOOL,))
            )
        finally:
            await provider.aclose()

    asyncio.run(run())
    sent = json.loads(seen[0].content)
    assert sent["tool_choice"] == {"type": "none"}
    assert sent["tools"] == [TOOL]
