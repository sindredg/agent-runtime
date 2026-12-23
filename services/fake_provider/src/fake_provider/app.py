"""The fake provider: scripted answers in the Anthropic Messages format.

`POST /v1/messages` picks a scenario by the request's `model` and a turn by
the number of assistant messages in the request, counted on from a summary's
marker. A scenario with `turn_from` `last_call` picks the turn after the last
tool call the fake issued for it instead. System messages inside `messages`
count for neither. A request with `tool_choice` `none` gets the scenario's summary
(`fake_provider.summary`). A request over the scenario's context window is
refused with 400, before any turn is picked. A request whose turn has more
cache tokens than the request's input estimate is refused with 400 too. It
answers as a stream of server-sent events when the request sets `stream`,
otherwise as one JSON message. The log keeps every Messages call. Looking up
a model or counting input tokens neither generates an answer nor enters the log.

`PUT /_fake/busy` makes it answer every request for one model, or for all,
with 429 `rate_limit_error` or 529 `overloaded_error` for a number of seconds,
the way the Claude API does when it is rate limited or overloaded.

`PUT /_fake/fault` makes a number of requests for one model fail in one named
way, from the next one or after some that it lets through (`fake_provider.faults`).
Each stays in the log with what it was answered.

A thinking block that a request sends back is checked as the API checks it
(`fake_provider.thinking`).
"""

import asyncio
import hashlib
import json
import os
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Body, FastAPI, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from allowed_hosts import AllowedHosts
from fake_provider import faults
from fake_provider.faults import SPEND_CAP_DETAILS, BrokenStream, Fault
from fake_provider.messages import build_message, encode_sse, estimate_tokens, stream_events
from fake_provider.requests import (
    RequestError,
    check_features,
    check_request,
    turn_after_last_call,
    turn_index,
)
from fake_provider.scenario import Scenario, load_scenarios
from fake_provider.summary import build_summary, place
from fake_provider.thinking import refused_block, sign, signatures

# The log keeps the newest entries and drops older ones. The cap is on the
# number of requests, not on their size.
REQUEST_LOG_SIZE = 10_000
# The longest busy window one call can set: one hour.
MAX_BUSY_SECONDS = 3600
# The names the stack and the tests reach it by. Any other Host is refused,
# so a web page that points its own name at 127.0.0.1 cannot use it.
HOSTS = ("fake-provider", "localhost", "127.0.0.1")
# The error type the Claude API sends with each busy status.
BUSY_ERRORS = {429: "rate_limit_error", 529: "overloaded_error"}
# The usage fields of an answer the log keeps, so a test can add up a job's
# tokens from the provider's side.
LOGGED_USAGE = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)
# Request headers the log keeps: those the coding agent's CLI sends (2.1.354),
# less its key. Any other, a credential among them, is left out.
LOGGED_HEADERS = frozenset(
    {
        "accept",
        "accept-encoding",
        "anthropic-beta",
        "anthropic-version",
        "connection",
        "content-length",
        "content-type",
        "host",
        "user-agent",
        "x-app",
        "x-claude-code-session-id",
    }
)
LOGGED_HEADER_PREFIX = "x-stainless-"


class Busy(BaseModel):
    """The body of `PUT /_fake/busy`."""

    model_config = ConfigDict(extra="forbid")

    seconds: float = Field(gt=0, le=MAX_BUSY_SECONDS, allow_inf_nan=False)
    status: Literal[429, 529] = 429
    # Sent as the `retry-after` header, in whole seconds. Left out, no header:
    # not every 429 of the Claude API carries one.
    retry_after: int | None = Field(default=None, ge=0, le=MAX_BUSY_SECONDS)
    # Only requests for this model are refused. Left out, every request is.
    model: str | None = None


def _json(content: Any, status: int = 200, headers: dict[str, str] | None = None) -> Response:
    """A JSON response that always encodes.

    json.dumps escapes everything outside ASCII, so text that is not valid
    Unicode, which a request can carry, does not break the answer.
    """
    return Response(
        content=json.dumps(content),
        status_code=status,
        media_type="application/json",
        headers=headers,
    )


def stream_parts(message: dict[str, Any], delay: float) -> Iterator[bytes | float]:
    """The encoded events of a streamed answer, with the wait as a number among them.

    The wait comes after `message_start` and before the first content block,
    so a client that is stopped during it has an answer that began and did
    not finish.
    """
    waited = delay <= 0
    for event, data in stream_events(message):
        if not waited and event == "content_block_start":
            waited = True
            yield delay
        yield encode_sse(event, data)


def default_scenarios() -> dict[str, Scenario]:
    """Scenarios from FAKE_SCENARIO_DIR if set, otherwise the ones in the package.

    A set directory that is not a directory, cannot be listed, or holds no
    scenario raises, so the fake does not start with nothing to answer.
    """
    directory = os.environ.get("FAKE_SCENARIO_DIR")
    if directory:
        # Listed first: a glob of a file or of a directory it cannot read
        # finds nothing and raises nothing.
        os.listdir(directory)
        found = load_scenarios(Path(directory))
        if not found:
            raise ValueError(f"FAKE_SCENARIO_DIR {directory} holds no scenario file")
        return found
    with resources.as_file(resources.files("fake_provider") / "scenarios") as packaged:
        return load_scenarios(packaged)


def create_app(
    scenarios: dict[str, Scenario] | None = None, clock: Callable[[], float] = time.monotonic
) -> FastAPI:
    """The app. `clock` times the busy window; tests pass their own."""
    # No schema, Swagger UI or ReDoc page: the pages load a script from a
    # CDN, and a script at this origin passes the Origin check.
    app = FastAPI(title="fake-provider", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(AllowedHosts, hosts=HOSTS)
    known = default_scenarios() if scenarios is None else scenarios
    log: deque[dict[str, Any]] = deque(maxlen=REQUEST_LOG_SIZE)
    counter = iter(range(1, 2**62))
    # The busy window: its settings, and when it ends on the monotonic clock.
    busy: list[tuple[Busy, float]] = []
    # The faults still to answer with, per model: the fault and how many requests are left,
    # those it lets through first among them.
    pending_faults: dict[str, tuple[Fault, int]] = {}
    # The thinking blocks a `stale_thinking` fault refused: session, model and signature of
    # each, as jobs with the same words hold blocks with the same signature. Requests that
    # name no session count as one. Kept until the fake signs such a block for another answer
    # there, or the faults are cleared, as a test does at its end.
    stale: set[tuple[str | None, str, str]] = set()

    def next_fault(model: Any, stale_thinking: bool = False) -> Fault | None:
        """The fault this request gets, counted off. None for a request without one.

        A `stale_thinking` fault is not taken here in place of an answer, but by the check
        on thinking blocks, which asks for it alone."""
        if not isinstance(model, str) or model not in pending_faults:
            return None
        fault, left = pending_faults[model]
        if (fault.kind == "stale_thinking") != stale_thinking:
            return None
        if left > 1:
            pending_faults[model] = (fault, left - 1)
        else:
            del pending_faults[model]
        return fault if left <= fault.count else None

    def refused_thinking(body: dict[str, Any], entry: dict[str, Any]) -> str | None:
        """The text of the 400 for the request's thinking blocks, or None.

        A request that holds such blocks and passes the check takes a `stale_thinking`
        fault: its blocks are stale from then on."""
        held = signatures(body)
        if not held:
            return None
        session, model = entry["session_id"], body["model"]
        text = refused_block(body, {sent for sent in held if (session, model, sent) in stale})
        if text is None and (fault := next_fault(model, stale_thinking=True)) is not None:
            entry["fault"] = fault.kind
            stale.update((session, model, sent) for sent in held)
            text = refused_block(body, held)
        return text

    def busy_now(body: Any) -> Busy | None:
        """The busy window this request falls into, or None."""
        if not busy:
            return None
        window, ends = busy[0]
        if clock() >= ends:
            busy.clear()
            return None
        model = body.get("model") if isinstance(body, dict) else None
        return window if window.model in (None, model) else None

    def error(
        status: int,
        kind: str,
        message: str,
        request_id: str,
        details: dict[str, str] | None = None,
    ) -> Response:
        detail: dict[str, Any] = {"type": kind, "message": message}
        if details is not None:
            detail["details"] = details
        return _json(
            {"type": "error", "error": detail, "request_id": request_id},
            status,
        )

    async def answer_fault(fault: Fault, entry: dict[str, Any], body: dict[str, Any]) -> Response:
        """The faulted answer. The log entry says what was answered before it is sent."""
        request_id, seq = entry["request_id"], entry["seq"]
        status, kind = fault.answered()
        entry.update(fault=fault.kind, status=status, error=kind, retry_after=fault.retry_after)
        headers = {"request-id": request_id}
        if fault.kind == "hold":
            assert fault.seconds is not None  # noqa: S101 - the validator requires it
            await asyncio.sleep(fault.seconds)
        if fault.kind in ("status", "hold", "spend_cap"):
            assert kind is not None  # noqa: S101 - these kinds all have an error type
            details = SPEND_CAP_DETAILS if fault.kind == "spend_cap" else None
            refused = error(status, kind, "the fake provider's fault", request_id, details)
            refused.headers.update(headers)
            if fault.retry_after is not None:
                refused.headers["retry-after"] = str(fault.retry_after)
            return refused
        if fault.kind == "not_a_stream":
            return Response(faults.NOT_A_STREAM, media_type="text/html", headers=headers)
        parts = faults.stream_parts(fault, body["model"], seq)

        async def events() -> AsyncIterator[bytes]:
            for part in parts:
                yield part
            if fault.kind == "broken_stream":
                raise BrokenStream

        return StreamingResponse(events(), media_type="text/event-stream", headers=headers)

    def check_headers(headers: Any) -> None:
        if "x-api-key" not in headers and "authorization" not in headers:
            raise RequestError(401, "authentication_error", "x-api-key header is required")
        if "anthropic-version" not in headers:
            raise RequestError(400, "invalid_request_error", "anthropic-version header is required")

    def lookup(name: str) -> Scenario:
        scenario = known.get(name)
        if scenario is None:
            raise RequestError(404, "not_found_error", f"model: {name}")
        return scenario

    def checked_input(
        body: Any, headers: Any, entry: dict[str, Any] | None = None
    ) -> tuple[Scenario, list[dict[str, Any]], int]:
        """Validate the prompt before counting tokens or picking a turn."""
        check_headers(headers)
        messages = check_request(body, count_only=entry is None)
        check_features(body["messages"], headers.getlist("anthropic-beta"))
        scenario = lookup(body["model"])
        prompt = {key: body.get(key) for key in ("system", "tools", "messages")}
        estimate = estimate_tokens(prompt)
        # A Messages call keeps the estimate even if refused after measurement.
        if entry is not None:
            entry["input_estimate"] = estimate
            if (text := refused_thinking(body, entry)) is not None:
                raise RequestError(400, "invalid_request_error", text)
        window = scenario.context_window
        if window is not None and estimate > window:
            # The fake's copy of the API's wording for a prompt over the window.
            raise RequestError(
                400,
                "invalid_request_error",
                f"prompt is too long: {estimate} tokens > {window} maximum",
            )
        return scenario, messages, estimate

    def answer(
        body: Any, headers: Any, entry: dict[str, Any]
    ) -> tuple[str, dict[str, Any], dict[str, Any], float]:
        """The scenario name, what to log, the message and the delay, or RequestError."""
        scenario, messages, estimate = checked_input(body, headers, entry)
        name = body["model"]
        summaries, start = place(messages)
        if scenario.turn_from == "last_call":
            # Such a scenario has no summary, so its ids carry the job-wide turn.
            turn = turn_after_last_call(name, messages)
        else:
            turn = start + turn_index(messages)
        if body.get("tool_choice") == {"type": "none"}:
            if scenario.summary is None:
                # So that a test cannot pass on a summary request it did not expect.
                raise RequestError(
                    400,
                    "invalid_request_error",
                    f"scenario {name} has no summary; the request sets tool_choice none",
                )
            number = summaries + 1
            message = build_summary(
                name,
                scenario.summary,
                number,
                turn,
                model=name,
                input_tokens=estimate,
                max_tokens=body["max_tokens"],
            )
            return name, {"turn": turn, "summary": number}, message, scenario.summary.delay_seconds
        if turn >= len(scenario.turns):
            raise RequestError(
                400,
                "invalid_request_error",
                f"scenario {name} has {len(scenario.turns)} turns;"
                f" the request asks for turn {turn + 1}",
            )
        cache = scenario.turns[turn].cache_tokens
        if cache > estimate:
            raise RequestError(
                400,
                "invalid_request_error",
                f"scenario {name} turn {turn + 1} reports {cache} cache tokens;"
                f" the request's input estimate is {estimate}",
            )
        message = build_message(
            name,
            scenario,
            turn,
            model=name,
            input_tokens=estimate,
            max_tokens=body["max_tokens"],
        )
        # A block signed again is a new one, so the fault no longer covers it. That is
        # decided here, also for an answer that its client does not wait for.
        signed = sign(body, message["content"])
        stale.difference_update((entry["session_id"], name, each) for each in signed)
        return name, {"turn": turn}, message, scenario.turns[turn].delay_seconds

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/models/{model}")
    async def get_model(model: str, request: Request) -> Response:
        try:
            check_headers(request.headers)
            lookup(model)
        except RequestError as refused:
            return error(refused.status, refused.kind, refused.message, "req_fake_model")
        return _json({"type": "model", "id": model})

    @app.post("/v1/messages/count_tokens")
    async def count_tokens(request: Request) -> Response:
        try:
            body = await request.json()
        except ValueError, RecursionError:
            body = None
        try:
            _, _, estimate = checked_input(body, request.headers)
        except RequestError as refused:
            return error(refused.status, refused.kind, refused.message, "req_fake_count")
        return _json({"input_tokens": estimate})

    @app.post("/v1/messages")
    async def create_message(request: Request) -> Response:
        """A scripted answer, a counted fault, or the busy window's error while one is set."""
        seq = next(counter)
        request_id = f"req_fake_{seq:08d}"
        raw = await request.body()
        try:
            body = json.loads(raw)
        # RecursionError: JSON nested deeper than the parser's limit.
        except ValueError, RecursionError:
            body = None
        metadata = body.get("metadata") if isinstance(body, dict) else None
        entry: dict[str, Any] = {
            "seq": seq,
            "request_id": request_id,
            "received_at": datetime.now(UTC).isoformat(),
            # The sender's address, so a test can tell which worker sent it.
            "client": request.client.host if request.client is not None else None,
            "user_id": metadata.get("user_id") if isinstance(metadata, dict) else None,
            "anthropic_version": request.headers.get("anthropic-version"),
            # The coding agent's CLI sends it on every request of a session.
            "session_id": request.headers.get("x-claude-code-session-id"),
            # What a client sent, by an allowlist, so a test can show what came through.
            "headers": {
                name: value
                for name, value in request.headers.items()
                if name in LOGGED_HEADERS or name.startswith(LOGGED_HEADER_PREFIX)
            },
            # Each field of its own: `headers` keeps the last of a repeated one.
            "betas": request.headers.getlist("anthropic-beta"),
            "tool_choice": body.get("tool_choice") if isinstance(body, dict) else None,
            "body": body,
            # The hash of the bytes received, so a test can show that a request
            # sent again is the same to the byte.
            "body_sha256": hashlib.sha256(raw).hexdigest(),
        }
        log.append(entry)
        # Before the busy window, so that a count of faults stays exact.
        if (fault := next_fault(body.get("model") if isinstance(body, dict) else None)) is not None:
            return await answer_fault(fault, entry, body)
        if (window := busy_now(body)) is not None:
            kind = BUSY_ERRORS[window.status]
            entry.update(status=window.status, error=kind, retry_after=window.retry_after)
            refused = error(window.status, kind, "the fake provider is busy", request_id)
            refused.headers["request-id"] = request_id
            if window.retry_after is not None:
                refused.headers["retry-after"] = str(window.retry_after)
            return refused
        try:
            name, place_of, message, delay = answer(body, request.headers, entry)
        except RequestError as refused:
            entry.update(status=refused.status, error=refused.message)
            return error(refused.status, refused.kind, refused.message, request_id)
        entry.update(
            status=200,
            scenario=name,
            **place_of,
            response_id=message["id"],
            usage={key: message["usage"][key] for key in LOGGED_USAGE},
        )

        if not body.get("stream"):
            await asyncio.sleep(delay)
            return _json(message, headers={"request-id": request_id})

        async def events() -> AsyncIterator[bytes]:
            for part in stream_parts(message, delay):
                if isinstance(part, bytes):
                    yield part
                else:
                    await asyncio.sleep(part)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"request-id": request_id, "cache-control": "no-cache"},
        )

    @app.get("/_fake/requests")
    async def read_requests(user_id: str | None = None) -> Response:
        """The request log, oldest first. `user_id` filters on `metadata.user_id`."""
        return _json([entry for entry in log if user_id is None or entry["user_id"] == user_id])

    @app.delete("/_fake/requests", status_code=204)
    async def clear_requests() -> None:
        log.clear()

    @app.put("/_fake/busy", status_code=204)
    async def set_busy(window: Annotated[Busy, Body()]) -> None:
        """Answer requests with the window's status from now for `seconds`. Replaces any window."""
        busy[:] = [(window, clock() + window.seconds)]

    @app.delete("/_fake/busy", status_code=204)
    async def clear_busy() -> None:
        busy.clear()

    @app.put("/_fake/fault", status_code=204)
    async def set_fault(fault: Annotated[Fault, Body()]) -> None:
        """Answer `count` requests for `model` with this fault, once it has let `after` of them
        through. Replaces the model's last fault. `FaultKind` says which requests leave a
        `stale_thinking` fault: these count for neither number."""
        pending_faults[fault.model] = (fault, fault.after + fault.count)

    @app.delete("/_fake/fault", status_code=204)
    async def clear_faults() -> None:
        pending_faults.clear()
        stale.clear()

    return app


app = create_app()
