"""The model endpoint of `claude_code` jobs: the worker's proxy to the provider (ADR 0048).

The coding agent's container reaches one TCP port on its worker (ADR 0049).
The worker serves `POST /v1/messages` there, and the runtime tools' routes
(`runtime.worker.runtime_tools`, ADR 0051). Each claim gets a token of its
own in the container's environment; the provider's key stays in the worker.

The container is untrusted. Each request is checked before anything goes
upstream: the token before the body, then the body's size, read time,
model, tools and content blocks. Its tokens are reserved before the call
(ADR 0010): the request's byte bound plus its `max_tokens`, against the
job's budget less what is spent, what is reserved by calls in flight, and
what calls without a recorded answer may have cost. A call that does not
fit is refused, and the claim ends with the job failed.

Every call is a fenced `model_request` step and a fenced `model_response`
step. The upstream call runs in a task the claim owns, so a client that
goes away does not lose the record. A 200 answer is held: the client gets
the status and a `ping` event every 10 s, and a whole answer's events only
once its step is committed. A broken answer closes the connection.
Any other status waits for upstream's own and
is passed on. Every call the proxy refuses itself logs one line with its
job, status and error type, and nothing of the request.
"""

import asyncio
import contextlib
import hashlib
import inspect
import json
import logging
import math
import multiprocessing
import re
import resource
import secrets
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator
from concurrent.futures import Executor, Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from ipaddress import IPv4Address
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, TypeIs
from urllib.parse import parse_qsl
from uuid import UUID

import httpx2
import uvicorn
from uvicorn.protocols.http.h11_impl import H11Protocol
from uvicorn.protocols.utils import get_remote_addr

from runtime.config import MODEL_PROXY_SHUTDOWN_SECONDS, ProviderConfig
from runtime.failpoints import Failpoints
from runtime.provider.messages import CLAUDE_API_URL, MAX_TOKEN_COUNT, NAME_LENGTH, SPEND_CAP
from runtime.store.errors import drop_values
from runtime.store.held import LeaseLost
from runtime.store.payload import InvalidPayload, check_json
from runtime.store.steps import Step, StepKind
from runtime.worker.budget import ALLOWANCE, BUDGET_FAILURE, max_tokens_within, over_budget
from runtime.worker.halt import HaltReason
from runtime.worker.held_job import HeldJob, JobFailed

if TYPE_CHECKING:
    from runtime.worker.runtime_tools import RuntimeTools, ToolClaim

log = logging.getLogger("runtime.worker")

ROUTE = "/v1/messages"
CLOSE_CONNECTION = "close_connection"
MIB = 1024 * 1024
# The largest request body, and the seconds it may take to arrive.
MAX_BODY = 32 * MIB
READ_SECONDS = 30.0
# The most commas a body may hold. A body of millions of tiny values takes
# a check process seconds, and holds one of its claim's two slots that long.
# A million commas stays far above a real request: the provider refuses any
# body near 32 MiB by its context window.
MAX_COMMAS = 1_000_000
# The keys a request body may hold; any other is refused. The coding agent's
# CLI 2.1.354 sends ten: model, messages, max_tokens, stream, system, tools,
# thinking, metadata, context_management and output_config.
BODY_KEYS = frozenset(
    {
        "model",
        "messages",
        "max_tokens",
        "stream",
        "system",
        "tools",
        "tool_choice",
        "thinking",
        "metadata",
        "context_management",
        "output_config",
        "temperature",
        "top_p",
        "top_k",
        "stop_sequences",
    }
)
# The context edits a request may ask for: those that clear old content.
EDIT_PREFIX = "clear_"
# The longest number literal read. A longer one is refused before it is
# converted: converting long literals costs time that grows faster than
# their length.
MAX_NUMBER_LENGTH = 100
# The deepest a request body may nest, in objects and arrays anywhere.
MAX_DEPTH = 32
# Processes that check request bodies, for all claims of the worker: a
# claim's IN_FLIGHT model calls and its runtime tool calls. At most
# CHECK_PROCESSES x CHECK_MEMORY, 3.5 GiB, of data at once.
CHECK_PROCESSES = 4
# The data of each check process, the whole process: its heap and private
# mappings, about 100 MiB of them idle. Its stack keeps its own limit. The
# widest valid body at MAX_BODY, U+007F (each sent upstream as a six-byte
# escape) with one four-byte character, needed 698 MiB in the worker image,
# so the limit is 28 percent over it; one of real shape, images and text,
# 296 MiB. One of many small nested values needs about 1.7 GiB: its check fails.
CHECK_MEMORY = 896 * MIB
# Calls of one claim at once. The coding agent makes one or two.
IN_FLIGHT = 2
# The largest answer read, and the largest error body passed on.
MAX_ANSWER = 64 * MIB
MAX_ERROR_BODY = 1 * MIB
# Seconds between two `ping` events while an answer is held.
PING_SECONDS = 10.0
PING = b'event: ping\ndata: {"type": "ping"}\n\n'
# Answers that were not 200 that end a claim: they cost no tokens, so the
# budget would never end a loop of them on the shared key.
REFUSAL_CAP = 100
REFUSAL_CAP_TEXT = f"the coding agent's calls were refused {REFUSAL_CAP} times"
# The calls of a claim after its budget refusal that pass the early checks and
# are still read, whatever the body check says. At most ENDING_READ calls the
# check passes are logged as `claim_ending`, with their digest and `max_tokens`
# (a call already past the early checks when the refusal came takes one): the
# evidence that no refused call is sent again with another `max_tokens`
# (tests/integration/test_claude_code_limits.py). Each later call gets the
# budget 400 before its body is read, counted, with no line.
ENDING_READ = 5
# The most tokens one image costs on any model the runtime can name: the
# high-resolution tier's 4,784 visual tokens (Claude 4.7 and later; the
# standard tier caps at 1,568). Source: "Resolution and token cost",
# https://platform.claude.com/docs/en/build-with-claude/vision (2026-12-06).
IMAGE_BOUND = 4784
# Content blocks a request may hold, in `system`, `messages` and inside a
# `tool_result`. An image only with its data in the request.
BLOCK_TYPES = frozenset(
    {"text", "tool_use", "tool_result", "thinking", "redacted_thinking", "image"}
)
# Seconds the end of a claim waits for its calls before it cancels them.
END_WAIT_SECONDS = 10.0
# The server's limits (`Connection`). A new connection is closed at once when
# its peer address has PEER_CONNECTIONS open or the server has CONNECTIONS,
# which also bounds the requests at once. A connection whose request headers
# are not complete HEADER_SECONDS after it opened, or after the first byte
# of its next request, is closed.
PEER_CONNECTIONS = 8
CONNECTIONS = 32
HEADER_SECONDS = 10.0
# Bytes taken from a connection in one turn of the worker's event loop. A body in chunks of
# one byte costs the most to parse, and nothing else of the worker runs meanwhile.
READ_SIZE = 16 * 1024
# The coding agent keeps a connection across tool steps, so an idle one
# stays open this long.
KEEP_ALIVE_SECONDS = 75
# The coding agent drops a stream it gets no byte of for this long.
STREAM_IDLE_MS = 30 * 60 * 1000
# How often the coding agent repeats a call that failed, 429 and 529 aside: its own default.
AGENT_RETRIES = 10
# Request headers passed upstream, besides the proxy's own `x-api-key`,
# `content-type` and `accept-encoding`. Any other is dropped.
FORWARDED_HEADERS = frozenset(
    {
        "accept",
        "user-agent",
        "anthropic-version",
        "x-app",
        "x-claude-code-session-id",
    }
)
FORWARDED_PREFIX = "x-stainless-"
# The filter of ADR 0062, with the feature names CLI 2.1.354 sent in recorded
# calls. Under the names of real models these held per-turn-control and a message
# with its own `output_config`, which the provider refuses without that name.
FORWARDED_BETAS = frozenset(
    {
        "claude-code-20250219",
        "interleaved-thinking-2025-05-14",
        "context-management-2025-06-27",
        "per-turn-control-2026-07-01",
        "mid-conversation-tool-changes-2026-07-01",
        "thinking-token-count-2026-05-13",
        "effort-2025-11-24",
        "thinking-display-updates-2026-08-18",
    }
)
# Logged once per claim when another name is dropped. Never the name itself:
# the container writes it, and it can hold anything the container knows.
DROPPED_BETA_LINE = "model feature not passed upstream"
# Response headers of an upstream error passed on to the client. Rate-limit
# headers describe the key's whole account and stay in the worker.
PASSED_HEADERS = frozenset({"retry-after", "x-should-retry", "request-id"})
# Upstream statuses about the request itself, and the one message of theirs
# that reaches the client: the coding agent acts on it. Any other gets a
# fixed text, as others may name the account's state.
REQUEST_ERRORS = frozenset({400, 413})
PASSED_MESSAGE = "prompt is too long"
# What a 400 says of a refused thinking block, in lower case, and the text for the
# client (ADR 0065): the coding agent then asks again without the earlier thinking.
REFUSED_THINKING = (
    "bound to a different conversation",
    "invalid `signature` in `thinking` block",
    ".thinking.signature: field required",
    "invalid `data` in `redacted_thinking` block",
    "blocks in the latest assistant message cannot be modified",
)
THINKING_MESSAGE = "capability_rejected: thinking_signature"
SESSION_HEADER = "x-claude-code-session-id"
# Transport errors that show the request never reached the provider: such a
# call costs nothing. After any other, the provider may have taken it.
UNSENT_ERRORS = (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout)
# Seconds to connect upstream and to send the body, and seconds without a byte
# of the answer, as in the official SDK. A provider that goes silent without
# closing would else hold the call until the job's deadline.
UPSTREAM_TIMEOUT = httpx2.Timeout(30.0, read=600.0)

# The refusals. Their text avoids the words the coding agent reads as a
# reason to retry with other values (max_tokens, context length, prompt is
# too long).
BUDGET_TEXT = "the job's token budget has no room for this call"
DEADLINE_TEXT = "the job is past its deadline"
CANCEL_TEXT = "the job was cancelled"
CHECK_NOT_STARTED = "the worker could not check the request body"


class Refused(Exception):
    """The proxy answers the request itself, with this status, error type and message.

    `counted` says whether it counts toward the claim's refusal cap.
    """

    def __init__(
        self,
        status: int,
        kind: str,
        message: str,
        *,
        counted: bool = True,
        headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.message = message
        self.counted = counted
        self.headers = headers


def _invalid(message: str) -> Refused:
    return Refused(400, "invalid_request_error", message)


class ProxyFailed(Exception):
    """A call of the claim raised: the claim ends with `error`."""

    def __init__(self, error: BaseException) -> None:
        super().__init__(str(error))
        self.error = error


class OverBudget(Exception):
    """A call of the claim was refused for the token budget: the job fails with `reason`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _is_count(value: Any) -> TypeIs[int]:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_TOKEN_COUNT


def _short(value: Any) -> str | None:
    """A provider- or client-written name, kept when it is short printable text."""
    if isinstance(value, str) and 0 < len(value) <= NAME_LENGTH and value.isprintable():
        return value
    return None


# The body: checked off the event loop


@dataclass(frozen=True, slots=True)
class Checked:
    """A request body that passed the checks, ready to send but for its `max_tokens`.

    `rest` is the JSON of the body without `max_tokens`, as it goes upstream.
    `rest_sha256` is its digest: a call sent again with only `max_tokens` changed has the same.
    """

    max_tokens: int
    bound: int
    rest: bytes
    thinking_budget: int | None
    rest_sha256: str


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            # The provider's parser may take the other value.
            raise ValueError(f"the key {key!r} appears twice")
        found[key] = value
    return found


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a JSON number")


def _literal(text: str) -> str:
    if len(text) > MAX_NUMBER_LENGTH:
        raise ValueError("a number literal is too long")
    return text


def _int(text: str) -> int:
    return int(_literal(text))


def _float(text: str) -> float:
    value = float(_literal(text))
    if not math.isfinite(value):
        raise ValueError("a number is out of range")
    return value


def _walk(body: dict[str, Any]) -> None:
    """Refuse a body that nests deeper than MAX_DEPTH, or holds text with no UTF-8
    form (a lone surrogate from a `\\ud800` escape). Walked without recursion."""
    stack: list[tuple[Any, int]] = [(body, 1)]
    while stack:
        value, depth = stack.pop()
        if depth > MAX_DEPTH and isinstance(value, dict | list):
            raise _invalid(f"the request body nests more than {MAX_DEPTH} deep")
        if isinstance(value, dict):
            stack.extend((key, depth) for key in value)
            stack.extend((item, depth + 1) for item in value.values())
        elif isinstance(value, list):
            stack.extend((item, depth + 1) for item in value)
        elif isinstance(value, str) and not value.isascii():
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise _invalid("the request body holds text the runtime cannot count") from None


def _images(blocks: Any, where: str) -> int:
    """Walk content blocks against the allowlist. Returns the tokens their images may
    cost beyond their bytes. Raises Refused."""
    if isinstance(blocks, str):
        return 0
    if not isinstance(blocks, list):
        raise _invalid(f"{where} is neither text nor a list of blocks")
    extra = 0
    for block in blocks:
        kind = block.get("type") if isinstance(block, dict) else None
        if not isinstance(kind, str) or kind not in BLOCK_TYPES:
            raise _invalid(f"{where} holds a block of a type the runtime does not pass on")
        assert isinstance(block, dict)  # noqa: S101 - checked above
        if kind == "image":
            source = block.get("source")
            data = source.get("data") if isinstance(source, dict) else None
            if not isinstance(source, dict) or source.get("type") != "base64":
                raise _invalid(f"{where} holds an image that is not in the request itself")
            if not isinstance(data, str):
                raise _invalid(f"{where} holds an image without its data")
            # An image costs at most IMAGE_BOUND tokens, and its bytes are
            # already in the byte count.
            extra += max(0, IMAGE_BOUND - len(data))
        elif kind == "tool_result" and "content" in block:
            extra += _images(block["content"], where)
    return extra


def check_body(raw: bytes, model: str) -> Checked:
    """Parse, check and bound one request body. Raises Refused.

    The synchronous work of a request, all of it: it runs in another process
    (`_check`), so a hostile body does not hold the worker's event loop.

    The bound (ADR 0010) is the length of the JSON sent upstream less
    `max_tokens`, plus one per `,` and `:` in it, each image at least
    IMAGE_BOUND, plus ALLOWANCE. Counted on the JSON, not its text, empty
    strings, lists and objects count too. It assumes the provider's rendering
    of the body adds at most one token per separator.
    """
    if raw.count(b",") > MAX_COMMAS:
        raise _invalid(f"the request body holds more than {MAX_COMMAS} commas")
    try:
        body = json.loads(
            raw,
            object_pairs_hook=_no_duplicates,
            parse_constant=_no_constant,
            parse_int=_int,
            parse_float=_float,
        )
    # UnicodeDecodeError is a ValueError. RecursionError: nesting past the parser's limit.
    except ValueError, RecursionError:
        raise _invalid("the request body is not JSON the runtime reads") from None
    if not isinstance(body, dict):
        raise _invalid("the request body is not a JSON object")
    _walk(body)
    for key in body:
        if key not in BODY_KEYS:
            name = _short(key) or "a key"
            raise _invalid(f"the request sets {name}, which the runtime does not pass on")
    if body.get("stream") is not True:
        raise _invalid("the request must set stream to true")
    if body.get("model") != model:
        raise _invalid("the request names a model other than the job's")
    wanted = body.get("max_tokens")
    if not _is_count(wanted) or wanted < 1:
        raise _invalid("the request's output limit is not a positive whole number")
    if "context_management" in body:
        _context_edits(body["context_management"])
    tools = body.get("tools", [])
    if not isinstance(tools, list):
        raise _invalid("the request's tools are not a list")
    for tool in tools:
        # A server tool would reach the network, or bill, outside the budget.
        if not isinstance(tool, dict) or tool.get("type", "custom") != "custom":
            raise _invalid("the request holds a tool the runtime does not pass on")
    messages = body.get("messages")
    if not isinstance(messages, list):
        raise _invalid("the request's messages are not a list")
    extra = _images(body["system"], "system") if "system" in body else 0
    for message in messages:
        if not isinstance(message, dict):
            raise _invalid("a message is not an object")
        extra += _images(message.get("content", ""), "a message")
    thinking = body.get("thinking")
    budget = thinking.get("budget_tokens") if isinstance(thinking, dict) else None
    rest = {key: value for key, value in body.items() if key != "max_tokens"}
    try:
        text = json.dumps(rest, separators=(",", ":"), allow_nan=False).encode("ascii")
    # ValueError: a number JSON cannot write; the parse refuses one already.
    except ValueError:
        raise _invalid("the request body holds a number the runtime cannot write") from None
    bound = len(text) + text.count(b",") + text.count(b":") + extra + ALLOWANCE
    thinking = budget if _is_count(budget) else None
    return Checked(wanted, bound, text, thinking, hashlib.sha256(text).hexdigest())


def _check(raw: bytes, model: str) -> Checked | tuple[str, str]:
    """check_body in a check process: the checked body, or why it was refused.

    Returns ("refused", message) for a refusal and ("failed", the error's
    type) for any other error, so that nothing but plain data comes back.
    """
    try:
        return check_body(raw, model)
    except Refused as refused:
        return ("refused", refused.message)
    except Exception as error:
        return ("failed", type(error).__name__)


def _ready() -> bool:
    return True


def _raised_here(done: Future[Any]) -> bool:
    """Whether a check's error was raised in the worker's own process.

    An error the check process sends back, or its end, arrives rebuilt and
    never raised: it has no traceback. One raised in the worker (pickling the
    body to send it, for one) has. Read when the future is set.
    """
    if done.cancelled():
        return False
    error = done.exception()
    return error is not None and error.__traceback__ is not None


def _limit_memory() -> None:
    """Hold a check process's data to CHECK_MEMORY: past it, an allocation fails.

    No core file either: a process that ends writes none of the body it held.
    """
    resource.setrlimit(resource.RLIMIT_DATA, (CHECK_MEMORY, CHECK_MEMORY))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def check_processes(processes: int = CHECK_PROCESSES) -> ProcessPoolExecutor:
    """The processes that check request bodies, each held to CHECK_MEMORY of data.

    Each runs one check and is replaced: a check that failed leaves no
    process with less room. The cost is a fork of the fork server per check,
    with this module already imported.

    Started by `forkserver`: a fork of the worker would copy its event loop,
    its threads and their locks in whatever state they are in. The server
    imports this module once, and each process is a fork of that server.
    The worker runs as a module, so its main module is not imported again.
    """
    context = multiprocessing.get_context("forkserver")
    context.set_forkserver_preload([__name__])
    return ProcessPoolExecutor(
        processes, mp_context=context, initializer=_limit_memory, max_tasks_per_child=1
    )


def _context_edits(management: Any) -> None:
    """Refuse context management other than edits that clear old content."""
    edits = management.get("edits", []) if isinstance(management, dict) else None
    if (
        not isinstance(management, dict)
        or set(management) - {"edits"}
        or not isinstance(edits, list)
        or not all(
            isinstance(edit, dict)
            and isinstance(edit.get("type"), str)
            and edit["type"].startswith(EDIT_PREFIX)
            for edit in edits
        )
    ):
        raise _invalid("the request asks for context management the runtime does not pass on")


def upstream_body(checked: Checked, max_tokens: int) -> bytes:
    """The bytes sent upstream: the checked body with `max_tokens` put back first."""
    return b'{"max_tokens":%d,' % max_tokens + checked.rest[1:]


# The answer: parsed off the event loop

USAGE_FIELDS = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "output_tokens",
)
# Usage fields the provider may leave out or send as null: read as 0.
_CACHE_FIELDS = frozenset({"cache_creation_input_tokens", "cache_read_input_tokens"})
_KEPT_BLOCKS = frozenset({"text", "tool_use", "thinking", "redacted_thinking"})
# Two line ends. The atomic group keeps the two bytes of a CRLF one of them.
_EVENT_END = re.compile(rb"(?>\r\n|\r|\n){2}")
_LINE_MARK = re.compile("(?:^|[\\r\\n])\\ufeff")


@dataclass
class Parsed:
    """What an answer's events say: usage, content, and whether the stream was whole."""

    usage: dict[str, int] | None = None
    content: list[dict[str, Any]] = field(default_factory=list)
    # Blocks of a type not kept, and events that were not JSON.
    unparsed: int = 0
    # A client reads a `message_stop`, and nothing that makes it raise.
    whole: bool = False
    # A `message_stop` arrived, after a `message_delta` with the output count.
    complete: bool = False
    stop_reason: str | None = None
    message_id: str | None = None
    model: str | None = None
    error_type: str | None = None

    @property
    def tokens(self) -> int | None:
        """The answer's tokens, or None when its usage is not known.

        The larger of the top-level counts and the sum over `iterations`: a
        call that ran more than one pass may report only its last at the top.
        """
        if self.usage is None or not self.complete:
            return None
        return max(sum(self.usage[name] for name in USAGE_FIELDS), self.usage.get("iterations", 0))


def _frames(data: bytes) -> Iterator[tuple[bytes, bool]]:
    """The bytes of each server-sent event, one at a time, and whether its end arrived."""
    start = 0
    for end in _EVENT_END.finditer(data):
        yield data[start : end.start()], True
        start = end.end()
    yield data[start:], False


def _is_text(raw: bytes) -> bool:
    """UTF-8 without a byte order mark at a line's start, which the SDKs read differently."""
    try:
        return _LINE_MARK.search(raw.decode()) is None
    except UnicodeDecodeError:
        return False


class _Event(NamedTuple):
    # Its JSON object, or None for data that is none.
    body: dict[str, Any] | None
    # The official SDKs raise on it, for Python or for JavaScript.
    raises: bool
    # A client reads it as the answer's `message_stop`.
    stops: bool


def _events(data: bytes) -> Iterator[_Event]:
    """Each server-sent event that has data or raises, as the official SDKs read it.

    They raise on an event named `error`, and on data that is not JSON under any
    name but `ping`. They skip an event without a name, data or its end. The SDK
    for Python also raises on a line that is not UTF-8. Stricter here: data has to
    be an object, no name may be empty, an error's type counts under any name, and
    a stop's only under its own.
    """
    for raw, ended in _frames(data):
        name: bytes | None = None
        lines = []
        for line in raw.splitlines():
            key, _, value = line.partition(b":")
            if key == b"event":
                name = value.removeprefix(b" ")
            elif key == b"data":
                lines.append(value.removeprefix(b" "))
        text = b"\n".join(lines)
        try:
            # As text: read as bytes, UTF-16 and a byte order mark would pass.
            found = json.loads(text.decode(), parse_constant=_no_constant)
        except ValueError, RecursionError:
            found = None
        body = found if isinstance(found, dict) else None
        kind = body.get("type") if body is not None else None
        read = ended and name is not None and name != b"ping"
        # An empty name can carry over to the next event, which then has one.
        failed = name in (b"error", b"") or (bool(text) and body is None)
        raises = not _is_text(raw) or (ended and kind == "error") or (read and failed)
        if lines or raises:
            stops = read and name == b"message_stop" and kind == "message_stop"
            yield _Event(body, raises, stops)


def _counts(raw: Any) -> dict[str, int] | None:
    """The four counts of a usage object, or None when one is not a plain count."""
    if not isinstance(raw, dict):
        return None
    usage: dict[str, int] = {}
    for name in USAGE_FIELDS:
        value = raw.get(name)
        if value is None and name in _CACHE_FIELDS:
            value = 0
        if not _is_count(value):
            return None
        usage[name] = value
    return usage


def _usage(raw: dict[str, Any]) -> dict[str, int] | None:
    """The answer's usage, with `iterations` as the sum over its passes when sent.

    An iteration whose counts cannot be read makes the usage unknown.
    """
    usage = _counts(raw)
    iterations = raw.get("iterations")
    if usage is None or iterations is None:
        return usage
    if not isinstance(iterations, list):
        return None
    total = 0
    for iteration in iterations:
        counts = _counts(iteration)
        if counts is None:
            return None
        total += sum(counts.values())
    usage["iterations"] = total
    return usage


def parse_stream(data: bytes) -> Parsed:
    """Read an answer's events as the provider sends them.

    Usage comes from `message_start` and the last `message_delta`: the
    delta's output count is the running total, and an input or cache count
    it carries replaces the one before. Each count is a plain int from 0 to
    MAX_TOKEN_COUNT, or the usage is not known.
    """
    parsed = Parsed()
    raw_usage: dict[str, Any] = {}
    # The answer's output count is in its last `message_delta` only.
    counted = False
    stopped = failed = False
    blocks: dict[int, dict[str, Any]] = {}
    partial: dict[int, list[str]] = {}
    for event, raises, stops in _events(data):
        failed = failed or raises
        stopped = stopped or stops
        if event is None:
            parsed.unparsed += 1
            continue
        kind = event.get("type")
        if kind == "message_start":
            message = event.get("message")
            if isinstance(message, dict):
                parsed.message_id = _short(message.get("id"))
                parsed.model = _short(message.get("model"))
                if isinstance(message.get("usage"), dict):
                    raw_usage = dict(message["usage"])
            counted = False
        elif kind == "content_block_start":
            index, block = event.get("index"), event.get("content_block")
            if not isinstance(index, int) or not isinstance(block, dict):
                parsed.unparsed += 1
            elif isinstance(block.get("type"), str) and block["type"] in _KEPT_BLOCKS:
                blocks[index] = dict(block)
                partial[index] = []
            else:
                parsed.unparsed += 1
        elif kind == "content_block_delta":
            _delta(blocks, partial, event)
        elif kind == "message_delta":
            delta = event.get("delta")
            if isinstance(delta, dict) and "stop_reason" in delta:
                parsed.stop_reason = _short(delta["stop_reason"])
            if isinstance(event.get("usage"), dict):
                # An input count the delta leaves null keeps the one read
                # before. A null output count makes the usage unknown: the
                # start's is not the answer's.
                raw_usage.update(
                    (name, value)
                    for name, value in event["usage"].items()
                    if value is not None or name == "output_tokens"
                )
                counted = counted or "output_tokens" in event["usage"]
        elif kind == "message_stop":
            parsed.complete = counted
        elif kind == "error":
            error = event.get("error")
            parsed.error_type = _short(error.get("type")) if isinstance(error, dict) else None
    parsed.whole = stopped and not failed
    for index, block in blocks.items():
        if block.get("type") == "tool_use" and partial[index]:
            text = "".join(partial[index])
            try:
                block["input"] = json.loads(text)
            except ValueError, RecursionError:
                block["input"] = None
                block["partial_json"] = text
    parsed.content = [blocks[index] for index in sorted(blocks)]
    parsed.usage = _usage(raw_usage)
    return parsed


def _delta(
    blocks: dict[int, dict[str, Any]], partial: dict[int, list[str]], event: dict[str, Any]
) -> None:
    index, delta = event.get("index"), event.get("delta")
    if not isinstance(index, int) or index not in blocks or not isinstance(delta, dict):
        return
    block = blocks[index]
    kind = delta.get("type")
    for name, key, into in (
        ("text_delta", "text", "text"),
        ("thinking_delta", "thinking", "thinking"),
        ("signature_delta", "signature", "signature"),
    ):
        if kind == name and isinstance(delta.get(key), str):
            block[into] = str(block.get(into) or "") + delta[key]
    if kind == "input_json_delta" and isinstance(delta.get("partial_json"), str):
        partial[index].append(delta["partial_json"])


def _parsed_and_stored(data: bytes) -> tuple[Parsed, bool]:
    """The parsed answer, and whether its content can be stored as it is."""
    parsed = parse_stream(data)
    try:
        check_json({"content": parsed.content})
    except InvalidPayload:
        return parsed, False
    return parsed, True


# The claims


def unanswered(steps: list[Step]) -> int:
    """The reservations of earlier claims' calls that have no `model_response`.

    Such a call may have been answered and billed with nothing recorded: a
    worker that died or lost its lease mid-call. Its reservation counts.
    """
    answered = {
        step.payload.get("request") for step in steps if step.kind is StepKind.MODEL_RESPONSE
    }
    total = 0
    for step in steps:
        if step.kind is not StepKind.MODEL_REQUEST or step.seq in answered:
            continue
        bound, sent = step.payload.get("input_bound"), step.payload.get("max_tokens")
        if _is_count(bound) and _is_count(sent):
            total += bound + sent
    return total


@dataclass(frozen=True, slots=True)
class Reply:
    """What the client gets, unless the answer is a held 200.

    For a held 200, `close` ends the connection with the response unfinished.
    Otherwise `body` holds the events, or None for the proxy's own refusal.
    """

    status: int
    headers: tuple[tuple[str, str], ...] = ()
    body: bytes | None = b""
    close: bool = False


@dataclass(eq=False)
class Call:
    """One request of a claim, from its token check to its end."""

    # Its claim, for the refusal's log line.
    claim: ClaimState
    number: int = 0
    # Tokens reserved for it: its bound plus the `max_tokens` sent.
    reservation: int = 0
    task: asyncio.Task[None] | None = None
    # Its body check, in a check process.
    check: asyncio.Future[Any] | None = None
    request_write: asyncio.Future[Step] | None = None
    response_write: asyncio.Future[Step] | None = None
    # Set in the step that sends it: from then on it may have reached the provider.
    at_provider: bool = False
    # Its `model_response` is committed.
    recorded: bool = False
    # Set once upstream answered 200 with an event stream: the client gets the status.
    opened: asyncio.Future[None] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )
    reply: asyncio.Future[Reply] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )
    finished: bool = False

    def answer(self, reply: Reply) -> None:
        if not self.reply.done():
            self.reply.set_result(reply)

    def refuse(self, refused: Refused) -> None:
        """Answer with `refused`, or, once a 200 was sent, end the stream with nothing released.

        Logged only when it is the call's answer.
        """
        if self.reply.done():
            return
        if self.opened.done():
            self.withhold()
        else:
            _log_refusal(self.claim, refused.status, refused.kind)
            self.answer(_refusal(refused))

    def withhold(self) -> None:
        """Once the 200 was sent: end the stream with an `api_error` event, nothing released.

        Logged as a refusal with status 200, only when it is the call's answer.
        """
        if self.reply.done():
            return
        _log_refusal(self.claim, 200, "api_error")
        self.answer(Reply(200, body=None))


# The line of each call the proxy refuses itself.
REFUSED_LINE = "model call refused"
# The line, once per claim, when its refusals stop being logged.
UNLOGGED_LINE = "refusals of the claim no longer logged"


def _log_refusal(state: ClaimState, status: int, kind: str) -> None:
    """One REFUSED_LINE per call the proxy refuses, within the claim's bound
    (`ClaimState.log_refusal`). Not for an unknown token, which has no job."""
    state.log_refusal(REFUSED_LINE, status, kind)


# Why a call was refused for the budget: it did not fit, or the claim was already ending.
BUDGET_REFUSAL = "budget"
ENDING_REFUSAL = "claim_ending"


def _log_budget_refusal(
    job_id: UUID, refusal: str, digest: str | None, max_tokens: int | None
) -> None:
    """One line per refused call. The digest of its body without `max_tokens` shows a call
    sent again, and the `max_tokens` it asked for whether that changed."""
    log.info(
        "model call refused for the token budget",
        extra={
            "job_id": job_id,
            "refusal": refusal,
            "body_sha256": digest,
            "max_tokens": max_tokens,
        },
    )


def _raise(error: BaseException | None) -> None:
    """Raise `error`, if there is one.

    An error holds the frames it passes, and one of them the call's body. No
    frame may name the error then: the body would stay until the cyclic
    collector runs.
    """
    try:
        if error is not None:
            raise error
    finally:
        del error


class ClaimState:
    """What the proxy keeps for one claim while its container runs."""

    def __init__(
        self, running: HeldJob, model: str, token: str, failpoints: Failpoints | None = None
    ) -> None:
        self.running = running
        self.model = model
        self.token = token
        # `after_model_request` fires in a call; the tool failpoints in a tool call.
        self.failpoints = failpoints or Failpoints()
        self.unanswered = unanswered(running.steps)
        # Tokens of this claim's calls that ended without a `model_response`.
        self.unrecorded = 0
        # The reservations of this claim's calls in flight.
        self.reserved = 0
        self.in_flight = 0
        self.refusals = 0
        # The refusal lines logged (`log_refusal`): the model calls' and the
        # runtime tools', and the line that says the rest are not.
        self.refusal_lines = 0
        # The `claim_ending` lines logged.
        self.ending_lines = 0
        # The calls read after the budget refusal.
        self.ending_read = 0
        # Whether DROPPED_BETA_LINE is logged.
        self.dropped_beta_logged = False
        self.calls = 0
        self.tasks: set[asyncio.Task[None]] = set()
        # The first error of a call's task: the run ends the claim with it.
        self.failed: asyncio.Future[BaseException] = asyncio.get_running_loop().create_future()
        # Set by the first budget refusal, before its 400 is sent, with the
        # job's error: the run ends the claim and fails the job.
        self.over_budget: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        # Set once a call has failed the claim, or the run closes it: no call starts.
        self.over = asyncio.Event()
        self._settled = asyncio.Event()
        # The runtime tools' part of the claim, on a proxy that serves them.
        self.tools: ToolClaim | None = None

    def used(self) -> int:
        """Tokens counted against the budget, besides the reservations in flight."""
        job, writer = self.running.job, self.running.writer
        return job.tokens_used + writer.tokens_added + self.unanswered + self.unrecorded

    def fail(self, error: BaseException) -> None:
        """End the claim with a call's error. The first one counts. It is kept without what
        its ended frames hold: the call's body, a step's payload."""
        drop_values(error)
        if not self.failed.done():
            self.failed.set_result(error)
            self.over.set()

    def failure(self) -> BaseException | None:
        return self.failed.result() if self.failed.done() else None

    async def append(
        self,
        kind: StepKind,
        payload: dict[str, Any],
        *,
        tokens: int = 0,
        admit: Callable[[], None] | None = None,
    ) -> Step:
        """Write a step of a call. A write that fails ends a claim that has not ended,
        here: the next write has its turn right after, and is asked for the claim then.
        """
        try:
            return await self.running.writer.append(kind, payload, tokens=tokens, admit=admit)
        except Refused:
            raise
        except Exception as error:
            if self.ended() is None:
                self.fail(error)
            raise

    def out_of_budget(
        self, reason: str, digest: str | None = None, max_tokens: int | None = None
    ) -> Refused:
        """The budget refusal. The claim ends, and the job fails with `reason`.

        Logged once, with the digest of the refused body and the `max_tokens`
        it asked for. Of the calls after it, the next ENDING_READ that pass the
        early checks are read and checked, whatever the body check says. At
        most ENDING_READ calls are logged as `claim_ending` (`ending`): a coding
        agent that sends the call again shows, and so does a changed
        `max_tokens`. Every later one is refused before its body is read, with
        no line.
        """
        if not self.over_budget.done():
            self.over_budget.set_result(reason)
        _log_budget_refusal(self.running.job.id, BUDGET_REFUSAL, digest, max_tokens)
        return _invalid(BUDGET_TEXT)

    def log_refusal(self, line: str, status: int, kind: str) -> None:
        """Log `line` for a call refused on either port: its job, the status and the error type.

        At most REFUSAL_CAP lines per claim, the model calls' and the runtime
        tools' together. The bound counts every refusal line, counted toward
        the cap or not, so on a long claim uncounted ones use it up too. The
        first refusal past it logs UNLOGGED_LINE with the job and the cap, no
        status, and any later one logs nothing: REFUSAL_CAP + 1 lines at most.
        Nothing of the request: no body, no header.
        """
        if self.refusal_lines > REFUSAL_CAP:
            return
        self.refusal_lines += 1
        job_id = self.running.job.id
        if self.refusal_lines > REFUSAL_CAP:
            log.info(UNLOGGED_LINE, extra={"job_id": job_id, "cap": REFUSAL_CAP})
            return
        log.info(line, extra={"job_id": job_id, "status": status, "error_type": kind})

    def log_dropped_beta(self) -> None:
        """Log, once per claim, that a feature name does not pass upstream.

        The provider can refuse a call that uses such a feature, and its text
        stays in the worker. This line is then a hint at the cause.
        """
        if not self.dropped_beta_logged:
            self.dropped_beta_logged = True
            log.warning(DROPPED_BETA_LINE, extra={"job_id": self.running.job.id})

    def ending(self, digest: str, max_tokens: int) -> None:
        """Log a call refused as the claim ends for the budget, while fewer than ENDING_READ are."""
        if self.ending_lines < ENDING_READ:
            self.ending_lines += 1
            _log_budget_refusal(self.running.job.id, ENDING_REFUSAL, digest, max_tokens)

    def budget_failure(self) -> str | None:
        """The job's error once a call was refused for the budget, else None."""
        return self.over_budget.result() if self.over_budget.done() else None

    def refused(self) -> None:
        """Count one answer that was not 200. The cap ends the claim."""
        self.refusals += 1
        if self.refusals >= REFUSAL_CAP:
            self.fail(JobFailed(REFUSAL_CAP_TEXT))

    def ended(self) -> Refused | None:
        """The refusal for a claim that cannot call the model any more, or None."""
        running = self.running
        if running.lease.lost or running.lease.remaining() <= 0:
            return Refused(401, "authentication_error", "the claim is over", counted=False)
        if running.halt.reason is not None:
            text = DEADLINE_TEXT if running.halt.reason is HaltReason.DEADLINE else CANCEL_TEXT
            return _invalid(text)
        if self.over_budget.done():
            # Refused for the budget: the claim is ending.
            return _invalid(BUDGET_TEXT)
        if self._stopping():
            return Refused(503, "api_error", "the worker is ending the claim", counted=False)
        return None

    def _stopping(self) -> bool:
        return self.running.stop.is_set() or self.over.is_set()

    def check(self) -> None:
        """Raise the refusal of a claim that has ended."""
        _raise(self.ended())

    def check_held(self) -> None:
        """`check`, except for a claim that is only ending for its budget: it still
        reads and checks its next calls (`out_of_budget`)."""
        if self._stopping() or str(self.ended()) != BUDGET_TEXT:
            self.check()

    def open(self) -> Call:
        self.in_flight += 1
        return Call(self)

    def reserve(self, call: Call, tokens: int) -> None:
        call.reservation = tokens
        self.reserved += tokens

    def release(self, call: Call) -> None:
        """Remove the call's reservation: counted by its `model_response`, or as unrecorded.
        A call that was not sent counts nothing."""
        if call.reservation:
            self.reserved -= call.reservation
            if call.at_provider and not call.recorded:
                self.unrecorded += call.reservation
            call.reservation = 0
        self._wake()

    def finish(self, call: Call) -> None:
        """The call's task ended: it no longer counts in flight, and its reservation goes."""
        if call.finished:
            return
        call.finished = True
        self.in_flight -= 1
        self.release(call)

    def drop(self, call: Call) -> None:
        """A call that ended before it had a task: it reserved nothing.

        A reservation is only taken with its task in one synchronous
        segment, and only the task removes it.
        """
        if not call.finished:
            call.finished = True
            self.in_flight -= 1

    def _wake(self) -> None:
        self._settled.set()
        self._settled = asyncio.Event()

    async def settled(self) -> None:
        """Return once a call settles or the claim ends."""
        await self._first_of(self._settled.wait, self.until_ended)

    async def until_ended(self) -> None:
        """Return once the claim is cut (`until_cut`), a call has failed it, or it closes."""
        await self._first_of(self.over.wait, self.until_cut)

    async def until_cut(self) -> None:
        """Return once the claim is halted, stopped or its lease is lost, or a watch for one
        of these fails: nothing would end a call in time any more. A call to the provider
        ends then. At the claim's other ends `close` gives it its time."""
        running = self.running
        await self._first_of(running.halt.wait, running.stop.wait, running.lease.wait_lost)

    async def _first_of(self, *waits: Callable[[], Awaitable[Any]]) -> None:
        """Return once one of `waits` is over, with the others ended."""

        async def watched(wait: Callable[[], Awaitable[Any]]) -> None:
            try:
                await wait()
            except Exception as error:
                # Nobody would see that end any more. Kept here, in the step that failed: a
                # caller that is cancelled in the same turn would lose it.
                self.fail(error)

        waiting = [asyncio.ensure_future(watched(wait)) for wait in waits]
        try:
            await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for each in waiting:
                each.cancel()
            await asyncio.gather(*waiting, return_exceptions=True)

    def spawn(self, work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.ensure_future(work)
        self.tasks.add(task)
        task.add_done_callback(self._done)
        return task

    def _done(self, task: asyncio.Task[None]) -> None:
        self.tasks.discard(task)
        if (error := _error_of(task)) is not None:
            self.fail(error)

    async def close(self, within: float = END_WAIT_SECONDS) -> None:
        """End the claim's calls: wait for them up to `within` seconds, then cancel the rest.

        A cancelled call records its reservation as its tokens, while the
        lease holds. No new call starts.
        """
        self.over.set()
        tasks = set(self.tasks)
        try:
            if tasks:
                _, pending = await asyncio.wait(tasks, timeout=within)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise


def _error_of(task: asyncio.Future[Any]) -> BaseException | None:
    """The error an ended task holds, or None: it succeeded, or it was cancelled.

    An error that is read is not reported by asyncio. A cancelled task lets go of
    its frames then, and with them of a body.
    """
    try:
        return task.exception()
    except asyncio.CancelledError:
        return None


def _wrapped[T](work: Future[T]) -> asyncio.Future[T]:
    """Work of a check process, for the event loop. Its error is read also once the
    claim's end has given the wait for it up."""
    wrapped = asyncio.wrap_future(work)
    wrapped.add_done_callback(_error_of)
    return wrapped


async def _settled(task: asyncio.Future[Any]) -> None:
    """Cancel `task` if it still runs, wait for its end, and read its error."""
    if not task.done():
        task.cancel()
    await _ended(task)


async def _ended(task: asyncio.Future[Any]) -> None:
    """Wait for the end of `task`, and read its error.

    A cancel of this wait does not cut it short, however often it comes: it is
    raised once the task has ended.
    """
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            cancelled = True
    _error_of(task)
    if cancelled:
        raise asyncio.CancelledError


async def watching[T](work: Callable[[], Coroutine[Any, Any, T]], state: ClaimState) -> T:
    """Await `work()` unless a call of the claim fails or is refused for the budget first:
    then cancel it, wait for its end, and raise ProxyFailed or OverBudget.

    A complete result is kept, also when a call ended the claim at the same
    moment. The work is made here: a watch closed before its start leaves
    none behind.
    """
    task = asyncio.ensure_future(work())
    try:
        ending: set[asyncio.Future[Any]] = {task, state.failed, state.over_budget}
        await asyncio.wait(ending, return_when=asyncio.FIRST_COMPLETED)
    finally:
        # The work removes its containers when cancelled.
        await _settled(task)
    if task.cancelled():
        if state.failed.done():
            raise ProxyFailed(state.failed.result())
        raise OverBudget(state.over_budget.result())
    return task.result()


def agent_env(token: str, address: IPv4Address, port: int, model: str) -> list[str]:
    """The container's proxy, token, retries, stream idle limit and model for side calls.

    The watchdog retries 429 and 529 until the job's deadline: such an answer costs no
    tokens. It would also raise the other retries from 10 to 300, and a broken answer can
    count its whole reservation, so their number is set. The fallback to a call without
    streaming is off: the proxy refuses that call.
    """
    return [
        f"ANTHROPIC_BASE_URL=http://{address}:{port}",
        f"ANTHROPIC_API_KEY={token}",
        f"CLAUDE_STREAM_IDLE_TIMEOUT_MS={STREAM_IDLE_MS}",
        "CLAUDE_CODE_RETRY_WATCHDOG=1",
        f"CLAUDE_CODE_MAX_RETRIES={AGENT_RETRIES}",
        "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK=1",
        # The coding agent's model for background work: the new name and the old one.
        f"ANTHROPIC_DEFAULT_HAIKU_MODEL={model}",
        f"ANTHROPIC_SMALL_FAST_MODEL={model}",
    ]


# ASGI

type Send = Callable[[dict[str, Any]], Awaitable[None]]
type Receive = Callable[[], Awaitable[dict[str, Any]]]


def _error_body(kind: str, message: str) -> bytes:
    return json.dumps({"type": "error", "error": {"type": kind, "message": message}}).encode()


def _stream_error(message: str) -> bytes:
    """An `error` event: the stream ends with no answer. The coding agent does not ask again."""
    data = json.dumps({"type": "error", "error": {"type": "api_error", "message": message}})
    return f"event: error\ndata: {data}\n\n".encode()


async def _send_reply(send: Send, reply: Reply) -> None:
    body = reply.body or b""
    headers = [(name.encode("latin-1"), value.encode("latin-1")) for name, value in reply.headers]
    if not any(name == b"content-type" for name, _ in headers):
        headers.append((b"content-type", b"application/json"))
    headers.append((b"content-length", str(len(body)).encode()))
    await send({"type": "http.response.start", "status": reply.status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def _refusal(refused: Refused) -> Reply:
    return Reply(refused.status, refused.headers, _error_body(refused.kind, refused.message))


class _Gone(Exception):
    """The client closed the connection."""


def _printable(value: str) -> bool:
    return all(" " <= char <= "~" or char == "\t" for char in value)


def _token(headers: dict[str, str]) -> str | None:
    if key := headers.get("x-api-key"):
        return key
    scheme, _, value = headers.get("authorization", "").partition(" ")
    return value if scheme.lower() == "bearer" and value else None


def _size(limit: int) -> str:
    return f"{limit // MIB} MiB" if limit % MIB == 0 else f"{limit // 1024} KiB"


def _over(digits: str, limit: int) -> bool:
    """True when the ASCII `digits` name a number over `limit`.

    A number with more digits than `limit`, leading zeros left out, is over
    it and is not converted: `int()` refuses more than 4300 digits.
    """
    significant = digits.lstrip("0")
    if len(significant) > len(str(limit)):
        return True
    return int(significant or "0") > limit


def _too_large(limit: int) -> Refused:
    return Refused(413, "request_too_large", f"the request body is over {_size(limit)}")


async def _read_body(receive: Receive, headers: dict[str, str], limit: int = MAX_BODY) -> bytes:
    """The request body, up to `limit` bytes, within READ_SECONDS. Raises Refused or _Gone.

    A `content-length` over the limit is refused before any byte is read.
    An error raised here holds this frame, and with it what was read. The frame
    may not name the error, nor the error lead back to the task: the body would
    stay until the cyclic collector runs.
    """
    length = headers.get("content-length", "")
    # isascii: `isdigit` alone is true of digits such as `²`, which `int()` refuses.
    if length.isascii() and length.isdigit() and _over(length, limit):
        raise _too_large(limit)
    body = bytearray()
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(READ_SECONDS):
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    raise _Gone
                body += message.get("body", b"")
                if len(body) > limit:
                    raise _too_large(limit)
                if not message.get("more_body", False):
                    return bytes(body)
    # Not from the timeout's error, which holds the task.
    raise Refused(408, "timeout_error", f"the request body took over {READ_SECONDS:g} s")


async def _while_held[T](state: ClaimState, work: Coroutine[Any, Any, T]) -> T:
    """The result of `work`, a call's wait that writes no step and calls nobody.

    Once the claim ends, `work` is cancelled and the claim's refusal is raised:
    the call is answered then, not when the work ends. What comes as the claim
    ends is dropped, so nothing is started with it. A claim that is only ending
    for its budget goes on (`ClaimState.check_held`). What already runs in a
    check process or a thread goes on there.
    """

    async def started() -> T:
        # Asked in the step that starts the work: the claim can end in the turn before it.
        state.check_held()
        return await work

    working = asyncio.ensure_future(started())
    ending = asyncio.ensure_future(state.until_ended())
    try:
        try:
            await asyncio.wait({working, ending}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for part in (working, ending):
                part.cancel()
            await asyncio.gather(working, ending, return_exceptions=True)
        state.check_held()
        if working.cancelled():
            raise Refused(503, "api_error", "the worker is ending the claim", counted=False)
        return working.result()
    finally:
        if inspect.getcoroutinestate(work) == inspect.CORO_CREATED:
            # Not started: the claim had ended, or the call was given up.
            work.close()
        # An error raised here holds this frame, which would hold the work's own
        # error or its result, and with it the body.
        del working


async def _until_gone(receive: Receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


class ModelProxy:
    """The worker's model endpoint for its `claude_code` claims, as an ASGI app.

    `provider` gives the upstream key and base URL. The key never leaves
    this object. `tools`, when given, serves the runtime tools' routes.
    """

    def __init__(
        self,
        provider: ProviderConfig,
        *,
        client: httpx2.AsyncClient | None = None,
        checks: Executor | None = None,
        ping_seconds: float = PING_SECONDS,
        tools: RuntimeTools | None = None,
    ) -> None:
        base = (provider.base_url or CLAUDE_API_URL).rstrip("/")
        self.url = base + ROUTE
        self._key = provider.api_key
        # No proxy or certificate settings from the environment: the
        # configuration alone decides where the key goes.
        self.client = client or httpx2.AsyncClient(
            timeout=UPSTREAM_TIMEOUT, follow_redirects=False, trust_env=False
        )
        # Given: shared, and shut down by its owner.
        self._own_checks = checks is None
        self.checks = checks or check_processes()
        self.ping_seconds = ping_seconds
        self.claims: dict[str, ClaimState] = {}
        self.tools = tools

    def register(
        self,
        running: HeldJob,
        model: str,
        *,
        workspace: Path | None = None,
        failpoints: Failpoints | None = None,
    ) -> ClaimState:
        """A claim's state under a new token. The token is never logged.

        `workspace` is the job's directory in the worker, for its tool calls.
        """
        token = secrets.token_urlsafe(32)
        state = ClaimState(running, model, token, failpoints)
        if self.tools is not None:
            if workspace is None:
                raise ValueError("a claim on a proxy with runtime tools needs its workspace")
            state.tools = self.tools.claim(state, workspace, state.failpoints)
        self.claims[token] = state
        return state

    def unregister(self, state: ClaimState) -> None:
        self.claims.pop(state.token, None)

    async def ready(self) -> None:
        """Start the fork server, which imports this module, before the first call.

        Each of these checks uses up a process; a call's check forks its own.
        """
        started = [self.checks.submit(_ready) for _ in range(CHECK_PROCESSES)]
        await asyncio.gather(*(asyncio.wrap_future(each) for each in started))

    async def aclose(self) -> None:
        await self.client.aclose()
        if self._own_checks:
            await asyncio.to_thread(self.checks.shutdown, cancel_futures=True)

    def server(self) -> Server:
        return Server(
            uvicorn.Config(
                self,
                interface="asgi3",
                http=Connection,
                ws="none",
                lifespan="off",
                # The worker's own JSON log; no line per request. A peer's
                # malformed request is not worth a warning line: errors only.
                log_config=None,
                log_level=logging.ERROR,
                access_log=False,
                proxy_headers=False,
                server_header=False,
                timeout_keep_alive=KEEP_ALIVE_SECONDS,
                timeout_graceful_shutdown=int(MODEL_PROXY_SHUTDOWN_SECONDS),
            )
        )

    async def __call__(self, scope: dict[str, Any], receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        tools = self.tools if self.tools is not None and self.tools.serves(scope["path"]) else None
        if tools is None and (scope["method"] != "POST" or scope["path"] != ROUTE):
            await _send_reply(send, Reply(404, (("content-type", "text/plain"),), b"not found"))
            return
        headers = {
            name.decode("latin-1").lower(): value.decode("latin-1")
            for name, value in scope["headers"]
        }
        # The token before the body: an unknown peer gets nothing read.
        state = self.claims.get(_token(headers) or "")
        if state is None:
            await _send_reply(send, _refusal(Refused(401, "authentication_error", "unknown key")))
            return
        if tools is not None:
            await tools.serve(state, scope, headers, receive, send, self.off_loop)
            return
        ended = state.ended()
        # The budget refusal, when the claim is ending for the budget.
        ending = ended if ended is not None and str(ended) == BUDGET_TEXT else None
        if ending is not None and state.ending_read >= ENDING_READ:
            # ENDING_READ calls read since the refusal: refused before the
            # body is read, with no line.
            state.refused()
            await _send_reply(send, _refusal(ending))
            return
        try:
            if ended is not None and ended.status == 401:
                raise ended
            if not all(_printable(value) for value in headers.values()):
                raise _invalid("a request header holds a byte outside printable ASCII")
            if state.in_flight >= IN_FLIGHT:
                raise Refused(
                    429,
                    "rate_limit_error",
                    "too many calls at once",
                    headers=(("retry-after", "1"),),
                )
        except Refused as refused:
            if refused.counted:
                state.refused()
            _log_refusal(state, refused.status, refused.kind)
            await _send_reply(send, _refusal(refused))
            return
        if ending is not None:
            # Counted before the body is read: a call the check refuses counts too.
            state.ending_read += 1
        call = state.open()
        try:
            try:
                raw = await _while_held(state, _read_body(receive, headers))
            except Refused as refused:
                if refused.counted:
                    state.refused()
                _log_refusal(state, refused.status, refused.kind)
                await _send_reply(send, _refusal(refused))
                return
            except _Gone:
                return
            query = scope.get("query_string", b"").decode("latin-1")
            answering = asyncio.ensure_future(self._answer(state, call, raw, headers, query, send))
            gone = asyncio.ensure_future(_until_gone(receive))
            try:
                await asyncio.wait({answering, gone}, return_when=asyncio.FIRST_COMPLETED)
                if not gone.done() and call.reply.done() and call.reply.result().close:
                    scope["state"][CLOSE_CONNECTION]()
                    await gone
            finally:
                # A client that went away stops only the relay. Its call's
                # task, once made, belongs to the claim and goes on.
                for part in (answering, gone):
                    part.cancel()
                await asyncio.gather(answering, gone, return_exceptions=True)
            if (error := _error_of(answering)) is not None:
                log.error(
                    "model call relay failed",
                    extra={"job_id": state.running.job.id, "error": repr(error)},
                )
        finally:
            if call.task is None:
                if call.check is not None and not call.check.done():
                    # The slot is held until the check has ended: a check not
                    # yet started is cancelled, a running one ends on its own.
                    call.check.add_done_callback(lambda _: state.drop(call))
                else:
                    state.drop(call)

    async def _answer(
        self,
        state: ClaimState,
        call: Call,
        raw: bytes,
        headers: dict[str, str],
        query: str,
        send: Send,
    ) -> None:
        try:
            checked = await _while_held(state, self._check(state, call, raw))
            await self._reserve(state, call, checked, headers, query)
        except Refused as refused:
            if refused.counted:
                state.refused()
            _log_refusal(state, refused.status, refused.kind)
            await _send_reply(send, _refusal(refused))
            return
        await self._relay(call, send)

    async def _check(self, state: ClaimState, call: Call, raw: bytes) -> Checked:
        """`check_body` in a check process. Raises Refused.

        Any error that comes back from the check process, or its end, is a
        counted 400. An error of the worker's own, while it starts the check
        or sends the body, is a 503, not counted: the coding agent may send
        the call again. The check goes on when the client goes away, and
        holds the call's slot.
        """
        result: Checked | tuple[str, str]
        pool = self.checks
        try:
            try:
                work = pool.submit(_check, raw, state.model)
            except BrokenProcessPool:
                pool = self._rebuilt(pool)
                work = pool.submit(_check, raw, state.model)
        except Exception as error:
            # The body may be queued in the pool before the error: it goes with
            # its pool, so that no check runs for it once the slot is free.
            self._rebuilt_or_logged(state, pool)
            raise self._not_checked(state, error) from None
        worker_error: list[bool] = []
        # Before the future is wrapped, so before anything here raises its error.
        work.add_done_callback(lambda done: worker_error.append(_raised_here(done)))
        call.check = _wrapped(work)
        try:
            result = await asyncio.shield(call.check)
        except asyncio.CancelledError:
            work.cancel()
            raise
        except BrokenProcessPool:
            # A check process died: the pool is made anew for the next call.
            result = ("failed", "BrokenProcessPool")
            self._rebuilt_or_logged(state, pool)
        except Exception as error:
            if any(worker_error):
                raise self._not_checked(state, error) from None
            # Raised in the check process outside `check_body`: out of memory
            # while sending the checked body back, for one.
            result = ("failed", type(error).__name__)
        finally:
            if call.check.done():
                # A failed check's error holds this frame, and so the body:
                # dropped at once, not when the cyclic collector runs.
                call.check = None
                del work
        if isinstance(result, Checked):
            return result
        outcome, text = result
        if outcome == "refused":
            raise _invalid(text)
        log.warning(
            "model call body check failed",
            extra={"job_id": state.running.job.id, "error_type": text},
        )
        raise _invalid("the request body could not be checked")

    def _not_checked(self, state: ClaimState, error: Exception) -> Refused:
        """The worker's own error before the body reached a check process: a 503."""
        log.error(
            "model call body check not started",
            extra={"job_id": state.running.job.id, "error_type": type(error).__name__},
        )
        return Refused(503, "api_error", CHECK_NOT_STARTED, counted=False)

    def _rebuilt_or_logged(self, state: ClaimState, broken: Executor) -> None:
        """A new pool in place of `broken`. A failure is the worker's, logged: the next
        call tries again."""
        try:
            self._rebuilt(broken)
        except Exception as error:
            log.error(
                "model call check processes not rebuilt",
                extra={"job_id": state.running.job.id, "error_type": type(error).__name__},
            )

    async def off_loop[T](self, work: Callable[..., T], *args: Any) -> T:
        """`work(*args)` in a check process, off the event loop. Raises BrokenProcessPool.

        A broken pool is made anew. A cancel cancels the work if it has not started.
        """
        pool = self.checks
        try:
            try:
                submitted = pool.submit(work, *args)
            except BrokenProcessPool:
                pool = self._rebuilt(pool)
                submitted = pool.submit(work, *args)
            try:
                return await asyncio.shield(_wrapped(submitted))
            except asyncio.CancelledError:
                submitted.cancel()
                raise
        except BrokenProcessPool:
            self._rebuilt(pool)
            raise

    def _rebuilt(self, broken: Executor) -> Executor:
        """A new pool in place of `broken`, once; a given pool is kept."""
        if self._own_checks and self.checks is broken:
            # Shut first: a body queued in it and not yet sent is cancelled.
            broken.shutdown(wait=False, cancel_futures=True)
            self.checks = check_processes()
        return self.checks

    async def _reserve(
        self,
        state: ClaimState,
        call: Call,
        checked: Checked,
        headers: dict[str, str],
        query: str,
    ) -> None:
        """Reserve the call's tokens and start its task. Raises Refused.

        A call that only does not fit beside others in flight waits until
        one settles. The check, the reservation and the task's start run
        with no `await` between them.
        """
        budget = state.running.job.token_budget
        while True:
            try:
                state.check()
            except Refused as refused:
                if str(refused) == BUDGET_TEXT:
                    # A call sent again after the refusal shows in the log.
                    state.ending(checked.rest_sha256, checked.max_tokens)
                raise
            used = state.used()
            others = state.reserved
            sent = max_tokens_within(budget, used + others, checked.bound, checked.max_tokens)
            # When `max_tokens` was lowered, its thinking budget must stay below it.
            thinking = (
                sent is not None
                and sent < checked.max_tokens
                and checked.thinking_budget is not None
                and checked.thinking_budget >= sent
            )
            if (sent is None or thinking) and others > 0:
                await state.settled()
                continue
            if sent is None:
                raise state.out_of_budget(
                    over_budget(used, budget, checked.bound),
                    checked.rest_sha256,
                    checked.max_tokens,
                )
            if thinking:
                raise state.out_of_budget(
                    f"{BUDGET_FAILURE}: {used} of {budget} tokens used, and its thinking"
                    f" budget of {checked.thinking_budget} is not below the {sent} output"
                    " tokens left",
                    checked.rest_sha256,
                    checked.max_tokens,
                )
            state.reserve(call, checked.bound + sent)
            state.calls += 1
            call.number = state.calls
            call.task = state.spawn(
                self._call(state, call, checked, sent, used, others, headers, query)
            )
            return

    async def _relay(self, call: Call, send: Send) -> None:
        """Pass the call's answer to the client: held, with pings, for a 200."""
        either: set[asyncio.Future[Any]] = {call.opened, call.reply}
        await asyncio.wait(either, return_when=asyncio.FIRST_COMPLETED)
        if not call.opened.done():
            await _send_reply(send, call.reply.result())
            return
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/event-stream"),
                    (b"cache-control", b"no-cache"),
                ],
            }
        )
        while not call.reply.done():
            done, _ = await asyncio.wait({call.reply}, timeout=self.ping_seconds)
            if not done:
                await send({"type": "http.response.body", "body": PING, "more_body": True})
        reply = call.reply.result()
        if reply.close:
            return
        body = reply.body
        if body is None:
            body = _stream_error("the answer could not be recorded")
        await send({"type": "http.response.body", "body": body, "more_body": False})

    # The call, in a task the claim owns

    async def _write(
        self, state: ClaimState, call: Call, kind: StepKind, payload: dict[str, Any], tokens: int
    ) -> Step:
        """A fenced step, written to its end even when the call is cancelled meanwhile.

        A `model_request` whose turn comes after the claim's end is not written:
        `Refused` is raised. A `model_response` releases the call's reservation in
        the same synchronous segment that adds its tokens.
        """
        admit = state.check if kind is StepKind.MODEL_REQUEST else None

        # Passed, not closed over: a kept error's frame still holds its function (`drop_values`).
        async def write(payload: dict[str, Any]) -> Step:
            step = await state.append(kind, payload, tokens=tokens, admit=admit)
            if kind is StepKind.MODEL_RESPONSE:
                call.recorded = True
                state.release(call)
            return step

        writing = asyncio.ensure_future(write(payload))
        if kind is StepKind.MODEL_REQUEST:
            call.request_write = writing
        else:
            call.response_write = writing
        return await asyncio.shield(writing)

    async def _call(
        self,
        state: ClaimState,
        call: Call,
        checked: Checked,
        sent: int,
        used: int,
        others: int,
        headers: dict[str, str],
        query: str,
    ) -> None:
        """The call's task: its steps and the upstream call. The relay waits on `call`.

        An error that ends the claim (a lost lease, the store out of reach, a
        write the store refused) is raised to the claim's run.
        """
        try:
            await self._calling(state, call, checked, sent, used, others, headers, query)
        except asyncio.CancelledError:
            cutting = asyncio.ensure_future(self._cut(state, call))
            try:
                # Also when the call is cancelled once more: a request that is still
                # being written gets its record.
                await _ended(cutting)
                cutting.result()
            finally:
                call.refuse(Refused(503, "api_error", "the worker ended the call", counted=False))
            raise
        except Refused as refused:
            # The task of a refused write keeps it: without its frames, and so no body.
            refused.__traceback__ = None
            if refused.counted:
                state.refused()
            call.refuse(refused)
        except LeaseLost:
            call.refuse(Refused(401, "authentication_error", "the claim is over", counted=False))
            raise
        except BaseException:
            call.refuse(Refused(503, "api_error", "the call could not be recorded", counted=False))
            raise
        finally:
            call.refuse(
                Refused(502, "api_error", "the call ended without an answer", counted=False)
            )
            state.finish(call)

    async def _calling(
        self,
        state: ClaimState,
        call: Call,
        checked: Checked,
        sent: int,
        used: int,
        others: int,
        headers: dict[str, str],
        query: str,
    ) -> None:
        data = upstream_body(checked, sent)
        digest = await _while_held(
            state, asyncio.to_thread(lambda: hashlib.sha256(data).hexdigest())
        )
        step = await self._write(
            state,
            call,
            StepKind.MODEL_REQUEST,
            {
                "request": call.number,
                "model": state.model,
                "max_tokens_asked": checked.max_tokens,
                "max_tokens": sent,
                "input_bound": checked.bound,
                "tokens_used": used,
                "reserved": others,
                "body_bytes": len(data),
                "body_sha256": digest,
                "session_id": _short(headers.get(SESSION_HEADER)),
            },
            0,
        )
        state.failpoints.hit("after_model_request", takeovers=state.running.job.takeovers)
        exchange = asyncio.ensure_future(
            self._exchange(state, call, step.seq, data, headers, query)
        )
        ending = asyncio.ensure_future(state.until_cut())
        try:
            await asyncio.wait({exchange, ending}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ending.cancel()
            try:
                await asyncio.gather(ending, return_exceptions=True)
            finally:
                # Also when the call is cancelled once more: its exchange never
                # outlives it, to record the same call again.
                await _settled(exchange)
        if exchange.cancelled():
            # Halted, stopped or lost while upstream: the call is cut.
            await self._cut(state, call)
            raise state.ended() or Refused(503, "api_error", "the call was cut", counted=False)
        if isinstance(_error_of(exchange), Refused) and not call.at_provider:
            # Written here and not in the exchange, which the claim's end cuts:
            # an error of this write ends the claim.
            await self._record_error(state, call, step.seq, None, "not_sent")
        _raise(_error_of(exchange))

    async def _cut(self, state: ClaimState, call: Call) -> None:
        """Record a call cut short: its reservation as its tokens, while the lease holds.

        One that was not sent counts none. A write already under way is waited
        for first. A write that cannot be made leaves the reservation as unrecorded.
        """
        for writing in (call.request_write, call.response_write):
            if writing is not None and not writing.done():
                await asyncio.wait({writing})
        request = call.request_write
        if request is None or request.cancelled() or request.exception() is not None:
            return
        if call.response_write is not None and not call.response_write.cancelled():
            call.response_write.exception()
        if call.recorded:
            return
        lease = state.running.lease
        if lease.lost or lease.remaining() <= 0:
            return
        seq = request.result().seq
        tokens = call.reservation
        payload = {"request": seq, "status": None, "cut": True, "tokens": tokens}
        try:
            if call.at_provider:
                await self._write(state, call, StepKind.MODEL_RESPONSE, payload, tokens)
            else:
                await self._record_error(state, call, seq, None, "not_sent")
        except Exception as error:
            # Counted as unrecorded in this claim if it was sent, and as unanswered in the next.
            log.warning(
                "cut model call not recorded",
                extra={"job_id": state.running.job.id, "error": repr(error)},
            )

    def _upstream_headers(self, state: ClaimState, headers: dict[str, str]) -> dict[str, str]:
        kept = {
            name: value
            for name, value in headers.items()
            if name in FORWARDED_HEADERS or name.startswith(FORWARDED_PREFIX)
        }
        names = [value.strip(" ") for value in headers.get("anthropic-beta", "").split(",")]
        betas = ",".join(name for name in names if name in FORWARDED_BETAS)
        if betas:
            kept["anthropic-beta"] = betas
        if any(name and name not in FORWARDED_BETAS for name in names):
            state.log_dropped_beta()
        kept.update(
            {
                "x-api-key": self._key,
                "content-type": "application/json",
                "accept-encoding": "identity",
            }
        )
        return kept

    async def _exchange(
        self,
        state: ClaimState,
        call: Call,
        request_seq: int,
        data: bytes,
        headers: dict[str, str],
        query: str,
    ) -> None:
        """Call upstream, record its answer, and hand the answer to the relay.

        The lease and the claim are asked for here, in the step that sends: an end that
        comes after the call's task went on is still seen.
        """
        params = {"beta": "true"} if ("beta", "true") in parse_qsl(query) else {}
        request = self.client.build_request(
            "POST",
            self.url,
            params=params,
            headers=self._upstream_headers(state, headers),
            content=data,
        )
        # Past the lease this call gets no record. Any other end is recorded by `_calling`.
        state.running.lease.check()
        state.check()
        call.at_provider = True
        response: httpx2.Response | None = None
        try:
            response = await self.client.send(request, stream=True)
        except httpx2.HTTPError as error:
            # Recorded below, once the error is gone: it holds the request, and an error of
            # the record would keep it as its context.
            failed, unsent = type(error).__name__, isinstance(error, UNSENT_ERRORS)
        if response is None:
            if unsent:
                await self._record_error(state, call, request_seq, None, failed)
            else:
                # The body may have reached the provider: the call counts its reservation.
                await self._record_cut(state, call, request_seq, failed)
            call.refuse(
                Refused(502, "api_error", "the provider could not be reached", counted=False)
            )
            return
        try:
            status = response.status_code
            if status != 200:
                # Kept until the response is closed below: a reader that is let go is closed by
                # a task of its own, which the call's end does not wait for.
                chunks = response.aiter_raw()
                body = await _read_capped(chunks, MAX_ERROR_BODY)
                kind = _error_type(body)
                await self._record_error(state, call, request_seq, status, kind)
                if 400 <= status < 500 and status != 429:
                    state.refused()
                # The provider's text stays in the worker, as it may name the
                # account, but for PASSED_MESSAGE.
                passed = {
                    name.lower(): value
                    for name, value in response.headers.items()
                    if name.lower() in PASSED_HEADERS
                }
                if status == 429 and _error_code(body) == SPEND_CAP:
                    # The agent does not see the code, and waits out any other 429.
                    passed["x-should-retry"] = "false"
                text = f"the provider refused the call (status {status})"
                message = _error_message(body) or ""
                told = message.lower()
                if status in REQUEST_ERRORS and told.startswith(PASSED_MESSAGE):
                    text = message
                elif status == 400 and any(known in told for known in REFUSED_THINKING):
                    text = THINKING_MESSAGE
                body = _error_body(_short(kind) or "api_error", text)
                head = (("content-type", "application/json"), *passed.items())
                call.answer(Reply(status, head, body))
                return
            content_type = response.headers.get("content-type", "")
            if content_type.split(";", 1)[0].strip().lower() != "text/event-stream":
                # The provider may have spent tokens on it: the reservation counts.
                await self._record_cut(state, call, request_seq, "not_an_event_stream", 200)
                call.refuse(
                    Refused(
                        502, "api_error", "the provider's answer is not a stream", counted=False
                    )
                )
                return
            call.opened.set_result(None)
            answer = bytearray()
            try:
                async for chunk in response.aiter_raw():
                    answer += chunk
                    if len(answer) > MAX_ANSWER:
                        # Not recorded: the reservation stays counted.
                        log.warning(
                            "model answer over its limit",
                            extra={"job_id": state.running.job.id, "request": request_seq},
                        )
                        # The 200 was sent when the stream began.
                        call.withhold()
                        return
            except httpx2.HTTPError:
                # Cut or silent. It may already have reached message_stop.
                pass
            data = bytes(answer)
            parsed, storable_content = await asyncio.to_thread(_parsed_and_stored, data)
            tokens = parsed.tokens
            payload: dict[str, Any] = {
                "request": request_seq,
                "status": 200,
                "id": parsed.message_id,
                "model": parsed.model,
                "stop_reason": parsed.stop_reason,
                "usage": parsed.usage,
                "tokens": call.reservation if tokens is None else tokens,
                "cut": tokens is None,
                "unparsed": parsed.unparsed,
            }
            if parsed.error_type is not None:
                payload["error_type"] = parsed.error_type
            if storable_content:
                payload["content"] = parsed.content
            else:
                payload["content_dropped"] = True
            if not parsed.whole:
                payload["withheld"] = True
            await self._write(state, call, StepKind.MODEL_RESPONSE, payload, payload["tokens"])
            extra = {
                "job_id": state.running.job.id,
                "request": request_seq,
                "tokens": payload["tokens"],
            }
            if parsed.whole:
                log.info("model call answered", extra=extra)
                call.answer(Reply(200, body=data))
                return
            # The closed connection asks for the same call again. A claim that ended while
            # the record was written, also in this turn, would refuse it.
            state.check()
            log.warning("model answer held back", extra=extra)
            call.answer(Reply(200, close=True))
        finally:
            await response.aclose()

    async def _record_cut(
        self, state: ClaimState, call: Call, request_seq: int, kind: str, status: int | None = None
    ) -> None:
        payload = {
            "request": request_seq,
            "status": status,
            "error_type": _short(kind),
            "cut": True,
            "tokens": call.reservation,
        }
        await self._write(state, call, StepKind.MODEL_RESPONSE, payload, call.reservation)
        log.info(
            "model call cut before its answer",
            extra={"job_id": state.running.job.id, "request": request_seq},
        )

    async def _record_error(
        self, state: ClaimState, call: Call, request_seq: int, status: int | None, kind: str | None
    ) -> None:
        payload = {
            "request": request_seq,
            "status": status,
            "error_type": _short(kind),
            "tokens": 0,
        }
        await self._write(state, call, StepKind.MODEL_RESPONSE, payload, 0)
        log.info(
            "model call refused upstream",
            extra={"job_id": state.running.job.id, "request": request_seq, "status": status},
        )


async def _read_capped(chunks: AsyncIterator[bytes], limit: int) -> bytes:
    body = bytearray()
    try:
        async for chunk in chunks:
            body += chunk
            if len(body) >= limit:
                break
    except httpx2.HTTPError:
        pass
    return bytes(body[:limit])


def _error(body: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(body)
    except ValueError, RecursionError:
        return {}
    error = parsed.get("error") if isinstance(parsed, dict) else None
    return error if isinstance(error, dict) else {}


def _error_message(body: bytes) -> str | None:
    message = _error(body).get("message")
    return message if isinstance(message, str) else None


def _error_type(body: bytes) -> str | None:
    return _error(body).get("type")


def _error_code(body: bytes) -> str | None:
    details = _error(body).get("details")
    return details.get("error_code") if isinstance(details, dict) else None


# The server


class Connection(H11Protocol):
    """uvicorn's HTTP/1.1 connection with a cap on open connections and a deadline
    for request headers.

    A new connection is closed at once, uncounted, when its peer address has
    PEER_CONNECTIONS open or the server has CONNECTIONS. The headers of the
    first request must be complete HEADER_SECONDS after the connection
    opened, and those of a later one HEADER_SECONDS after its first byte;
    an idle connection between requests has uvicorn's keep-alive limit. A
    response sent before its request's whole body arrived closes the connection.
    """

    closed_at_start = False
    deadline: asyncio.TimerHandle | None = None
    # The request in course when the deadline was set: a new one ends it.
    waiting: object = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        peer = get_remote_addr(transport)  # type: ignore[arg-type]
        host = peer[0] if peer else None
        peers = [getattr(other, "client", None) for other in self.connections]
        same = sum(1 for other in peers if other and other[0] == host)
        if len(self.connections) >= CONNECTIONS or same >= PEER_CONNECTIONS:
            self.closed_at_start = True
            transport.close()
            return
        transport.max_size = READ_SIZE  # type: ignore[attr-defined]
        super().connection_made(transport)  # type: ignore[arg-type]
        self.app_state = {**self.app_state, CLOSE_CONNECTION: transport.close}
        self._arm()

    def connection_lost(self, exc: Exception | None) -> None:
        if self.closed_at_start:
            return
        self._disarm()
        super().connection_lost(exc)

    def data_received(self, data: bytes) -> None:
        if self.closed_at_start:
            return
        # The first byte of a later request starts its deadline.
        if self.deadline is None and self.cycle is not None and self.cycle.response_complete:
            self._arm()
        super().data_received(data)
        if self.cycle is not self.waiting:
            self._disarm()

    def on_response_complete(self) -> None:
        if self.cycle.more_body and not self.transport.is_closing():
            self.transport.close()
        super().on_response_complete()

    def _arm(self) -> None:
        self.waiting = self.cycle
        self.deadline = self.loop.call_later(HEADER_SECONDS, self._late)

    def _disarm(self) -> None:
        if self.deadline is not None:
            self.deadline.cancel()
            self.deadline = None

    def _late(self) -> None:
        self.deadline = None
        if self.cycle is self.waiting and not self.transport.is_closing():
            self.transport.close()


class Server(uvicorn.Server):
    """uvicorn's server, without its signal handlers.

    uvicorn sets its own SIGTERM and SIGINT handlers while it serves. On a
    stop they would end the server at once, beside the worker's own stop, and
    raise the signal again when it ends. Only the worker ends this server.
    """

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def bind(address: IPv4Address, port: int) -> socket.socket:
    """The proxy's listening socket, on the worker's models address only. Raises OSError."""
    return socket.create_server((str(address), port))


async def start(server: Server, sock: socket.socket) -> asyncio.Task[None]:
    """Serve on `sock`. Returns the serving task once the server listens, logged with
    its address and port: the server itself logs errors only."""
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        if serving.done():
            serving.result()
            raise RuntimeError("the model proxy did not start")
        await asyncio.sleep(0.01)
    address, port = sock.getsockname()[:2]
    log.info("model proxy listening", extra={"address": address, "port": port})
    return serving


async def watch(serving: asyncio.Task[None], working: asyncio.Future[Any]) -> None:
    """Raise if the server ends while the worker still works: the worker ends with it."""
    await asyncio.wait({serving, working}, return_when=asyncio.FIRST_COMPLETED)
    if serving.done() and not working.done():
        error = None if serving.cancelled() else serving.exception()
        raise RuntimeError("the model proxy stopped serving") from error


async def shut(server: Server, serving: asyncio.Task[None]) -> None:
    """Stop serving: open connections get MODEL_PROXY_SHUTDOWN_SECONDS, then a cancel.

    Logged once the server has ended.
    """
    server.should_exit = True
    await asyncio.wait({serving}, timeout=MODEL_PROXY_SHUTDOWN_SECONDS + 1)
    serving.cancel()
    await asyncio.gather(serving, return_exceptions=True)
    log.info("model proxy stopped")
