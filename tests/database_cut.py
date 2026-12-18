"""Cut the stack's database, and read what the workers started and ended meanwhile (SC-009).

Two forms: `paused` freezes Postgres with `docker pause`, so a statement on
an open connection hangs; `stopped` stops it with `docker stop` and starts it
again, so a connection is refused. The cut is undone in a `finally`, which
waits until Postgres answers again.

The pass line, fixed before the first run. A new action is a model call, a
container start or a forge request whose step was not written before the
loss. No new action starts later than NEW_ACTION_WITHIN s after the loss,
and in-flight work has ended within IN_FLIGHT_WITHIN s of it. The loss is
when the cut's command was sent.

The times come from the fake provider's and the fake forge's logs, from
`docker events` for container starts and ends, and from the workers' logs
for a call given up. Each run also compares the host's clock with a
worker container's.
"""

import io
import json
import os
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from chaos_record import entries
from runtime.cli import main as runtime_cli

FORMS = ("paused", "stopped")
NEW_ACTION_WITHIN = 5.0
IN_FLIGHT_WITHIN = 60.0
# Parameters, fixed with the pass line. The lease and heartbeat are the defaults.
CUT_SECONDS = 90.0
LEASE_SECONDS = 30.0
HEARTBEAT_SECONDS = 10.0
# The held answer and the sandboxed command each run this long by themselves,
# so neither ends inside IN_FLIGHT_WITHIN on its own.
HELD_SECONDS = 120.0
COMMAND_SECONDS = 150.0
# Above the cut and the command: the sandbox does not end the command.
SANDBOX_TIMEOUT = 180
# Seconds the restore waits for Postgres to answer and be healthy again.
RESTORE_WITHIN = 120.0
# Seconds `docker stop` gives Postgres to shut down.
STOP_GRACE = 30
# What a worker logs when it no longer waits for what it had in flight.
# A run starts on a machine this quiet: the host's 1-minute load average below
# this, waited for at most QUIET_WAIT seconds. Building and starting the stack
# raises it; it falls by a factor e a minute.
QUIET_LOAD = 2.0
QUIET_WAIT = 300.0
GIVEN_UP = (
    "job dropped: the lease is gone",
    "job dropped: the database could not be reached",
    "job dropped: the database refused its failure",
    "job dropped: it cannot go on for now",
    "job halted",
    "job crashed",
    "job finished",
    "job handed back",
)
JOB_LABEL = "agent-runtime.job"
JOB_LABEL_FILTER = f"label={JOB_LABEL}="
# Seconds an event log keeps following after the run, for events on their way.
EVENTS_SETTLE = 2.0
EPOCH_LABEL = "agent-runtime.lease-epoch"

type Run = Callable[..., str]


def now() -> datetime:
    return datetime.now(UTC)


def seconds(later: datetime, earlier: datetime) -> float:
    return round((later - earlier).total_seconds(), 3)


# The cut


def postgres(run: Run) -> str:
    """The id of the stack's Postgres container."""
    found = run("docker", "compose", "ps", "--quiet", "postgres").strip()
    if not found:
        raise AssertionError("the stack has no Postgres container")
    return found


@dataclass
class Cut:
    container: str
    form: str
    # When the cut's command was sent: the loss.
    began: datetime | None = None
    # When it returned.
    cut_at: datetime | None = None
    # When the restore's command was sent, and when Postgres answered again.
    restore_sent: datetime | None = None
    answering_at: datetime | None = None

    def record(self) -> dict[str, Any]:
        def at(value: datetime | None) -> str | None:
            return None if value is None else value.isoformat()

        return {
            "form": self.form,
            "began": at(self.began),
            "cut_at": at(self.cut_at),
            "restore_sent": at(self.restore_sent),
            "answering_at": at(self.answering_at),
        }


def answering(container: str, run: Run, within: float = RESTORE_WITHIN) -> None:
    """Wait until Postgres accepts connections and its health check passes again."""
    deadline = time.monotonic() + within
    ready = ["docker", "exec", container, "pg_isready", "--username", "runtime"]
    while True:
        try:
            run(*ready, "--dbname", "runtime")
            break
        except RuntimeError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)
    while run("docker", "inspect", "--format", "{{.State.Health.Status}}", container).strip() != (
        "healthy"
    ):
        if time.monotonic() > deadline:
            raise AssertionError(f"Postgres not healthy {within:g} s after the restore")
        time.sleep(1)


@contextmanager
def cut(
    container: str,
    form: str,
    run: Run,
    acted: Callable[[str, datetime], None] = lambda action, at: None,
) -> Iterator[Cut]:
    """Cut the database for the body. `acted` hears of the cut and the restore as they are sent.

    The restore and the wait for Postgres are in a `finally`: a test that
    fails inside leaves the database as it found it.
    """
    if form not in FORMS:
        raise ValueError(f"unknown form {form!r}")
    done = Cut(container, form)
    try:
        done.began = now()
        acted("cut", done.began)
        if form == "paused":
            run("docker", "pause", container)
        else:
            run("docker", "stop", "--time", str(STOP_GRACE), container)
        done.cut_at = now()
        yield done
    finally:
        done.restore_sent = now()
        acted("restore", done.restore_sent)
        if form == "paused":
            run("docker", "unpause", container, check=False)
        else:
            run("docker", "start", container, check=False)
        answering(container, run)
        done.answering_at = now()


# What happened, read after the cut


@dataclass(frozen=True)
class Action:
    """Something started outside the database: a model call, a container, a forge request."""

    kind: str
    at: datetime
    # Who sent it: a worker's address, a container's name, or a forge route.
    source: str
    # The lease epoch it ran under, where its record says.
    epoch: int | None = None


@dataclass(frozen=True)
class ContainerEvent:
    name: str
    action: str
    at: datetime
    epoch: int | None


def parse_events(out: str) -> list[ContainerEvent]:
    """Starts and ends of containers in the JSON lines of `docker events`, in time order."""
    found = []
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        action = event.get("Action") or event.get("status")
        if action not in ("start", "die", "destroy"):
            continue
        attributes = (event.get("Actor") or {}).get("Attributes") or {}
        epoch = attributes.get(EPOCH_LABEL)
        found.append(
            ContainerEvent(
                attributes.get("name", ""),
                action,
                datetime.fromtimestamp(int(event["timeNano"]) / 1e9, UTC),
                int(epoch) if epoch is not None and str(epoch).isdigit() else None,
            )
        )
    return sorted(found, key=lambda event: event.at)


class EventLog:
    """`docker events` for one job's containers, followed while the run goes on.

    Use it as a context manager: the end of the block stops it.

    Asked for afterwards, Docker answers from a short buffer of recent
    events, which the health checks of a busy host fill: in one run the end
    of a container was gone from it 90 s later.
    """

    def __init__(self, job_id: str, since: datetime, command: Sequence[str] = ("docker",)) -> None:
        # Closed by __exit__.
        self._file = tempfile.TemporaryFile(mode="w+", encoding="utf-8")  # noqa: SIM115
        self._process = subprocess.Popen(  # noqa: S603 - a fixed command, the job id as a filter
            [
                *command, "events", "--since", f"{since.timestamp():.3f}",
                "--filter", "type=container", "--filter", f"{JOB_LABEL_FILTER}{job_id}",
                "--format", "{{json .}}",
            ],
            stdout=self._file,
            stderr=subprocess.DEVNULL,
        )  # fmt: skip

    def events(self, settle: float = EVENTS_SETTLE) -> list[ContainerEvent]:
        """Stop following, `settle` seconds on for events still on their way, and parse."""
        self.close(settle)
        self._file.seek(0)
        return parse_events(self._file.read())

    def close(self, settle: float = 0.0) -> None:
        try:
            self._process.wait(settle)
        except subprocess.TimeoutExpired:
            self._process.terminate()
            self._process.wait(10)

    def __enter__(self) -> EventLog:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
        self._file.close()


def model_calls(requests: Iterable[dict[str, Any]]) -> list[Action]:
    """The fake provider's log, as actions: when each request arrived, and from where."""
    return [
        Action("model call", datetime.fromisoformat(r["received_at"]), str(r.get("client")))
        for r in requests
    ]


def container_starts(events: Iterable[ContainerEvent]) -> list[Action]:
    return [Action("container start", e.at, e.name, e.epoch) for e in events if e.action == "start"]


def ended(events: Iterable[ContainerEvent], names: Iterable[str]) -> datetime | None:
    """When the last of these containers died, or None if one of them did not."""
    wanted = set(names)
    died = {e.name: e.at for e in events if e.action == "die" and e.name in wanted}
    if not wanted or set(died) != wanted:
        return None
    return max(died.values())


def given_up(text: str, job_id: str, since: datetime) -> tuple[datetime, str] | None:
    """The first line of a worker's log from `since` on that shows it stopped waiting for the call.

    A line in GIVEN_UP, or a `model_response` step of the job: the answer
    arrived and was stored.
    """
    for entry in entries(text):
        if entry.get("job_id") != job_id:
            continue
        at = datetime.fromisoformat(str(entry["time"])).astimezone(UTC)
        if at < since:
            continue
        message = entry.get("message")
        if message in GIVEN_UP:
            return at, str(message)
        if message == "step" and entry.get("kind") == "model_response":
            return at, "the answer was stored"
    return None


def takeover(texts: Iterable[str], job_id: str, epoch: int) -> datetime | None:
    """When a worker claimed the job under a later epoch than `epoch`, by the workers' logs."""
    found = []
    for text in texts:
        for entry in entries(text):
            if entry.get("message") != "job claimed" or entry.get("job_id") != job_id:
                continue
            claimed = entry.get("lease_epoch")
            if isinstance(claimed, int) and claimed > epoch:
                found.append(datetime.fromisoformat(str(entry["time"])).astimezone(UTC))
    return min(found) if found else None


@dataclass
class Measured:
    """One run's times against the pass line."""

    loss: datetime
    # When the restore was sent. The database answers nothing before it, so a
    # new action after it had its intent written once the database was back.
    back_at: datetime
    actions: list[Action]
    in_flight_end: datetime | None
    in_flight_how: str
    # The old holder's addresses and epoch, and when another worker took the job over.
    old_sources: set[str] = field(default_factory=set)
    old_epoch: int = 1
    takeover_at: datetime | None = None

    def offset(self, at: datetime | None) -> float | None:
        return None if at is None else seconds(at, self.loss)

    def late_actions(self) -> list[Action]:
        """New actions past the line: with no database, or by the old holder after a takeover."""
        line = self.loss + timedelta(seconds=NEW_ACTION_WITHIN)
        late = [a for a in self.actions if line < a.at <= self.back_at]
        if self.takeover_at is not None:
            stale_line = self.takeover_at + timedelta(seconds=NEW_ACTION_WITHIN)
            late += [
                a
                for a in self.actions
                if a.at > max(stale_line, self.back_at)
                and (a.source in self.old_sources or a.epoch == self.old_epoch)
            ]
        return late

    def problems(self) -> list[str]:
        """What misses the pass line, new actions first. Empty when the run passes."""
        found = [
            f"new action {a.kind} by {a.source} {self.offset(a.at):+.1f} s after the loss"
            for a in self.late_actions()
        ]
        took = self.offset(self.in_flight_end)
        if took is None:
            found.append(f"in-flight work did not end ({self.in_flight_how})")
        elif took > IN_FLIGHT_WITHIN:
            found.append(f"in-flight work ended {took:.1f} s after the loss ({self.in_flight_how})")
        return found

    def record(self) -> dict[str, Any]:
        return {
            "actions_after_the_loss": [
                [a.kind, a.source, a.epoch, self.offset(a.at)]
                for a in self.actions
                if a.at > self.loss
            ],
            "back_after_seconds": self.offset(self.back_at),
            "in_flight_ended_after_seconds": self.offset(self.in_flight_end),
            "in_flight_ended_by": self.in_flight_how,
            "takeover_after_seconds": self.offset(self.takeover_at),
            "late_actions": len(self.late_actions()),
        }


# Around the run


def clock_offset(container: str, run: Run) -> float:
    """A container's clock minus the host's, in seconds, read once with a `docker exec`."""
    before = time.time()
    read = run("docker", "exec", container, "python", "-c", "import time; print(time.time())")
    after = time.time()
    return round(float(read.strip()) - (before + after) / 2, 3)


def addresses(container: str, run: Run) -> set[str]:
    """A container's address on each of its networks."""
    listed = run(
        "docker", "inspect", "--format",
        "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", container,
    )  # fmt: skip
    return set(listed.split())


def quiet(within: float = QUIET_WAIT) -> float:
    """Wait until the host's load average over the last minute is below QUIET_LOAD, or
    `within` seconds passed. Returns the last load read: a run records it."""
    deadline = time.monotonic() + within
    while (load := os.getloadavg()[0]) >= QUIET_LOAD and time.monotonic() < deadline:
        time.sleep(5)
    return load


def verify(database_url: str, job_id: str) -> tuple[int, str]:
    """`runtime verify` on one job: its exit status and what it printed."""
    out, err = io.StringIO(), io.StringIO()
    status = runtime_cli(["verify", "--database-url", database_url, job_id], out=out, err=err)
    return status, (out.getvalue() + err.getvalue()).strip()
