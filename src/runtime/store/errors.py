"""A database error named by its type and SQLSTATE, never by its text.

The server's text for a refused row holds the start of each of its values,
a job's spec or a step's payload among them, and `hide_parameters` covers
only what the client bound. A traceback prints that text for the error and
for every cause and context chained to it.
"""

import logging
from collections.abc import Iterator
from typing import Any

from asyncpg import PostgresError
from sqlalchemy.exc import SQLAlchemyError


def named(error: BaseException) -> str:
    """The error's type, its driver error's type and the SQLSTATE. Never its text."""
    name = type(error).__name__
    # SQLAlchemy's error holds the driver's, which has the SQLSTATE. An
    # error of the driver that SQLAlchemy did not wrap has it itself.
    driver = getattr(error, "orig", None)
    if driver is None:
        driver = error
        # Told apart here: the pool's TimeoutError from the built-in one,
        # and one OSError from another.
        if type(error).__module__ != "builtins":
            name = f"{type(error).__module__}.{name}"
        if isinstance(error, OSError) and isinstance(error.errno, int):
            name = f"{name}, errno {error.errno}"
    else:
        name = f"{name} ({type(driver).__name__})"
    state = getattr(driver, "sqlstate", None)
    if isinstance(state, str) and len(state) == 5 and state.isascii() and state.isalnum():
        name = f"{name}, SQLSTATE {state}"
    return name


def _chained(error: BaseException) -> Iterator[BaseException]:
    """The error, and every cause, context and member of a group a traceback can print."""
    seen: set[int] = set()
    left = [error]
    while left:
        link = left.pop()
        if id(link) in seen:
            continue
        seen.add(id(link))
        yield link
        left.extend(e for e in (link.__cause__, link.__context__) if e is not None)
        if isinstance(link, BaseExceptionGroup):
            left.extend(link.exceptions)


def database_error(error: BaseException) -> BaseException | None:
    """The first database error in `error` or chained to it, or None."""
    return next(
        (link for link in _chained(error) if isinstance(link, SQLAlchemyError | PostgresError)),
        None,
    )


def described(error: BaseException) -> str:
    """`named` for the error, and for the database error behind it when that is another one."""
    behind = database_error(error)
    if behind is None or behind is error:
        return named(error)
    return f"{named(error)}, from {named(behind)}"


def log_failure(log: logging.Logger, message: str, error: BaseException, **extra: Any) -> None:
    """Log `message` at ERROR with the traceback of `error`.

    With a database error in it, the record names the errors in `error`
    instead and has no traceback.
    """
    if database_error(error) is None:
        log.error(message, exc_info=error, extra=extra)
    else:
        log.error(message, extra={**extra, "error": described(error)})
