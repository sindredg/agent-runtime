"""One time limit for many commands: each gets its own limit, or what is left if that is less.

The limit belongs to the running context, so tasks and `asyncio.to_thread` keep it. It bounds
only the calls that ask `at_most`, and only until it is over. Without `within` there is none.
"""

import math
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_END: ContextVar[float] = ContextVar("end", default=math.inf)  # by the monotonic clock


@contextmanager
def within(seconds: float) -> Iterator[None]:
    """Never later than an outer limit."""
    outer = _END.set(min(_END.get(), time.monotonic() + seconds))
    try:
        yield
    finally:
        _END.reset(outer)


def rest() -> float:
    return _END.get() - time.monotonic()


def at_most(seconds: float) -> float:
    """The limit of one command. Raises TimeoutError when no time is left to start it."""
    left = rest()
    if left <= 0:
        raise TimeoutError("No time is left.")
    return min(seconds, left)
