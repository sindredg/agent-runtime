"""What a chaos test did to the stack, and the lease renewals that failed meanwhile.

The tests act on the stack through `Chaos` (`tests/chaos/conftest.py`). It
keeps each act here with its container and wall time: a kill, pause,
unpause, stop or start of a container, a cut and a restore of the database,
and a worker that `workers_up` recreated. A worker that stops itself at a
failpoint is read from its own log.

`causes` assigns each `lease renewal failed` line of a worker to one cause by
this window rule. An act that interrupts something opens a span, and the act
that undoes it closes it: a kill or a stop at the container's next start, a
failpoint exit at its worker's next start, a pause at its unpause, a cut at
the restore, a recreation when `workers_up` returned. A line falls in a span
when it was logged from BEFORE seconds before the span opened to two
heartbeats and SKEW after it closed. A renewal in flight when the span opens
fails one heartbeat later, and one sent as it closes one heartbeat after
that. The first match wins, in this order:

1. paused: the line's own worker was paused.
2. database cut: the database was cut.
3. killed: the line's own worker was killed, stopped, recreated or stopped
   itself at a failpoint.
4. another worker's stop: another worker was killed, stopped, recreated or
   stopped itself, from NEAR seconds before that span to NEAR after it.
   The host is busy then, and the worker that takes over its job renews
   late.
5. switched-off run: the run has a mechanism switched off.
6. unexplained.

A pause of another worker explains nothing.
"""

import json
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

# Seconds before a span opens that a line still belongs to it: the test's own
# docker calls that pick a victim, and a gap between the host's and a
# container's clock.
BEFORE = 2.0
# Seconds for that gap after a span closes.
SKEW = 1.0
# Seconds before and after another worker's stop that a line belongs to it.
NEAR = 5.0

KILL, STOP, START = "kill", "stop", "start"
PAUSE, UNPAUSE = "pause", "unpause"
CUT, RESTORE = "cut", "restore"
FAILPOINT, RECREATE = "failpoint", "recreate"
ACTIONS = (KILL, STOP, START, PAUSE, UNPAUSE, CUT, RESTORE, FAILPOINT, RECREATE)

PAUSED, DATABASE_CUT, KILLED = "paused", "database cut", "killed"
OTHER_STOPPED = "another worker's stop"
SWITCHED_OFF, UNEXPLAINED = "switched-off run", "unexplained"
CAUSES = (KILLED, PAUSED, DATABASE_CUT, OTHER_STOPPED, SWITCHED_OFF, UNEXPLAINED)

# The span each opening act starts, and the act that ends it.
_OPENS = {
    KILL: (KILLED, START),
    STOP: (KILLED, START),
    FAILPOINT: (KILLED, START),
    RECREATE: (KILLED, None),
    PAUSE: (PAUSED, UNPAUSE),
    CUT: (DATABASE_CUT, RESTORE),
}
# The end of a pause or a cut that nothing undid, far enough from the
# largest date that a window can be added to it.
OPEN_END = datetime.max.replace(tzinfo=UTC) - timedelta(days=1)
# What a worker logs.
RENEWAL_FAILED = "lease renewal failed"
FIRED = "failpoint reached, stopping the worker"
WORKER_STARTED = "worker started"


@dataclass(frozen=True, slots=True)
class Act:
    """One thing a test did to a container, or a worker did to itself."""

    action: str
    # A container id, or its first 12 characters.
    container: str
    # UTC, read just before the command was sent.
    at: datetime
    # The workers' heartbeat when it happened, in seconds.
    heartbeat: float
    # When the act was over, if that is known at once: a recreation.
    until: datetime | None = None

    def __post_init__(self) -> None:
        if self.action not in ACTIONS:
            raise ValueError(f"unknown action {self.action!r}")


@dataclass(frozen=True, slots=True)
class Failure:
    """One `lease renewal failed` line of a worker."""

    container: str
    at: datetime
    job_id: str | None
    # The last line of the error, such as `TimeoutError`.
    error: str


@dataclass(frozen=True, slots=True)
class Span:
    cause: str
    container: str
    begin: datetime
    end: datetime
    heartbeat: float

    def holds(self, at: datetime) -> bool:
        after = 2 * self.heartbeat + SKEW
        return self.begin - timedelta(seconds=BEFORE) <= at <= self.end + timedelta(seconds=after)

    def near(self, at: datetime) -> bool:
        return self.begin - timedelta(seconds=NEAR) <= at <= self.end + timedelta(seconds=NEAR)


def same(a: str, b: str) -> bool:
    """Whether two container ids name one container: one may be the other's first 12 characters."""
    return bool(a) and bool(b) and (a.startswith(b) or b.startswith(a))


def spans(acts: Iterable[Act]) -> list[Span]:
    """Each act that interrupts something, from when it began to the act that undid it.

    A pause or a cut that nothing undid lasts to the end. A kill, a stop or
    a failpoint exit with no later start ends where it began: its worker
    logs nothing more.
    """
    ordered = sorted(acts, key=lambda act: act.at)
    found = []
    for index, act in enumerate(ordered):
        if act.action not in _OPENS:
            continue
        cause, closer = _OPENS[act.action]
        end = act.until
        if end is None:
            closing = next(
                (
                    later
                    for later in ordered[index + 1 :]
                    if later.action == closer and same(later.container, act.container)
                ),
                None,
            )
            if closing is not None:
                end = closing.at
            elif cause in (PAUSED, DATABASE_CUT):
                end = OPEN_END
            else:
                end = act.at
        found.append(Span(cause, act.container, act.at, end, act.heartbeat))
    return found


def cause_of(failure: Failure, found: Sequence[Span], *, switched_off: bool) -> str:
    """The cause of one line, by the window rule of this module."""
    for cause in (PAUSED, DATABASE_CUT, KILLED):
        for span in found:
            if span.cause != cause or not span.holds(failure.at):
                continue
            if cause == DATABASE_CUT or same(span.container, failure.container):
                return cause
    for span in found:
        if (
            span.cause == KILLED
            and not same(span.container, failure.container)
            and span.near(failure.at)
        ):
            return OTHER_STOPPED
    return SWITCHED_OFF if switched_off else UNEXPLAINED


def causes(
    failures: Iterable[Failure], acts: Iterable[Act], *, switched_off: bool
) -> list[tuple[Failure, str]]:
    """Each line with its cause."""
    found = spans(acts)
    return [(failure, cause_of(failure, found, switched_off=switched_off)) for failure in failures]


def counts(assigned: Iterable[tuple[Failure, str]]) -> dict[str, int]:
    """Lines per cause, every cause named, zero or not."""
    counted = Counter(cause for _, cause in assigned)
    return {cause: counted[cause] for cause in CAUSES}


def entries(text: str) -> Iterable[dict[str, object]]:
    """The JSON lines of a worker's log. A line may start with Docker's own timestamp."""
    for line in text.splitlines():
        start = line.find("{")
        if start < 0:
            continue
        try:
            entry = json.loads(line[start:])
        except ValueError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("time"), str):
            yield entry


def _time(entry: dict[str, object]) -> datetime:
    return datetime.fromisoformat(str(entry["time"])).astimezone(UTC)


def _error(entry: dict[str, object]) -> str:
    # A database error has no traceback: `error` names it.
    text = str(entry.get("exception") or entry.get("error") or "").strip()
    return text.splitlines()[-1] if text else ""


def failures(container: str, text: str, *, since: datetime | None = None) -> list[Failure]:
    """The `lease renewal failed` lines of one worker's log, from `since` on."""
    found = []
    for entry in entries(text):
        if entry.get("message") != RENEWAL_FAILED:
            continue
        at = _time(entry)
        if since is not None and at < since:
            continue
        job = entry.get("job_id")
        found.append(Failure(container, at, None if job is None else str(job), _error(entry)))
    return found


def failpoint_exits(
    container: str, text: str, heartbeat: float, *, since: datetime | None = None
) -> list[Act]:
    """The failpoints at which this worker stopped itself, each until its next start."""
    found = []
    stopped: datetime | None = None
    for entry in entries(text):
        message = entry.get("message")
        at = _time(entry)
        if message == FIRED:
            stopped = at
        elif message == WORKER_STARTED and stopped is not None:
            if since is None or stopped >= since:
                found.append(Act(FAILPOINT, container, stopped, heartbeat, until=at))
            stopped = None
    if stopped is not None and (since is None or stopped >= since):
        found.append(Act(FAILPOINT, container, stopped, heartbeat))
    return found
