"""One time limit for many commands: each gets its own limit, or what is left if that is less.

The limit belongs to the running context, so tasks and `asyncio.to_thread` keep it. It bounds
only the calls that ask `at_most`, and only until it is over. Without `within` there is none.
"""

import math
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Thread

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


def whole[**P, T](seconds: float, call: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """The answer of `call`, or a TimeoutError after `seconds`.

    For an HTTP request: its own timeout holds for each read, so a slow answer has no end. The
    thread is left behind, and what it still gets is dropped.
    """
    answer: Future[T] = Future()

    def run() -> None:
        try:
            answer.set_result(call(*args, **kwargs))
        except BaseException as error:
            answer.set_exception(error)

    Thread(target=run, daemon=True).start()
    return answer.result(seconds)
