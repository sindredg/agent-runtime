"""Checks on an incoming Messages request, and the turn it asks for."""

import re
from typing import Any

# The roles a message may have. A `system` message is left out of the order checks.
ROLES = ("user", "assistant", "system")
# The names in `anthropic-beta` that let a message carry its own `output_config`:
# the documented one, and two older ones for the same feature. The coding
# agent's CLI 2.1.354 sends `per-turn-control-2026-07-01`.
MESSAGE_EFFORT = frozenset(
    {
        "mid-conversation-output-config-2026-07-01",
        "mid-conversation-effort-2026-08-01",
        "per-turn-control-2026-07-01",
    }
)
EFFORTS = ("low", "medium", "high", "xhigh", "max")


class RequestError(Exception):
    """The request is refused. `status` and `kind` follow the API's error table."""

    def __init__(self, status: int, kind: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.message = message


def _invalid(message: str) -> RequestError:
    return RequestError(400, "invalid_request_error", message)


def _blocks(message: dict[str, Any]) -> list[dict[str, Any]]:
    """A message's content as blocks. A plain string is one text block."""
    # A message with an `output_config` may leave it out: `_check_effort` says when.
    content = message.get("content", [] if "output_config" in message else None)
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list) and all(isinstance(block, dict) for block in content):
        return content
    raise _invalid("messages: content must be a string or a list of content blocks")


def _text_id(block: dict[str, Any], key: str) -> str:
    value = block.get(key)
    if not isinstance(value, str) or not value:
        raise _invalid(f"{block.get('type')}.{key}: must be a non-empty string")
    return value


def _check_effort(position: int, message: dict[str, Any], named: bool) -> None:
    """A message's own `output_config`: a known effort, on a system message, its feature named.

    Without an effort the message needs content: a string, even an empty one,
    or a block. Null counts as left out.
    """
    if not named or message["role"] != "system":
        raise _invalid(f"messages.{position}.output_config: Extra inputs are not permitted")
    config = message["output_config"]
    if config is None:
        config = {}
    if not isinstance(config, dict) or set(config) - {"effort"}:
        raise _invalid(f"messages.{position}.output_config: holds an effort only")
    effort = config.get("effort")
    if effort is None and not _blocks(message):
        raise _invalid(f"messages.{position}.output_config: no effort, and no content")
    if effort not in (None, *EFFORTS):
        raise _invalid(f"messages.{position}.output_config: not a known effort")


def _check_system(position: int, message: dict[str, Any]) -> None:
    """A system message holds text only: a string or a list of `text` blocks."""
    if any(block.get("type") != "text" for block in _blocks(message)):
        raise _invalid(f"messages.{position}: a system message holds text blocks only")


def check_features(messages: list[dict[str, Any]], betas: list[str]) -> None:
    """Refuse a message's `output_config` by the rules in the API's guide and its SDK.

    `betas` are the values of each `anthropic-beta` header. A message that holds
    one is refused when none of them names the feature.
    """
    named = not MESSAGE_EFFORT.isdisjoint(
        name.strip(" ") for value in betas for name in value.split(",")
    )
    for position, message in enumerate(messages):
        if "output_config" in message:
            _check_effort(position, message, named)


def check_request(body: Any, *, count_only: bool = False) -> list[dict[str, Any]]:
    """Refuse what the real API refuses outright. Returns the messages without system ones.

    Checked: the required fields, and that tool calls and results pair up.
    Every assistant `tool_use` is answered by exactly one `tool_result` in
    the next user message, and no `tool_result` is without its `tool_use`.
    A worker that loses or repeats a tool result fails here as it would
    against the real API.

    A message with the role `system` may stand anywhere in `messages`, as
    Claude Code sends one, and holds text only. The order and pairing checks
    run on the list without system messages. An error still names a
    message by its position in the request as sent.
    """
    if not isinstance(body, dict):
        raise _invalid("the request body must be a JSON object")
    if not isinstance(body.get("model"), str) or not body["model"]:
        raise _invalid("model: field required")
    # A token count asks for no output, so it needs no output limit.
    if not count_only or "max_tokens" in body:
        max_tokens = body.get("max_tokens")
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens < 1:
            raise _invalid("max_tokens: must be a positive integer")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise _invalid("messages: at least one message is required")
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ROLES:
            raise _invalid("messages: each message needs a role of user, assistant or system")
        _blocks(message)
    # (position as sent, message), without the system messages.
    turns: list[tuple[int, dict[str, Any]]] = []
    for position, message in enumerate(messages):
        if message["role"] == "system":
            _check_system(position, message)
        else:
            turns.append((position, message))
    if not turns or turns[0][1]["role"] != "user":
        raise _invalid("messages: first message must use the user role")
    if turns[-1][1]["role"] != "user":
        raise _invalid("messages: the conversation must end with a user message")

    previous_calls: set[str] = set()
    for position, message in turns:
        blocks = _blocks(message)
        if message["role"] == "assistant":
            calls = [_text_id(b, "id") for b in blocks if b.get("type") == "tool_use"]
            if len(set(calls)) != len(calls):
                raise _invalid(f"messages.{position}: tool_use ids must be unique")
            if previous_calls:
                # Two assistant messages in a row: the first one's tool
                # calls can no longer be answered.
                raise _invalid(
                    f"messages.{position}: tool_use ids were found without tool_result"
                    f" blocks immediately after: {', '.join(sorted(previous_calls))}"
                )
            previous_calls = set(calls)
            continue
        results = [_text_id(b, "tool_use_id") for b in blocks if b.get("type") == "tool_result"]
        if len(set(results)) != len(results):
            raise _invalid(f"messages.{position}: more than one tool_result for one tool_use id")
        unexpected = sorted(set(results) - previous_calls)
        if unexpected:
            raise _invalid(
                f"messages.{position}: unexpected tool_use_id in tool_result blocks:"
                f" {', '.join(unexpected)}. Each tool_result needs a tool_use in the"
                " previous message."
            )
        missing = sorted(previous_calls - set(results))
        if missing:
            raise _invalid(
                f"messages.{position}: tool_use ids were found without tool_result"
                f" blocks immediately after: {', '.join(missing)}"
            )
        previous_calls = set()
    return [message for _, message in turns]


def turn_index(messages: list[dict[str, Any]]) -> int:
    """Which turn the request asks for: the number of assistant messages it holds."""
    return sum(1 for message in messages if message["role"] == "assistant")


def turn_after_last_call(name: str, messages: list[dict[str, Any]]) -> int:
    """The turn after the last one whose tool call the fake issued for scenario `name`.

    The turn is read from the ids `messages.build_message` gives
    (`toolu_fake_<name>_<turn>_<block>`), as one more than the highest turn
    named. 0 when no such id is in an assistant message. Ids of another
    scenario and any other assistant content move nothing.
    """
    issued = re.compile(rf"toolu_fake_{re.escape(name)}_(\d{{2,}})_(\d{{2,}})")
    turns = [
        int(match[1])
        for message in messages
        if message["role"] == "assistant"
        for block in _blocks(message)
        if block.get("type") == "tool_use"
        and isinstance(block.get("id"), str)
        and (match := issued.fullmatch(block["id"]))
    ]
    return max(turns) + 1 if turns else 0
