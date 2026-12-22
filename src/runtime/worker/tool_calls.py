"""What the two paths of a tool call in the worker share.

The agent loop runs the calls its model asks for (`runtime.worker.agent`).
The runtime tools of `claude_code` jobs run the calls a container posts
(`runtime.worker.runtime_tools`). Both store a result only when it is text
a step can hold, and both wait out an interrupted call before they decide
about it (ADR 0025).
"""

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from runtime.sandbox.runner import LONGEST_BOUND, ends_within
from runtime.store.payload import InvalidPayload, check_json
from runtime.tools.base import AnyTool, Tool, ToolResult
from runtime.tools.sandboxed import SandboxTool
from runtime.worker.halt import Halt
from runtime.worker.held_job import race
from runtime.worker.lease import Lease

log = logging.getLogger("runtime.worker")


def usable(result: object) -> ToolResult:
    """The tool's result if it can be stored and sent to the model, else an error result."""
    if not isinstance(result, ToolResult) or not isinstance(result.content, str):
        return ToolResult("the tool returned no text result", is_error=True)
    try:
        check_json(result.content)
    except InvalidPayload as error:
        return ToolResult(f"the tool's output cannot be stored: {error}", is_error=True)
    return result


async def wait_unless_stopped(
    seconds: float,
    stop: asyncio.Event,
    lease: Lease,
    halt: Halt,
    failed: Callable[[BaseException], None] | None = None,
) -> bool:
    """Wait `seconds`. False if `stop` was set first. Raises LeaseLost or Halted.
    `failed` is `race`'s."""
    done, _ = await race(asyncio.sleep(seconds), lease=lease, halt=halt, stop=stop, failed=failed)
    return done


async def wait_out(
    left_now: Callable[[], Awaitable[float]],
    stop: asyncio.Event,
    lease: Lease,
    halt: Halt,
    job_id: UUID,
    failed: Callable[[BaseException], None] | None = None,
) -> bool:
    """Wait until `left_now` says no time is left. False if `stop` was set first.

    The wait runs on the worker's own clock and `left_now` reads the clock
    that counts, which can run faster meanwhile, so it is asked again after
    each wait. Each ask is raced too: a database that does not answer does
    not hide a halt. `failed` is `race`'s.
    """
    waited = False
    while True:
        asked, left = await race(left_now(), lease=lease, halt=halt, stop=stop, failed=failed)
        if not asked:
            return False
        assert left is not None  # noqa: S101 - race returns the result when it completed
        if left <= 0:
            return True
        if not waited:
            log.info(
                "waiting for an interrupted call to end",
                extra={"job_id": job_id, "seconds": round(left, 1)},
            )
            waited = True
        if not await wait_unless_stopped(left, stop, lease, halt, failed):
            return False


def bound(tool: AnyTool | None, intent: dict[str, Any]) -> float | None:
    """Seconds after its intent by which an interrupted call has ended.

    For a sandboxed call that is its container. For a tool in the worker it
    is the bound the tool keeps to itself (ADR 0025). None when the call has
    neither. The intent's own number is used, so a worker with other
    settings waits as long as the one that started the call. A number above
    what any settings give is cut to that.
    """
    recorded = intent.get("ends_within")
    if (
        isinstance(recorded, int | float)
        and not isinstance(recorded, bool)
        and math.isfinite(recorded)
        and recorded >= 0
    ):
        return min(float(recorded), LONGEST_BOUND)
    if isinstance(tool, SandboxTool):
        return ends_within(tool.sandbox.settings)
    if isinstance(tool, Tool):
        return tool.ends_within
    return None
