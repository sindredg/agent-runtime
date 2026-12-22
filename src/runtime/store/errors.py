"""A database error named by its type and SQLSTATE, never by its text, and
whether the database refused the statement for good.

The server's text for a refused row holds the start of each of its values,
a job's spec or a step's payload among them, and `hide_parameters` covers
only what the client bound. A traceback prints that text for the error and
for every cause and context chained to it.

A database error is one of DATABASE_ERRORS, or an error raised from one.
Every other SQLAlchemyError is a misuse of the library: a bug, logged with
its traceback. So is an error raised while a database error was handled;
its traceback is logged with the database error cut out and named instead.
"""

import logging
import traceback
from collections.abc import Iterator
from typing import Any

from asyncpg import PostgresError, PostgresWarning
from sqlalchemy.exc import (
    DisconnectionError,
    IntegrityError,
    PendingRollbackError,
    SQLAlchemyError,
    StatementError,
)
from sqlalchemy.exc import TimeoutError as PoolTimeout

# The SQLSTATE classes of a statement refused for what it is or holds: sent
# again, it is refused again (ADR 0055). 21 cardinality, 22 data, 23 a
# constraint, 42 syntax or access rule, 44 WITH CHECK OPTION, 54 a program
# limit, P0 a trigger's RAISE. Every other class, and an error without a
# SQLSTATE, may pass: a lost connection, a deadlock, a timeout.
REFUSED_CLASSES = frozenset({"21", "22", "23", "42", "44", "54", "P0"})
# In those classes, but it passes: a prepared statement's name already in use,
# which a pooler in transaction mode causes now and then.
PASSING_STATES = frozenset({"42P05"})

DATABASE_ERRORS = (
    # DBAPIError and its subclasses, and a value that could not be bound:
    # the text holds the statement, bound values and the server's text.
    StatementError,
    # The pool had no connection free in time.
    PoolTimeout,
    # The pool found a connection dropped. InvalidatePoolError too.
    DisconnectionError,
    # Its text repeats the error that rolled the transaction back.
    PendingRollbackError,
    # The server's error as the driver raised it, without SQLAlchemy.
    PostgresError,
    # A server error of SQLSTATE class 01 or 02, which asyncpg builds apart
    # from PostgresError and SQLAlchemy passes on as it is.
    PostgresWarning,
)

# The lines Python prints between two errors of a chain.
_CAUSE = "\nThe above exception was the direct cause of the following exception:\n\n"
_CONTEXT = "\nDuring handling of the above exception, another exception occurred:\n\n"


def _driver(error: BaseException) -> BaseException:
    """The driver's error: the one SQLAlchemy holds, or `error` itself."""
    driver = getattr(error, "orig", None)
    return error if driver is None else driver


def sqlstate(error: BaseException) -> str | None:
    """The SQLSTATE of the error or of the driver's error it holds, or None.

    None also for a value that is not five letters or digits.
    """
    state = getattr(_driver(error), "sqlstate", None)
    if isinstance(state, str) and len(state) == 5 and state.isascii() and state.isalnum():
        return state
    return None


def refused_for_good(error: BaseException) -> bool:
    """True when the database refused the statement for a reason a retry does not change.

    Any IntegrityError, and a database error whose SQLSTATE is in one of
    REFUSED_CLASSES and not in PASSING_STATES. False for anything else.
    """
    if isinstance(error, IntegrityError):
        return True
    if not isinstance(error, SQLAlchemyError | PostgresError):
        return False
    state = sqlstate(error)
    return state is not None and state not in PASSING_STATES and state[:2] in REFUSED_CLASSES


def named(error: BaseException) -> str:
    """The error's type, its driver error's type and the SQLSTATE. Never its text."""
    name = type(error).__name__
    # SQLAlchemy's error holds the driver's, which has the SQLSTATE. An
    # error of the driver that SQLAlchemy did not wrap has it itself.
    driver = _driver(error)
    if driver is error:
        # Told apart here: the pool's TimeoutError from the built-in one,
        # and one OSError from another.
        if type(error).__module__ != "builtins":
            name = f"{type(error).__module__}.{name}"
        if isinstance(error, OSError) and isinstance(error.errno, int):
            name = f"{name}, errno {error.errno}"
    else:
        name = f"{name} ({type(driver).__name__})"
    if (state := sqlstate(error)) is not None:
        name = f"{name}, SQLSTATE {state}"
    return name


def _chained(error: BaseException, *, context: bool) -> Iterator[BaseException]:
    """The error, its causes and the members of a group, and with `context` its contexts."""
    seen: set[int] = set()
    left = [error]
    while left:
        link = left.pop()
        if id(link) in seen:
            continue
        seen.add(id(link))
        yield link
        if link.__cause__ is not None:
            left.append(link.__cause__)
        if context and link.__context__ is not None:
            left.append(link.__context__)
        if isinstance(link, BaseExceptionGroup):
            left.extend(link.exceptions)


def drop_values(error: BaseException) -> None:
    """Free what `error` and all chained to it hold of the work that failed.

    For an error that is kept: the locals of its frames go, and a statement's
    bound values. What `log_failure` prints of it stays. So does what a frame's
    function closes over.
    """
    for link in _chained(error, context=True):
        traceback.clear_frames(link.__traceback__)
        if isinstance(link, StatementError):
            link.params = None


def database_error(error: BaseException) -> BaseException | None:
    """The first database error in `error`, its causes or its group's members, or None.

    Not its context: an error raised while a database error was handled is
    not a database error.
    """
    return next(
        (link for link in _chained(error, context=False) if isinstance(link, DATABASE_ERRORS)),
        None,
    )


def chained_database_error(error: BaseException) -> BaseException | None:
    """The first database error anywhere a traceback of `error` can print, or None."""
    return next(
        (link for link in _chained(error, context=True) if isinstance(link, DATABASE_ERRORS)),
        None,
    )


def described(error: BaseException) -> str:
    """`named` for the error, and for the database error behind it when that is another one."""
    behind = database_error(error)
    if behind is None or behind is error:
        return named(error)
    return f"{named(error)}, from {named(behind)}"


def _cut_traceback(error: BaseException, seen: set[int]) -> list[str]:
    """What Python prints for `error` and its chain, up to a database error, which is named.

    A group's members are printed without their own chains.
    """
    seen.add(id(error))
    lines: list[str] = []
    cause, context = error.__cause__, error.__context__
    before, joint = None, ""
    if cause is not None:
        before, joint = cause, _CAUSE
    elif context is not None and not error.__suppress_context__:
        before, joint = context, _CONTEXT
    if before is not None and id(before) not in seen:
        if database_error(before) is None:
            lines += _cut_traceback(before, seen)
        else:
            lines.append(f"{described(before)} (a database error: its text is not logged)\n")
        lines.append(joint)
    shown = traceback.TracebackException(type(error), error, error.__traceback__, compact=True)
    lines += shown.format(chain=False)
    return lines


def log_failure(log: logging.Logger, message: str, error: BaseException, **extra: Any) -> None:
    """Log `message` at ERROR with the traceback of `error`.

    A database error has no traceback: the record names the errors in it
    instead. An error with a database error elsewhere in its chain keeps
    its own traceback, with the database error cut out and named.
    """
    if database_error(error) is not None:
        log.error(message, extra={**extra, "error": described(error)})
    elif chained_database_error(error) is not None:
        shown = "".join(_cut_traceback(error, set())).rstrip("\n")
        log.error(message, extra={**extra, "exception": shown})
    else:
        log.error(message, exc_info=error, extra=extra)
