"""create_issue: open an issue in an issue tracker.

The one tool here that changes something outside the runtime. It sends the
call's operation id with the issue and brings a check that looks the id up,
so a call that was interrupted is not repeated when the issue already exists.
The tracker is the fake tracker or Gitea (`runtime.tools.trackers`).

The run uses the same lookup when its request got no answer. The tracker may
have stored the issue by then, and a model that is told the call failed may
make it again: a new call, which no operation id connects to the first.

The request that opens the issue has one deadline, counted from before the
call's intent was written. Past it the request is given up and its
connection reset, so a worker that takes the job over knows how long to wait
before it asks the tracker (ADR 0025).
"""

import asyncio
import json
import logging
import re
import time
from collections.abc import Mapping

import httpx2

from runtime.config import TrackerConfig
from runtime.tools.base import CheckAnswer, CheckOutcome, Tool, ToolCall, ToolResult
from runtime.tools.trackers import (
    SINCE_MARGIN,
    Encoded,
    Issue,
    Network,
    Refused,
    TooLong,
    TooSlow,
    Tracker,
    tracker_for,
)

log = logging.getLogger("runtime.tools")

# Seconds for the request that opens an issue: connecting, sending and the
# answer. Counted from before the intent was written.
CREATE_WITHIN = 10.0
# Added for the worker that takes the job over. Its wait is counted on the
# database's clock, the deadline on this worker's: the two may differ in rate.
MARGIN = 2.0

# The characters an operation id may have here. A tracker finds the issue by
# the id, so an id with a space or a line break could match another call's.
_SENDABLE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,200}")
# The input's fields, all required and no other.
_FIELDS = frozenset({"title", "body"})
# Characters of the call's title that the result repeats. Past them it is cut.
TITLE_IN_RESULT = 256
# Bytes of the body as JSON, counted by `json_bytes`: the most the tool
# sends. A lookup page of 50 issues the tool opened then fits its bound
# (`trackers.MAX_ANSWER`), whichever way a tracker escapes a control character.
MAX_BODY = 64 * 1024
BODY_TEXT = (
    f"not sent: the body is over {MAX_BODY} bytes as JSON, "
    "each control character counted as 6; shorten it"
)
# Control characters that Python's encoder writes in 2 bytes, `\n` for one,
# and other encoders as `\u000a`, in 6.
_SHORT_ESCAPES = "\b\f\n\r\t"
# Logged for a lookup answer that is over its bound, late or compressed.
REFUSED_ANSWER_LINE = "tracker answer refused"


def json_bytes(text: str) -> int:
    """The bytes of `text` as a JSON string, without its quotes, at their most.

    UTF-8, with every control character at 6 bytes. `<`, `>`, `&`, U+2028 and
    U+2029, which some encoders escape too, count as Gitea 28.4.0 writes them,
    measured in the lab: as they are.
    """
    plain = len(json.dumps(text, ensure_ascii=False).encode("utf-8", "surrogatepass")) - 2
    return plain + 4 * sum(map(text.count, _SHORT_ESCAPES))


def _created(issue: Issue, title: str) -> ToolResult:
    """The result of a call whose issue exists.

    The number is the tracker's. The title is the call's own: whoever can
    edit the issue in the tracker would otherwise write into the model's
    conversation, through a result nobody is asked about. It is cut to
    TITLE_IN_RESULT characters, so the result stays short whatever was sent.
    """
    if len(title) > TITLE_IN_RESULT:
        title = f"{title[:TITLE_IN_RESULT]}..."
    return ToolResult(f"created issue {issue.number}: {title}")


def create_issue_tool(
    tracker: Tracker, *, transport: Network | None = None, create_within: float = CREATE_WITHIN
) -> Tool:
    """The tool, for `tracker`. `transport` replaces the network in tests."""

    def time_left(call: ToolCall) -> float:
        """Seconds the request may still take.

        The takeover's wait counts from the intent. A call that got to run
        late, behind a slow write of the intent or a busy thread pool, has
        that much less.
        """
        if call.started is None:
            return create_within
        return call.started + create_within - time.monotonic()

    async def send(title: str, body: str, operation_id: str, within: float) -> Issue:
        # One deadline for the whole request. Past it the request is
        # cancelled and its connection reset: what was not sent yet is dropped.
        async with asyncio.timeout(within), tracker.sender(transport) as http:
            return await tracker.create(http, title, body, operation_id)

    def shaped(call: ToolCall) -> tuple[str, str] | None:
        """The title and body, or None for input of another shape: nothing is sent for it.

        A field the schema does not declare is another shape. Sent without
        it, the call would open the issue of a call without it, under
        another key: a runtime tool call is keyed by its whole input.
        """
        if set(call.input) != _FIELDS:
            return None
        title, body = call.input["title"], call.input["body"]
        if not isinstance(title, str) or not title or not isinstance(body, str):
            return None
        return title, body

    def run(call: ToolCall) -> ToolResult:
        body = call.input.get("body")
        if isinstance(body, str) and json_bytes(body) > MAX_BODY:
            return ToolResult(BODY_TEXT, is_error=True)
        sent = shaped(call)
        if sent is None:
            return ToolResult(
                "input must have a non-empty string `title` and a string `body`, nothing else",
                True,
            )
        title, body = sent
        if not _SENDABLE_ID.fullmatch(call.operation_id):
            return ToolResult("the call's id has characters a tracker cannot match", True)
        left = time_left(call)
        if left <= 0:
            # Nothing is sent, so there is nothing to look up.
            return ToolResult(
                f"not sent: the call started too late to end within {create_within:g} s", True
            )
        try:
            # This runs in a thread of the worker, which has no event loop of its own.
            return _created(asyncio.run(send(title, body, call.operation_id, left)), title)
        except TimeoutError:
            # Given up at the deadline. The tracker may have stored the issue.
            return look_up(call, f"the tracker did not answer within {create_within:g} s")
        except Refused as error:
            if 400 <= error.status < 500:
                # The tracker refused the request: no issue.
                return ToolResult(str(error), is_error=True)
            # Any other answer, a server error above all, can come after
            # the issue was stored.
            return look_up(call, str(error))
        # The error's type only, in both: its text can hold what the tracker
        # answered, which would enter the model's conversation and the log.
        # OSError: the client lets a TLS error through as it is.
        except (httpx2.HTTPError, OSError) as error:
            return look_up(call, f"the tracker could not be reached: {type(error).__name__}")
        except (
            httpx2.InvalidURL,  # A redirect in the answer that the client cannot read.
            ValueError,  # TooLong, TooSlow, Encoded too: over its bound, late or compressed.
            LookupError,
            TypeError,
            ArithmeticError,
            RecursionError,
        ) as error:
            return look_up(call, f"the tracker's answer was not an issue: {type(error).__name__}")

    def look_up(call: ToolCall, failure: str) -> ToolResult:
        """After an answer that does not say whether the issue exists.

        The request may have arrived. Ask for the issue before telling the
        model that the call failed: told that, it may make a new call, which
        no operation id connects to this one.
        """
        found = check(call)
        if isinstance(found, ToolResult):
            return found
        # Not found is not a no either. The request may still arrive.
        return ToolResult(f"{failure}. The issue may exist all the same.", is_error=True)

    def check(call: ToolCall) -> CheckAnswer:
        """Ask the tracker for an issue with this call's operation id.

        Found: done, with the result the run would have returned. A clear
        answer without such an issue: not done. Anything else is unknown,
        and a person is asked.

        The request went after the intent, so the issue cannot be older:
        only issues since the intent, less SINCE_MARGIN, are asked for, by a
        tracker whose clock is in step with the database's. A call with no
        intent time asks for all.
        """
        if not _SENDABLE_ID.fullmatch(call.operation_id):
            # The run sent nothing for such an id, but say so only to a person.
            return CheckOutcome.UNKNOWN
        since = None if call.intent_at is None else call.intent_at - SINCE_MARGIN
        try:
            with tracker.client(transport) as http:
                found = tracker.find(http, call.operation_id, since, call.db_clock)
        except Exception as error:  # Any failure to ask is an unclear answer.
            if isinstance(error, TooLong | TooSlow | Encoded):
                # The type only: nothing of the answer, and no URL.
                log.warning(REFUSED_ANSWER_LINE, extra={"error_type": type(error).__name__})
            return CheckOutcome.UNKNOWN
        if found is None:
            return CheckOutcome.NOT_DONE
        # The operation id is this call's own, so the issue is this call's
        # whatever its body's size: a call sent before the body cap is found
        # too. Nothing is sent for input of another shape: a person is asked.
        sent = shaped(call)
        return CheckOutcome.UNKNOWN if sent is None else _created(found, sent[0])

    return Tool(
        name="create_issue",
        description="Open an issue in the issue tracker. Returns the number of the new issue.",
        input_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "One line that names the problem"},
                # The long job's windows count the request's bytes: keep this length.
                "body": {"type": "string", "description": "Evidence, at most 65,536 JSON bytes"},
            },
            "required": ["title", "body"],
            "additionalProperties": False,
        },
        run=run,
        # Running it twice opens two issues.
        idempotent=False,
        check=check,
        ends_within=create_within + MARGIN,
    )


def runtime_tools(env: Mapping[str, str]) -> list[Tool]:
    """The entry point of `create_issue` for `claude_code` jobs (`runtime.tools.registration`).

    The tracker of TRACKER_URL, as for the agent loop. Unset: no tool.
    """
    config = TrackerConfig.from_env(env)
    return [] if config is None else [create_issue_tool(tracker_for(config))]
