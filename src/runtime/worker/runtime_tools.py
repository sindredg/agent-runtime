"""The runtime tools of `claude_code` jobs, on the worker's model port (ADR 0051).

The container reaches one TCP port, its worker's (ADR 0049). Beside the
model calls, the worker serves two routes there, under the claim's token:

- `GET /v1/runtime/tools`: the tools, by name, description and input schema.
- `POST /v1/runtime/tools/<name>`: one call; the body is the tool's input.

A call is keyed by its content: the tool's name and its input. The same
content in one job is one operation, across claims. Its first run writes a
fenced `tool_intent`, runs the tool in a thread, and writes a fenced
`tool_result`; the answer goes out once that step is committed. A repeat of
a call that succeeded gets the stored result. A repeat of one that was
interrupted, or whose result was an error, waits until the call's bound has
passed since its intent, by the database clock (ADR 0025), then asks the
tool's check (ADR 0005). Nobody can approve a call of this kind: a check that
cannot tell answers with an error, and nothing is sent.

The container is untrusted. The token comes first, then the name, the
body's size and its parse. Calls of one claim at once, its answers from a
stored result, and the steps the route writes for one job, are capped. A
check that cannot tell counts as a refusal. Only a tool's result, or a
fixed text of the runtime's, reaches the container. Every call the route
refuses logs one line with its job, status and error type, and nothing of
the request.
"""

import asyncio
import dataclasses
import hashlib
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from concurrent.futures.process import BrokenProcessPool
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from runtime.failpoints import Failpoints
from runtime.store.clock import database_now, seconds_until
from runtime.store.held import LeaseLost
from runtime.store.payload import InvalidPayload, check_json
from runtime.store.steps import Step, StepKind
from runtime.tools.base import Tool, ToolCall, ToolResult
from runtime.tools.registration import TOOL_NAME
from runtime.worker.held_job import race, stored
from runtime.worker.model_proxy import (
    BUDGET_TEXT,
    ClaimState,
    Receive,
    Refused,
    Reply,
    Send,
    _error_of,
    _float,
    _Gone,
    _int,
    _invalid,
    _no_constant,
    _no_duplicates,
    _printable,
    _raise,
    _read_body,
    _refusal,
    _send_reply,
    _until_gone,
    _walk,
    _while_held,
)
from runtime.worker.recovery import Ask, Decision, Recovered, decide
from runtime.worker.tool_calls import bound, usable, wait_out

log = logging.getLogger("runtime.worker")

ROUTE = "/v1/runtime/tools"
# The largest input, in bytes. The time it may take to arrive is the model
# route's READ_SECONDS.
MAX_INPUT = 64 * 1024
# Tool calls of one claim at once. Its model calls have slots of their own.
TOOL_SLOTS = 2
# The most calls of one job that write to its log: each `tool_intent`, and
# each `tool_result` from a check. Counted from the log, once each.
WRITE_CAP = 100
# The most calls of one claim answered from a stored result: one count for
# the claim, whatever the call. Each costs the worker a parse and a hash, and
# writes nothing that would count it.
REPLAY_CAP = 100

# The texts of the runtime's own that reach the container.
UNKNOWN_TEXT = "the check could not tell whether the call happened; nothing was sent"
FAILED_TEXT = "the tool failed"
CAP_TEXT = "this job made the most runtime tool calls allowed"
REPLAY_TEXT = (
    "this call succeeded earlier, and this run has answered repeated calls the most times allowed"
)

# The log lines a test counts.
REFUSED_LINE = "runtime tool call refused"
CHECKED_LINE = "runtime tool call checked"
ANSWERED_LINE = "runtime tool call answered"


def call_key(name: str, value: dict[str, Any]) -> str:
    """The call's key: the SHA-256 of its name and input as canonical JSON.

    Sorted keys, no spaces, UTF-8. `1` and `1.0` are different content.
    """
    text = json.dumps([name, value], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def operation_id(job_id: object, name: str, value: dict[str, Any]) -> str:
    """The operation id of a runtime tool call: the job's id and the start of its key."""
    return f"{job_id}:{call_key(name, value)[:32]}"


def parse_input(raw: bytes) -> dict[str, Any]:
    """The input of a call, parsed as a model call's body is. Raises Refused (400).

    No key twice, no NaN or infinity, no number literal over 100 characters,
    a JSON object no deeper than the model route allows, and nothing a step
    cannot hold.
    """
    try:
        value = json.loads(
            raw,
            object_pairs_hook=_no_duplicates,
            parse_constant=_no_constant,
            parse_int=_int,
            parse_float=_float,
        )
    # UnicodeDecodeError is a ValueError. RecursionError: nesting past the parser's limit.
    except ValueError, RecursionError:
        raise _invalid("the input is not JSON the runtime reads") from None
    if not isinstance(value, dict):
        raise _invalid("the input is not a JSON object")
    _walk(value)
    try:
        check_json(value)
    except InvalidPayload:
        raise _invalid("the input holds a value the runtime cannot store") from None
    return value


def checked_input(raw: bytes) -> tuple[str, Any]:
    """parse_input in a check process: ("ok", the input) or ("refused", why).

    Only plain data comes back. Any other error is ("failed", its type).
    """
    try:
        return ("ok", parse_input(raw))
    except Refused as refused:
        return ("refused", refused.message)
    except Exception as error:
        return ("failed", type(error).__name__)


# Runs a function in the proxy's check processes: ModelProxy.off_loop.
OffLoop = Callable[..., Awaitable[Any]]


def _ending(state: ClaimState) -> Refused | None:
    """The refusal for a claim that starts no tool call, or None.

    As for a model call, except that a claim refused for its budget gets 503, not
    counted: it is being torn down.
    """
    if state.over_budget.done():
        return Refused(503, "api_error", "the worker is ending the claim", counted=False)
    return state.ended()


def _answer(result: ToolResult) -> Reply:
    body = json.dumps({"content": result.content, "is_error": result.is_error})
    return Reply(200, (("content-type", "application/json"),), body.encode("ascii"))


def _log_refusal(state: ClaimState, status: int, kind: str) -> None:
    """One line per call the route refuses: its job, the status and the error type.

    Within the claim's bound on refusal lines, shared with its model calls
    (`ClaimState.log_refusal`).
    """
    state.log_refusal(REFUSED_LINE, status, kind)


def _counted(step: Step) -> bool:
    """Whether a step of the log counts toward WRITE_CAP."""
    if step.kind is StepKind.TOOL_INTENT:
        return True
    return step.kind is StepKind.TOOL_RESULT and step.payload.get("recovered") is True


class Capped(Exception):
    """A cap is reached: the call gets `text` as an error result, and no step."""

    def __init__(self, text: str, kind: str) -> None:
        super().__init__(text)
        self.text = text
        # The error type of the refusal's log line.
        self.kind = kind


@dataclass
class Entry:
    """An operation in the log: its latest intent, and that intent's result."""

    intent: Step
    result: Step | None = None


@dataclass
class _Lock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


class ToolClaim:
    """What the route keeps for one claim: the log's operations, the count, the slots."""

    def __init__(self, state: ClaimState, workspace: Path, failpoints: Failpoints) -> None:
        self.state = state
        self.workspace = workspace
        self.failpoints = failpoints
        # operation id -> its latest intent and result. From the log as it was
        # read at the claim's start, then each step this claim writes.
        self.index: dict[str, Entry] = {}
        # The steps of the job that count toward WRITE_CAP, this claim's included.
        self.writes = sum(map(_counted, state.running.steps))
        # This claim's answers from a stored result, toward REPLAY_CAP.
        self.replays = 0
        self.in_flight = 0
        self._locks: dict[str, _Lock] = {}
        for step in state.running.steps:
            self._apply(step)

    def _apply(self, step: Step) -> None:
        operation = step.payload.get("operation_id")
        if step.kind is StepKind.TOOL_INTENT:
            if isinstance(operation, str):
                self.index[operation] = Entry(step)
        elif step.kind is StepKind.TOOL_RESULT and isinstance(operation, str):
            entry = self.index.get(operation)
            if entry is not None:
                entry.result = step

    def take(self) -> None:
        """Count one write toward WRITE_CAP, before it is made. Raises Capped.

        Taken before any wait: two calls at once cannot both pass the cap.
        """
        if self.writes >= WRITE_CAP:
            raise Capped(CAP_TEXT, "intent_cap")
        self.writes += 1

    def replay(self) -> None:
        """Count one answer from a stored result. Raises Capped past REPLAY_CAP."""
        if self.replays >= REPLAY_CAP:
            raise Capped(REPLAY_TEXT, "replay_cap")
        self.replays += 1

    def admit(self) -> None:
        """Raise the refusal of a claim that starts no tool call (`_ending`)."""
        _raise(_ending(self.state))

    @asynccontextmanager
    async def one_at_a_time(self, key: str) -> AsyncIterator[None]:
        """Hold the lock of `key`. Its entry goes once no call holds or waits for it."""
        held = self._locks.setdefault(key, _Lock())
        held.users += 1
        try:
            async with held.lock:
                yield
        finally:
            held.users -= 1
            if held.users == 0:
                del self._locks[key]

    async def write(self, kind: StepKind, payload: dict[str, Any]) -> Step:
        """A fenced step, written to its end even when the call is cancelled meanwhile.

        An intent whose turn comes after the claim's end is not written: `Refused` is raised.
        """
        admit = self.admit if kind is StepKind.TOOL_INTENT else None

        # Passed, not closed over: a kept error's frame still holds its function (`drop_values`).
        async def append(payload: dict[str, Any]) -> Step:
            step = await self.state.append(kind, payload, admit=admit)
            self._apply(step)
            return step

        writing = asyncio.ensure_future(append(payload))
        # Read, so a failure after a cancel is not reported as never retrieved.
        writing.add_done_callback(_error_of)
        return await asyncio.shield(writing)


@dataclass(eq=False)
class _Call:
    name: str
    input: dict[str, Any]
    operation_id: str
    reply: asyncio.Future[Reply] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )

    def answer(self, reply: Reply) -> None:
        if not self.reply.done():
            self.reply.set_result(reply)


class RuntimeTools:
    """The route's tools, by name, for every claim of the worker."""

    def __init__(self, tools: Iterable[Tool] = ()) -> None:
        self.tools = {tool.name: tool for tool in tools}
        listing = [tool.definition() for tool in self.tools.values()]
        self.listing = json.dumps(listing).encode("ascii")

    @staticmethod
    def serves(path: str) -> bool:
        return path == ROUTE or path.startswith(ROUTE + "/")

    def claim(self, state: ClaimState, workspace: Path, failpoints: Failpoints) -> ToolClaim:
        return ToolClaim(state, workspace, failpoints)

    def _refuse(self, state: ClaimState, refused: Refused) -> Reply:
        if str(refused) == BUDGET_TEXT:
            # A model call's refusal, from a wait that a later end of the claim cut.
            refused = _ending(state) or refused
        if refused.counted:
            state.refused()
        _log_refusal(state, refused.status, refused.kind)
        return _refusal(refused)

    async def serve(
        self,
        state: ClaimState,
        scope: dict[str, Any],
        headers: dict[str, str],
        receive: Receive,
        send: Send,
        off_loop: OffLoop,
    ) -> None:
        """One request on the route, for the claim of its token."""
        claim = state.tools
        method, path = scope["method"], scope["path"]
        try:
            if claim is None:
                raise Refused(404, "not_found_error", "no runtime tools here")
            claim.admit()
            if not all(_printable(value) for value in headers.values()):
                raise _invalid("a request header holds a byte outside printable ASCII")
            if path == ROUTE:
                if method != "GET":
                    raise Refused(405, "invalid_request_error", "the list takes GET")
                await _send_reply(
                    send, Reply(200, (("content-type", "application/json"),), self.listing)
                )
                return
            name = path.removeprefix(ROUTE + "/")
            # Matched before the lookup: no other text names a tool.
            if not TOOL_NAME.fullmatch(name) or name not in self.tools:
                raise Refused(404, "not_found_error", "no such tool")
            if method != "POST":
                raise Refused(405, "invalid_request_error", "a call takes POST")
            if claim.in_flight >= TOOL_SLOTS:
                raise Refused(
                    429,
                    "rate_limit_error",
                    "too many tool calls at once",
                    headers=(("retry-after", "1"),),
                )
        except Refused as refused:
            await _send_reply(send, self._refuse(state, refused))
            return
        assert claim is not None  # noqa: S101 - refused above
        claim.in_flight += 1
        task: asyncio.Task[None] | None = None
        try:
            try:
                raw = await _while_held(state, _read_body(receive, headers, MAX_INPUT))
                # Off the event loop, as a model call's body: within this call's slot.
                value = await _while_held(state, _parsed(state, off_loop, raw))
            except Refused as refused:
                await _send_reply(send, self._refuse(state, refused))
                return
            except _Gone:
                return
            # Checked again with no wait before the spawn: a claim that began
            # to end while the body was read starts no call (close() waits only
            # for the tasks it saw).
            if (ended := _ending(state)) is not None:
                await _send_reply(send, self._refuse(state, ended))
                return
            job_id = state.running.job.id
            call = _Call(name, value, operation_id(job_id, name, value))
            # The call belongs to the claim: a client that goes away does not lose its steps.
            task = state.spawn(self._run(state, claim, call))
            relay = asyncio.ensure_future(call.reply)
            gone = asyncio.ensure_future(_until_gone(receive))
            try:
                either: set[asyncio.Future[Any]] = {relay, gone}
                await asyncio.wait(either, return_when=asyncio.FIRST_COMPLETED)
            finally:
                gone.cancel()
                await asyncio.gather(gone, return_exceptions=True)
            if relay.done():
                await _send_reply(send, relay.result())
        finally:
            if task is None:
                claim.in_flight -= 1

    async def _run(self, state: ClaimState, claim: ToolClaim, call: _Call) -> None:
        """The call's task. An error that ends the claim is raised to the claim's run."""
        job_id = state.running.job.id
        try:
            async with claim.one_at_a_time(call.operation_id):
                result, source = await self._call(state, claim, call)
            log.info(
                ANSWERED_LINE,
                extra={
                    "job_id": job_id,
                    "tool": call.name,
                    "operation_id": call.operation_id,
                    "source": source,
                    "is_error": result.is_error,
                },
            )
            call.answer(_answer(result))
        except Capped as capped:
            # Counted as a refusal: a loop of them ends the claim.
            state.refused()
            _log_refusal(state, 200, capped.kind)
            call.answer(_answer(ToolResult(capped.text, is_error=True)))
        except Refused as refused:
            # The task of a refused write keeps it: without its frames, and so no input.
            refused.__traceback__ = None
            call.answer(self._refuse(state, refused))
        except LeaseLost:
            call.answer(_refusal(Refused(401, "authentication_error", "the claim is over")))
            raise
        except BaseException:
            call.answer(_refusal(Refused(503, "api_error", "the worker ended the call")))
            raise
        finally:
            claim.in_flight -= 1

    async def _call(
        self, state: ClaimState, claim: ToolClaim, call: _Call
    ) -> tuple[ToolResult, str]:
        """The call's result, and where it came from: the log, the check or a run."""
        running = state.running
        tool = self.tools[call.name]
        request = ToolCall(
            workspace=claim.workspace,
            input=call.input,
            operation_id=call.operation_id,
            lease_epoch=running.lease.epoch,
        )
        entry = claim.index.get(call.operation_id)
        if entry is None:
            return await self._first(state, claim, tool, call, request), "run"
        if entry.result is not None and entry.result.payload.get("is_error") is not True:
            # A result that is not an error is final.
            claim.replay()
            return ToolResult(entry.result.payload["content"]), "log"
        # Interrupted, or an error: nothing is decided while the call may still run.
        ends = entry.intent.created_at + timedelta(seconds=bound(tool, entry.intent.payload) or 0)

        async def left_now() -> float:
            return await stored(seconds_until(running.writer.engine, ends), write=False)

        async def time_now() -> datetime:
            return await stored(database_now(running.writer.engine), write=False)

        # At any end of the claim this raises its refusal, a stop included. A watch of
        # its own that fails is such an end.
        await _while_held(
            state,
            wait_out(
                left_now,
                running.stop,
                running.lease,
                running.halt,
                running.job.id,
                failed=state.fail,
            ),
        )
        # The check asks about the latest run: the time of its intent, and the
        # database's time now, to check another system's clock by.
        before = time.monotonic()
        now = await _while_held(state, time_now())
        checked = dataclasses.replace(
            request, intent_at=entry.intent.created_at, db_clock=(now, before)
        )

        def asked() -> Decision:
            # The claim is asked in the thread, which the check may have waited for. Also one
            # that ends for its budget alone, which the waits above go on for.
            claim.admit()
            return decide(tool, checked, approved=False)

        # Given up at the claim's end like the waits above, also while it waits for its
        # thread. One that runs goes on there, and only asks.
        found = await _while_held(state, asyncio.to_thread(asked))
        extra: dict[str, Any] = {
            "job_id": running.job.id,
            "tool": call.name,
            "operation_id": call.operation_id,
            "decision": type(found).__name__.lower(),
        }
        if isinstance(found, Ask):
            # The reason can hold the check's error: the log only.
            extra["reason"] = found.reason
        log.info(CHECKED_LINE, extra=extra)
        # Nor is its answer used once the claim is ending for its budget alone.
        claim.admit()
        if isinstance(found, Recovered):
            try:
                claim.take()
            except Capped:
                # The call happened: answered as it is, with no step. Counted as
                # a refusal, so a loop of checks at the cap ends the claim.
                state.refused()
                _log_refusal(state, 200, "check_at_cap")
                return found.result, "check_at_cap"
            await claim.write(
                StepKind.TOOL_RESULT,
                {
                    "operation_id": call.operation_id,
                    "content": found.result.content,
                    "is_error": found.result.is_error,
                    # From the tool's check. The tool did not run again.
                    "recovered": True,
                },
            )
            return found.result, "check"
        if isinstance(found, Ask):
            # No step: the same call later asks again. Counted as a refusal, so
            # a loop of checks that cannot tell ends the claim.
            state.refused()
            _log_refusal(state, 200, "check_unknown")
            return ToolResult(UNKNOWN_TEXT, is_error=True), "check"
        return await self._first(state, claim, tool, call, request), "run"

    async def _first(
        self, state: ClaimState, claim: ToolClaim, tool: Tool, call: _Call, request: ToolCall
    ) -> ToolResult:
        """Write the intent, run the tool, write the result."""
        running = state.running
        # A claim that is ending starts nothing: no intent is left behind.
        claim.admit()
        claim.take()
        running.lease.check()
        # Read before the write: a takeover counts its wait from the intent.
        started = time.monotonic()
        request = dataclasses.replace(request, started=started)
        written = await claim.write(
            StepKind.TOOL_INTENT,
            {
                "operation_id": call.operation_id,
                "name": call.name,
                "input": call.input,
                "ends_within": tool.ends_within,
            },
        )
        # For a lookup the run makes itself, after an unclear answer. The intent's
        # time was the database's after `started`: one reading of its clock.
        request = dataclasses.replace(
            request, intent_at=written.created_at, db_clock=(written.created_at, started)
        )
        takeovers = running.job.takeovers
        claim.failpoints.hit("after_tool_intent", takeovers=takeovers, tool=call.name)
        running.lease.check()
        result = await _run_tool(tool, request, state)
        claim.failpoints.hit("after_tool_ran", takeovers=takeovers, tool=call.name)
        payload: dict[str, Any] = {
            "operation_id": call.operation_id,
            "content": result.content,
            "is_error": result.is_error,
        }
        if result.truncated:
            payload["truncated"] = True
        await claim.write(StepKind.TOOL_RESULT, payload)
        claim.failpoints.hit("after_tool_result", takeovers=takeovers, tool=call.name)
        return result


async def _parsed(state: ClaimState, off_loop: OffLoop, raw: bytes) -> dict[str, Any]:
    """The call's input, parsed in a check process. Raises Refused (400)."""
    try:
        outcome, found = await off_loop(checked_input, raw)
    except BrokenProcessPool:
        outcome, found = "failed", "BrokenProcessPool"
    if outcome == "ok":
        value: dict[str, Any] = found
        return value
    if outcome == "refused":
        raise _invalid(found)
    log.warning(
        "runtime tool input check failed",
        extra={"job_id": state.running.job.id, "error_type": found},
    )
    raise _invalid("the input could not be checked")


async def _run_tool(tool: Tool, request: ToolCall, state: ClaimState) -> ToolResult:
    """The tool in a thread. Its failure is FAILED_TEXT to the container, its error in the log.

    A halt or a lost lease gives the call up: the thread runs on and its
    result is dropped. Raises Halted or LeaseLost then.
    """
    running = state.running

    def attempt() -> ToolResult:
        # Asked in the thread, which the tool may have waited for.
        running.lease.check()
        running.halt.check()
        try:
            return tool.run(request)
        # SystemExit too: a tool that calls sys.exit() must not take the worker down.
        except (Exception, SystemExit) as error:
            log.error(
                "runtime tool raised",
                extra={
                    "job_id": running.job.id,
                    "tool": tool.name,
                    "error": f"{type(error).__name__}: {error}",
                },
            )
            return ToolResult(FAILED_TEXT, is_error=True)

    # A watch that fails ends the claim there: no other call is admitted in between.
    _, result = await race(
        asyncio.to_thread(attempt), lease=running.lease, halt=running.halt, failed=state.fail
    )
    return usable(result)
