"""One submission and the watch over it: the POST, the looks, the kill and the job's end."""

import asyncio
import base64
import hashlib
import itertools
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID

import httpx2
import pytest
from test_claude_code_delivery import JOB, MARKER, NOW, good, job, request, step, steps

import claude_code_project
import time_limit
from claude_code_delivery import export, settings, watch
from claude_code_delivery import record as r
from claude_code_delivery.forge import Forge
from claude_code_workers import Workers
from integration.test_api import Api
from runtime.api.models import JobSubmission, JobView
from runtime.sandbox.runner import JOB_LABEL, LABEL
from runtime.store.jobs import Job
from runtime.store.kinds import JobKind
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind
from runtime.worker.workspace import remove_workspace
from time_limit import rest

OTHER = UUID(int=2)


@pytest.fixture(autouse=True)
def _no_pause_between_two_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "TRY_PAUSE_SECONDS", 0)


def stored(at: datetime, **change: Any) -> Job:
    """The row that a submission of `job.json` at this time makes."""
    spec = json.loads(settings.JOB_FILE.read_bytes())
    row = replace(
        job(),
        kind=JobKind(spec.pop("kind")),
        token_budget=spec.pop("token_budget"),
        deadline=at + timedelta(seconds=spec.pop("timeout_seconds")),
        spec=spec,
    )
    return replace(row, **change)


def served(
    monkeypatch: pytest.MonkeyPatch, handle: Callable[[httpx2.Request], httpx2.Response]
) -> list[str]:
    """`handle` answers for the API. Returns the databases that the API was started on."""
    servers: list[str] = []

    @asynccontextmanager
    async def serving(database: str) -> AsyncIterator[Api]:
        servers.append(database)
        async with httpx2.AsyncClient(
            base_url="http://test", transport=httpx2.MockTransport(handle)
        ) as client:
            yield Api(client, Mock())

    monkeypatch.setattr(watch, "serving", serving)
    return servers


@pytest.mark.parametrize("row", ["none", "matching", "different", "late"])
def test_lost_answer_never_reposts(
    row: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run = watch.Run(Workers("database", {}, ""), "fake")
    watched = AsyncMock()
    monkeypatch.setattr(run, "watch", watched)
    monkeypatch.setattr(settings, "WAIT_SECONDS", {"fake": 0})
    paths = []

    def handle(req: httpx2.Request) -> httpx2.Response:
        paths.append((req.method, req.url.path))
        if req.method == "POST":
            raise httpx2.ReadTimeout("lost")
        if req.url.path == "/jobs":
            return httpx2.Response(200, json={"jobs": [] if row == "none" else [{"id": str(JOB)}]})
        now = datetime.now(UTC)
        found = stored(
            now + timedelta(seconds=60 * (row == "late")),
            created_at=now - timedelta(seconds=1),  # the database's clock may be behind
        )
        if row == "different":
            found.spec["files"]["sample.tsv"] += "x"
        return httpx2.Response(200, json=JobView.model_validate(found).model_dump(mode="json"))

    servers = served(monkeypatch, handle)
    asyncio.run(run.submit(settings.JOB_FILE.read_bytes()))
    assert paths.count(("POST", "/jobs")) == 1
    assert len(servers) == paths.count(("GET", "/jobs")) == (2 if row == "none" else 1)
    assert run.record["submission"]["as_sent"] == (row == "matching")
    # A job that is there is watched to its end, as sent or not.
    assert watched.await_count == int(row != "none")
    assert not run.record["errors"]
    last = "submissions 0" if row == "none" else "submissions 1"
    assert capsys.readouterr().out.splitlines() == ["submitting", last]


@pytest.mark.parametrize(
    "answer", ["same", "id", "deadline", "token_budget", "unreadable", "another status"]
)
def test_an_answered_post_is_announced_first_and_compared_with_the_row(
    answer: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run = watch.Run(Workers("database", {}, ""), "fake")
    data = settings.JOB_FILE.read_bytes()
    other = {"id": OTHER, "deadline": NOW, "token_budget": 1}
    rows: list[JobView] = []
    posts = []

    def handle(req: httpx2.Request) -> httpx2.Response:
        if req.method == "POST":
            # A run that is cut in here leaves `submitting` as the log's last word.
            announced = (capsys.readouterr().out, run.record["submission"]["posts"])
            posts.append((req.content, req.headers["Content-Type"], *announced))
            rows.append(JobView.model_validate(stored(datetime.now(UTC))))
            change = {name: value for name, value in other.items() if name == answer}
            shown = rows[0].model_copy(update=change).model_dump(mode="json")
            if answer == "another status":
                return httpx2.Response(500)
            return httpx2.Response(201, json={} if answer == "unreadable" else shown)
        if req.url.path == "/jobs":
            return httpx2.Response(200, json={"jobs": [{"id": str(JOB)}]})
        return httpx2.Response(200, json=rows[0].model_dump(mode="json"))

    watched = AsyncMock()
    monkeypatch.setattr(run, "watch", watched)
    served(monkeypatch, handle)
    asyncio.run(run.submit(data))
    assert posts == [(data, "application/json", "submitting\n", 1)]
    # Whatever the answer held, the job is there and may be paid for.
    watched.assert_awaited_once()
    sample = json.loads(data)["files"]["sample.tsv"].encode()
    assert run.record["submission"] == r.Submission(
        posts=1,
        status=500 if answer == "another status" else 201,
        jobs=1,
        job_id=str(JOB),
        as_sent=answer in ("same", "unreadable", "another status"),
        created_at=NOW.isoformat(),
        deadline=rows[0].deadline.isoformat(),
        job_file_sha256=hashlib.sha256(data).hexdigest(),
        sample_sha256=hashlib.sha256(sample).hexdigest(),
    )
    unread = [("post answer", "ValidationError")]
    assert run.record["errors"] == (unread if answer == "unreadable" else [])


def test_a_server_that_does_not_start_is_recorded_as_no_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = watch.Run(Workers("database", {}, ""), "fake")
    monkeypatch.setattr(watch, "serving", Mock(side_effect=OSError(MARKER)))
    with pytest.raises(OSError, match=MARKER):
        asyncio.run(run.submit(settings.JOB_FILE.read_bytes()))
    assert run.record["submission"]["posts"] == 0


@pytest.mark.parametrize(
    "change",
    [{}, {"kind": JobKind.AGENT}, {"token_budget": 1}, {"deadline": NOW}],
    ids=["none", "kind", "budget", "earlier deadline"],
)
def test_a_row_of_another_kind_or_limit_is_not_as_sent(change: dict[str, Any]) -> None:
    sent = JobSubmission.model_validate_json(settings.JOB_FILE.read_bytes())
    found = JobView.model_validate(stored(NOW, **change))
    assert watch.as_sent(found, sent, NOW, NOW) is not bool(change)


@pytest.mark.parametrize(("provider", "seconds"), [("fake", 480), ("claude", 3_900)])
def test_the_wait_is_the_providers_own(
    provider: str, seconds: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def serving(database: str) -> AsyncIterator[Api]:
        yield Api(Mock(post=AsyncMock(side_effect=httpx2.ReadTimeout("lost"))), Mock())

    monkeypatch.setattr(watch, "serving", serving)
    run = watch.Run(Workers("database", {}, ""), provider)
    find = AsyncMock(return_value=False)
    monkeypatch.setattr(run, "find", find)
    before = time.monotonic()
    asyncio.run(run.submit(settings.JOB_FILE.read_bytes()))
    until = find.await_args_list[0].args[3]
    assert 0 <= until - before - seconds < 30
    # On a new server, once the first can no longer insert the job, one more look is enough.
    assert [each.kwargs for each in find.await_args_list] == [{}, {"last": True}]


def test_a_failed_read_or_comparison_does_not_end_the_watch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = watch.Run(Workers("database", {}, ""), "fake")
    run.record["submission"] = good()["submission"]
    sent = Mock()
    first = JobView.model_validate(job()).model_dump(mode="json")
    answers = [httpx2.ConnectError(MARKER), {"jobs": [{"id": str(JOB)}]}, first]
    get = AsyncMock(
        side_effect=[
            each
            if isinstance(each, Exception)
            else Mock(raise_for_status=lambda e=each: Mock(json=lambda: e))
            for each in answers
        ]
    )
    watched = AsyncMock()
    monkeypatch.setattr(run, "watch", watched)
    monkeypatch.setattr(settings, "POLL_SECONDS", 0)
    monkeypatch.setattr(watch, "as_sent", Mock(side_effect=KeyError(MARKER)))
    assert asyncio.run(run.find(Api(Mock(get=get), Mock()), sent, NOW, time.monotonic() + 5))
    watched.assert_awaited_once()
    assert run.record["failed_looks"] == {"ConnectError": 1}
    assert run.record["errors"] == [("compare", "KeyError")]


def listing(*jobs: UUID) -> Api:
    """An API that lists these jobs and answers each of them with `job()`."""
    first = JobView.model_validate(job()).model_dump(mode="json")

    def get(path: str) -> Mock:
        found = {"jobs": [{"id": str(each)} for each in jobs]} if path == "/jobs" else first
        return Mock(raise_for_status=lambda: Mock(json=lambda: found))

    return Api(Mock(get=AsyncMock(side_effect=get)), Mock())


def test_two_jobs_are_counted_and_none_is_adopted(monkeypatch: pytest.MonkeyPatch) -> None:
    run = watch.Run(Workers("database", {}, ""), "fake")
    run.record["submission"] = {**good()["submission"], "jobs": 0, "as_sent": False}
    watched = AsyncMock()
    monkeypatch.setattr(run, "watch", watched)
    assert asyncio.run(run.find(listing(JOB, OTHER), Mock(), NOW, time.monotonic() + 5))
    watched.assert_not_awaited()
    assert run.record["submission"]["jobs"] == 2


@pytest.mark.parametrize(("last", "looks"), [(False, 2), (True, 1)])
def test_a_missing_row_is_looked_for_a_minute_and_at_last_once(
    last: bool, looks: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = watch.Run(Workers("database", {}, ""), "fake")
    run.record["submission"] = good()["submission"]
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    clock = Mock(side_effect=[0, 59, 59, 60, 4_000])
    monkeypatch.setattr(watch, "time", Mock(monotonic=clock))
    api = listing()
    assert not asyncio.run(run.find(api, Mock(), NOW, 3_900, last=last))
    get: Any = api.client.get
    assert get.await_count == looks


def test_a_job_list_that_stays_unread_never_reads_as_no_submission(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run = watch.Run(Workers("database", {}, ""), "fake")
    monkeypatch.setattr(settings, "WAIT_SECONDS", {"fake": 0})
    servers = served(monkeypatch, Mock(side_effect=httpx2.ConnectError(MARKER)))
    with pytest.raises(TimeoutError):
        asyncio.run(run.submit(settings.JOB_FILE.read_bytes()))
    # `submissions 0` would allow another run, and the job may be there.
    assert capsys.readouterr().out == "submitting\n"
    assert run.record["failed_looks"] == {"ConnectError": 1} and len(servers) == 1


async def inline(fn: Callable[..., Any], *args: Any) -> Any:
    return fn(*args)


Read = Callable[[Any, UUID], Awaitable[tuple[Job, list[Step]]]]
FIRST = JobView.model_validate(job())
NO_API = Api(Mock(), Mock())
WON = replace(job(), status=JobStatus.SUCCEEDED, takeovers=1, lease_epoch=2)
KEY = secrets.token_urlsafe(32)
PAUSES = ("POLL_SECONDS", "SLOW_POLL_SECONDS", "GONE_SECONDS")


def remove_fails(path: Path, ignore_errors: bool = False) -> None:
    """`shutil.rmtree` of a folder that cannot be removed."""
    if not ignore_errors:
        raise OSError(MARKER)


def stage(monkeypatch: pytest.MonkeyPatch) -> tuple[watch.Run, set[str]]:
    """A watched job that runs on worker "one" until that is killed, then ends on "two".

    Returns the run and the names of the running workers. A lease owner is its
    worker's name. After the kill two looks still find the job as it was.
    """
    running = {"one", "two"}
    workers = Mock(spec=Workers, env={"CLAUDE_API_KEY": KEY})
    workers.names.side_effect = lambda **_: sorted(running)
    workers.holding.side_effect = lambda owner: owner
    workers.kill_one.side_effect = running.discard
    after = iter([job(), job()])

    async def read(engine: Any, job_id: UUID) -> tuple[Job, list[Step]]:
        if "one" in running:
            return job(), steps()[:4]
        found = next(after, WON)
        return found, steps() if found is WON else steps()[:4]

    monkeypatch.setattr(watch, "read", read)
    monkeypatch.setattr(watch, "to_thread", inline)
    monkeypatch.setattr(watch, "snapshot", Mock(return_value=(7, b"x")))
    monkeypatch.setattr(watch, "hold", lambda *_: MagicMock(poll=lambda: None))
    monkeypatch.setattr(watch, "held_bytes", lambda _: b"")
    monkeypatch.setattr(watch, "containers_left", lambda _: 0)
    monkeypatch.setattr(watch, "ended_at", lambda _: NOW + timedelta(seconds=10))
    for name in PAUSES:
        monkeypatch.setattr(settings, name, 0)
    return watch.Run(workers, "fake"), running


def watched(run: watch.Run) -> None:
    """To the job's end. A watch that does not get there fails here."""
    asyncio.run(asyncio.wait_for(run.watch(NO_API, FIRST, time.monotonic() + 5), 10))
    assert run.record["end"]["status"] == "succeeded"
    assert not run.record["errors"]


KILL = r.Kill(
    count=1,
    epoch=1,
    answered_seq=3,
    request_seq=4,
    report_bytes=7,
    session_bytes=1,
    lease_left=20,
    in_flight=True,
    intents=0,
    limits_kept=True,
)
# What it does not say before the kill is confirmed.
AFTERWARDS = ("lease_left", "in_flight", "intents", "limits_kept")


def test_looks_slow_down_after_the_kill_and_containers_get_five_seconds_to_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pauses = (settings.POLL_SECONDS, settings.SLOW_POLL_SECONDS, settings.GONE_SECONDS)
    run, running = stage(monkeypatch)
    for name, value in zip(PAUSES, pauses, strict=True):
        monkeypatch.setattr(settings, name, value)
    order: list[object] = []

    async def sleep(seconds: float) -> None:
        order.append(seconds)

    def kill_one(name: str) -> None:
        order.append(name)
        running.discard(name)

    def left(job_id: UUID) -> int:
        order.append(job_id)
        return 0

    workers: Any = run.workers
    workers.kill_one.side_effect = kill_one
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(watch, "containers_left", left)
    # The first look finds no report yet.
    looks = itertools.chain([(0, b"")], itertools.repeat((7, b"x")))
    monkeypatch.setattr(watch, "snapshot", lambda *_: next(looks))
    watched(run)
    assert order == [0.2, "one", 1.0, 1.0, 1.0, 5, JOB]


def test_looks_are_fast_again_once_the_forge_has_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    pauses = (settings.POLL_SECONDS, settings.SLOW_POLL_SECONDS)
    run, _ = stage(monkeypatch)
    for name, value in zip(PAUSES, pauses, strict=False):
        monkeypatch.setattr(settings, name, value)
    asleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", asleep)
    second = replace(job(), lease_owner="two", lease_epoch=2)
    # The look with the kill reads twice. Then the push is asked for, and answered.
    seen = [steps()[:4], steps()[:4], steps()[:10], steps()[:11], steps()[:12]]
    states = [*[(job(), each) for each in seen[:2]], *[(second, each) for each in seen[2:]]]
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=[*states, (WON, steps())]))
    watched(run)
    assert [each.args[0] for each in asleep.await_args_list] == [1.0, 1.0, 0.2, 0.2, 0]


def test_a_job_that_never_ends_is_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = stage(monkeypatch)
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=ValueError(MARKER)))
    monkeypatch.setattr(watch, "time", Mock(monotonic=Mock(side_effect=[0, 1, 2])))
    with pytest.raises(TimeoutError):
        asyncio.run(run.watch(NO_API, FIRST, 2))
    assert run.record["failed_looks"] == {"ValueError": 2}
    assert not run.record["errors"] and "end" not in run.record


@pytest.mark.parametrize("stuck", [1, 2])
def test_a_database_read_without_an_answer_is_a_failed_look(
    stuck: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = stage(monkeypatch)
    whole: Read = vars(watch)["read"]
    reads = []

    async def read(engine: Any, job_id: UUID) -> tuple[Job, list[Step]]:
        reads.append(job_id)
        if len(reads) == stuck:  # the look's own read, or the one before the kill
            await asyncio.Event().wait()
        return await whole(engine, job_id)

    assert settings.READ_SECONDS == 60
    monkeypatch.setattr(settings, "READ_SECONDS", 0.05)
    monkeypatch.setattr(watch, "read", read)
    watched(run)
    assert run.record["failed_looks"] == {"TimeoutError": 1}
    assert run.record["kill"] == KILL


def test_a_failed_count_of_containers_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = stage(monkeypatch)
    count = Mock(side_effect=[OSError(MARKER), OSError(MARKER), 0])
    monkeypatch.setattr(watch, "containers_left", count)
    watched(run)
    assert run.record["end"]["containers_left"] == 0
    assert count.call_count == settings.TRIES == 3


@pytest.mark.parametrize(
    ("limit", "late", "left", "pauses"),
    [
        (120, 0, [120, 113, 106], 2),
        (7, 0, [7], 0),  # The pause alone would use up the limit.
        # A busy host wakes the pause late. The second try begins in time, or not at all.
        (120, 112, [120, 1], 1),
        (120, 113, [120], 1),
    ],
)
def test_no_try_begins_after_the_limit(
    limit: int, late: int, left: list[int], pauses: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert settings.TRY_PAUSE_SECONDS == 0  # in every other test here
    assert settings.TRY_WITHIN_SECONDS == 120
    monkeypatch.setattr(settings, "TRY_PAUSE_SECONDS", 7)
    monkeypatch.setattr(settings, "TRY_WITHIN_SECONDS", limit)
    now, paused = [0], []
    monkeypatch.setattr(time_limit, "time", Mock(monotonic=lambda: now[0]))

    def pause(seconds: int) -> None:
        paused.append(seconds)
        now[0] += seconds + late

    monkeypatch.setattr(watch, "time", Mock(sleep=pause))
    asked = []

    def ask(value: int) -> None:
        asked.append((value, rest()))  # The commands of a try share the limit too.
        raise OSError(MARKER)

    with pytest.raises(OSError, match=MARKER):
        watch.tried(ask, 1)
    assert (asked, paused) == ([(1, each) for each in left], [7] * pauses)


def test_the_commands_of_one_look_share_its_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = stage(monkeypatch)
    workers: Any = run.workers
    left: dict[str, list[float]] = {}

    def timed(name: str, answer: Callable[..., Any]) -> Callable[..., Any]:
        def ask(*args: Any, **chosen: Any) -> Any:
            left.setdefault(name, []).append(rest())
            return answer(*args, **chosen)

        return ask

    for name in ("names", "holding", "kill_one"):
        each = getattr(workers, name)
        each.side_effect = timed(name, each.side_effect)
    monkeypatch.setattr(watch, "snapshot", timed("snapshot", lambda *_: (7, b"x")))
    watched(run)
    assert set(left) == {"names", "holding", "kill_one", "snapshot"}
    assert max(itertools.chain(*left.values())) <= settings.READ_SECONDS == 60


def test_kill_needs_every_condition() -> None:
    running, pending = job(), steps()[:4]
    assert watch.can_kill(running, pending, 1, b"x")
    assert not watch.can_kill(replace(running, status=JobStatus.QUEUED), pending, 1, b"x")
    assert not watch.can_kill(replace(running, lease_epoch=2), pending, 1, b"x")
    assert not watch.can_kill(running, pending, 0, b"x")
    assert not watch.can_kill(running, pending, 1, b"")
    assert not watch.can_kill(running, pending[:-1], 1, b"x")
    intent = step(0, StepKind.TOOL_INTENT)
    assert not watch.can_kill(running, [intent, *pending], 1, b"x")
    answer = step(5, StepKind.MODEL_RESPONSE, request=4)
    assert not watch.can_kill(running, [*pending, answer], 1, b"x")
    # An earlier claim that only started its container leaves the kill possible.
    second, own = replace(running, lease_epoch=2), [replace(s, lease_epoch=2) for s in pending]
    assert watch.can_kill(second, [pending[0], *own], 1, b"x")
    assert not watch.can_kill(second, [*pending[:2], *own], 1, b"x")


@pytest.mark.parametrize(
    "fault", ["none", "refused", "no answer", "lost list", "lost end", "lost read"]
)
def test_one_fault_around_the_kill_still_leaves_one_recorded_kill(
    fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, running = stage(monkeypatch)
    workers: Any = run.workers
    left, sent, written = [fault], [], []

    def fails(name: str) -> bool:
        return left == [name] and bool(left.pop())

    def kill_one(name: str) -> None:
        sent.append(name)
        written.append({**run.record["kill"]})
        if fails("refused"):
            raise subprocess.CalledProcessError(1, "docker")
        running.discard(name)
        if fails("no answer"):
            raise subprocess.TimeoutExpired("docker", 90)

    def names(**_: Any) -> list[str]:
        if "one" not in running and fails("lost list"):
            raise subprocess.TimeoutExpired("docker", 90)
        return sorted(running)

    def ended_at(worker: str) -> datetime:
        assert worker == "one"
        if fails("lost end"):
            raise subprocess.TimeoutExpired("docker", 90)
        return NOW + timedelta(seconds=10)

    whole: Read = vars(watch)["read"]

    async def read(engine: Any, job_id: UUID) -> tuple[Job, list[Step]]:
        if "one" not in running and fails("lost read"):
            raise ConnectionResetError
        return await whole(engine, job_id)

    workers.kill_one.side_effect, workers.names.side_effect = kill_one, names
    monkeypatch.setattr(watch, "read", read)
    monkeypatch.setattr(watch, "ended_at", ended_at)
    watched(run)
    # A refused kill is sent again, to the same worker. No other one is.
    assert sent == ["one"] * (2 if fault == "refused" else 1)
    known = {k: v for k, v in KILL.items() if k not in AFTERWARDS}
    assert written == [{**known, "count": 0}] * len(sent)
    assert run.record["kill"] == KILL
    assert sum(run.record["failed_looks"].values()) == (fault != "none")


def test_a_kill_after_the_lease_ran_out_hits_a_former_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = stage(monkeypatch)
    whole: Read = vars(watch)["read"]
    until = iter([NOW, NOW + timedelta(seconds=9)])  # The last read before the kill counts.

    async def read(engine: Any, job_id: UUID) -> tuple[Job, list[Step]]:
        found, listed = await whole(engine, job_id)
        return replace(found, lease_expires_at=next(until, NOW + timedelta(hours=1))), listed

    monkeypatch.setattr(watch, "read", read)
    watched(run)
    assert run.record["kill"] == {**KILL, "lease_left": -1}


def test_no_kill_is_sent_without_the_end_of_the_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = stage(monkeypatch)
    workers: Any = run.workers
    open_job = replace(job(), lease_expires_at=None)
    states = [(open_job, steps()[:4])] * 2 + [(WON, steps())]
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=states))
    watched(run)
    assert not workers.kill_one.called and "kill" not in run.record


@pytest.mark.parametrize(
    ("shown", "ended"),
    [
        ("2026-12-22T14:00:05.123456789Z\n", datetime(2026, 12, 22, 14, 0, 5, 123456, UTC)),
        ("2026-12-22T14:00:05.5Z\n", datetime(2026, 12, 22, 14, 0, 5, 500000, UTC)),
        ("0001-01-01T00:00:00Z\n", datetime(1, 1, 1, tzinfo=UTC)),  # It still runs.
    ],
)
def test_docker_says_when_the_worker_ended(
    shown: str, ended: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = Mock(return_value=shown)
    monkeypatch.setattr(watch, "docker_cli", docker)
    assert watch.ended_at("one") == ended
    docker.assert_called_once_with("inspect", "--format", "{{.State.FinishedAt}}", "one")


def test_a_kill_is_still_confirmed_once_the_job_has_ended(monkeypatch: pytest.MonkeyPatch) -> None:
    run, running = stage(monkeypatch)
    workers: Any = run.workers
    left: list[float] = []

    def kill_one(name: str) -> None:
        running.discard(name)
        workers.names.side_effect = subprocess.TimeoutExpired("docker", 90)

    def names(**_: Any) -> list[str]:
        left.append(rest())
        return sorted(running)

    async def read(engine: Any, job_id: UUID) -> tuple[Job, list[Step]]:
        if "one" in running:
            return job(), steps()[:4]
        workers.names.side_effect = names
        return WON, steps()

    workers.kill_one.side_effect = kill_one
    monkeypatch.setattr(watch, "read", read)
    watched(run)
    assert run.record["kill"] == KILL
    assert run.record["failed_looks"] == {"TimeoutExpired": 1}
    assert 0 < min(left) <= max(left) <= settings.READ_SECONDS


def test_a_refused_kill_is_never_sent_to_the_next_holder(monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = stage(monkeypatch)
    workers: Any = run.workers
    workers.kill_one.side_effect = subprocess.CalledProcessError(1, "docker")
    second = replace(job(), lease_owner="two", lease_epoch=2)
    moved = [*steps()[:5], request(6, 2)]
    # Two reads for the look with the kill, then the job has moved on.
    states = [(job(), steps()[:4])] * 2 + [(second, moved)] * 2 + [(WON, steps())]
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=states))
    watched(run)
    workers.kill_one.assert_called_once_with("one")
    assert run.holder == "one"
    assert run.record["kill"]["count"] == 0 and "limits_kept" not in run.record["kill"]


def test_the_kill_follows_the_job_past_a_claim_without_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, running = stage(monkeypatch)
    workers: Any = run.workers
    second = replace(job(), lease_owner="two", lease_epoch=2)
    own = [replace(s, seq=s.seq + 10, lease_epoch=2) for s in steps()[:4]]
    own[2].payload["request"] = 12
    then = [steps()[0], *own]
    states = [(job(), steps()[:1])] + [(second, then)] * 3 + [(WON, then)]
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=states))
    watched(run)
    workers.kill_one.assert_called_once_with("two")
    assert running == {"one"}
    snapshot: Any = watch.snapshot
    assert [call.args[0] for call in snapshot.call_args_list] == ["two", "one", "one"]
    assert run.record["kill"] == {**KILL, "epoch": 2, "answered_seq": 13, "request_seq": 14}


def test_the_last_worker_is_read_and_never_killed(monkeypatch: pytest.MonkeyPatch) -> None:
    run, running = stage(monkeypatch)
    workers: Any = run.workers
    running.discard("two")
    states = [(job(), steps()[:4])] * 2 + [(WON, steps())]
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=states))
    watched(run)
    assert not workers.kill_one.called
    assert run.sessions == {str(JOB): b"x"}


def test_kill_rechecks_owner_once_and_reads_again(monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = stage(monkeypatch)
    workers: Any = run.workers
    # Then a whole answer with a tool, one that broke off, whose tool call the coding agent
    # never got, and one in words.
    whole, broken = ({**steps()[2].payload, "request": seq} for seq in (4, 6))
    broken.update(cut=True, withheld=True)
    run.steps = [
        *steps()[:4],
        step(5, StepKind.MODEL_RESPONSE, **whole),
        request(6),
        step(7, StepKind.MODEL_RESPONSE, **broken),
        request(8),
        step(9, StepKind.MODEL_RESPONSE, request=8, status=200, content=[{"type": "text"}]),
        request(10),
    ]
    changed = replace(job(), lease_owner="different")
    renewed = replace(job(), lease_epoch=2)  # the same worker, in another claim
    late = [
        (changed, run.steps),
        (renewed, run.steps),
        (job(), [*run.steps, step(11, StepKind.MODEL_RESPONSE, request=10)]),
        (job(), [*run.steps, step(11, StepKind.TOOL_INTENT)]),
    ]
    read = AsyncMock(side_effect=[*late, (job(), run.steps)])
    monkeypatch.setattr(watch, "read", read)
    for _ in late:
        asyncio.run(run.observe(NO_API, job()))
        assert not workers.kill_one.called and "kill" not in run.record
    asyncio.run(run.observe(NO_API, job()))
    workers.kill_one.assert_called_once_with("one")
    snapshot: Any = watch.snapshot
    snapshot.assert_called_with("two", JOB, str(JOB))
    kill = run.record["kill"]
    assert (kill["answered_seq"], kill["request_seq"]) == (5, 10)
    # The first worker's own call came before the kill reached it. The next one already works.
    called = (step(12, StepKind.TOOL_INTENT), step(13, StepKind.TOOL_INTENT, 2))
    run.steps = [*run.steps, step(11, StepKind.MODEL_RESPONSE, request=10), *called]
    run.after_kill(replace(job(), token_budget=1), FIRST)
    assert not kill["in_flight"] and not kill["limits_kept"]
    assert kill["intents"] == 1
    assert read.await_count == 5
    assert not run.record["errors"]
    for _ in range(2):  # Another owner within one claim is an error, noted once.
        asyncio.run(run.observe(NO_API, changed))
    assert run.record["errors"] == [("owner", "Changed")]


def test_the_last_copy_of_the_newest_session_that_is_not_empty_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = stage(monkeypatch)
    whole: Read = vars(watch)["read"]
    earlier = step(0, StepKind.CONTAINER_STARTED, session_id=str(OTHER))

    async def read(engine: Any, job_id: UUID) -> tuple[Job, list[Step]]:
        found, listed = await whole(engine, job_id)
        return found, [earlier, *listed]

    monkeypatch.setattr(watch, "read", read)
    # A look can fall between the job's end and the read of its status.
    copies = itertools.chain([(7, b"x"), (7, b"xy")], itertools.repeat((0, b"")))
    monkeypatch.setattr(watch, "snapshot", lambda *_: next(copies))
    watched(run)
    assert run.sessions == {str(JOB): b"xy"}


@pytest.mark.parametrize("last", ["whole", "empty", "older", "failed"])
def test_what_the_held_file_has_at_the_jobs_end_replaces_only_less(
    last: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = stage(monkeypatch)
    run.partial = tmp_path / "partial"
    sealed = Mock()
    monkeypatch.setattr(export, "partial", sealed)
    monkeypatch.setattr(watch, "snapshot", Mock(return_value=(7, b"xy")))
    process = MagicMock(poll=lambda: None)
    hold = Mock(return_value=process)
    left: list[float] = []

    def held_bytes(reader: Any) -> bytes:
        assert reader is process
        left.append(rest())
        if last == "failed":
            raise subprocess.TimeoutExpired("docker", 60)
        return {"whole": b"xyz", "empty": b"", "older": b"x"}[last]

    monkeypatch.setattr(watch, "hold", hold)
    monkeypatch.setattr(watch, "held_bytes", held_bytes)
    watched(run)
    hold.assert_called_once_with("two", JOB, str(JOB))
    assert len(left) == 1 and left[0] <= settings.READ_SECONDS
    kept = b"xyz" if last == "whole" else b"xy"
    assert run.sessions == {str(JOB): kept}
    assert sealed.call_args.args[0]["session-0.jsonl"] == kept  # also in the last sealed copy
    assert run.record["failed_looks"] == ({"TimeoutExpired": 1} if last == "failed" else {})


@pytest.mark.parametrize("status", [JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED])
def test_the_last_lines_are_kept_though_the_workspace_goes_with_the_job(
    status: JobStatus, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stand_in = (watch.snapshot, watch.hold, watch.held_bytes)
    run, running = stage(monkeypatch)
    for name, whole in zip(("snapshot", "hold", "held_bytes"), stand_in, strict=True):
        monkeypatch.setattr(watch, name, whole)
    root, opened = tmp_path / "workspaces", tmp_path / "opened"
    session = root / str(JOB) / ".home/.claude/projects/-workspace" / f"{JOB}.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text("first\n")
    (root / str(JOB) / "report.pl").write_text("print 1")
    # The reader says when it has the session file open.
    tells = f"""
import os, sys
fstat = os.fstat
def told(fd):
    info = fstat(fd)
    if "waits" in sys.argv and info.st_ino == {session.stat().st_ino}:
        open({str(opened)!r}, "w").close()
    return info
os.fstat = told
"""
    here(monkeypatch, root, tells, worker="two")
    cancelled = status == JobStatus.CANCELLED
    if cancelled:  # The look before the last one has the calls that reach it.
        monkeypatch.setattr(settings, "COST_STOP_USD", 0.0001)
    looks = iter(["running"])

    async def read(engine: Any, job_id: UUID) -> tuple[Job, list[Step]]:
        if "one" in running:
            return job(), steps()[:4]
        if next(looks, None):
            until = time.monotonic() + 20
            while not opened.exists():
                assert time.monotonic() < until, "the reader never opened the session file"
                await asyncio.sleep(0.01)
            monkeypatch.setattr(watch, "snapshot", Mock(return_value=(0, b"")))
            return job(), steps()
        with session.open("a") as file:
            file.write("last\n")
        remove_workspace(root, JOB)
        assert not session.exists()
        return replace(WON, status=status), steps()

    monkeypatch.setattr(watch, "read", read)
    post = AsyncMock(return_value=Mock())
    try:
        asyncio.run(run.watch(Api(Mock(post=post), Mock()), FIRST, time.monotonic() + 30))
    finally:
        run.release()
    assert run.record["end"]["status"] == status.value
    assert post.await_count == run.record["cost"]["stopped"] == cancelled
    assert run.sessions == {str(JOB): b"first\nlast\n"}
    assert not run.record["failed_looks"] and not run.record["errors"]


def test_the_session_file_is_held_anew_for_each_container_and_after_a_reader_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = stage(monkeypatch)
    ended = [MagicMock(poll=Mock(return_value=None)) for _ in range(3)]
    hold = Mock(side_effect=ended)
    monkeypatch.setattr(watch, "hold", hold)
    run.reader = "two"
    first, *_, second = steps()[:5]
    found = Mock(return_value=(0, b""))
    monkeypatch.setattr(watch, "snapshot", found)
    run.steps = [first]
    asyncio.run(run.copy(JOB))
    assert not hold.called  # The file is not there yet.
    found.return_value = (7, b"x")
    for _ in range(2):
        asyncio.run(run.copy(JOB))
    assert hold.call_count == 1
    ended[0].poll.return_value = 1
    asyncio.run(run.copy(JOB))
    assert hold.call_count == 2 and ended[0].kill.called
    run.steps = [first, second]
    asyncio.run(run.copy(JOB))
    assert hold.call_count == 3 and ended[1].kill.called and not ended[2].kill.called


def test_a_file_that_cannot_be_held_fails_a_look_and_not_the_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = stage(monkeypatch)
    monkeypatch.setattr(watch, "hold", Mock(side_effect=OSError(MARKER)))
    watched(run)
    assert run.record["kill"] == KILL and run.sessions == {str(JOB): b"x"}
    assert set(run.record["failed_looks"]) == {"OSError"}


@pytest.mark.parametrize("ends", [True, False])
def test_the_reader_of_the_held_file_goes_when_the_watch_ends(
    ends: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = stage(monkeypatch)
    run.record["submission"] = good()["submission"]
    process = subprocess.Popen(  # It waits for its input to end.
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    run.held = process

    async def watch_job(*_: Any) -> None:
        if not ends:
            raise TimeoutError

    monkeypatch.setattr(run, "watch", watch_job)
    with nullcontext() if ends else pytest.raises(TimeoutError):
        asyncio.run(run.find(listing(JOB), Mock(), NOW, time.monotonic() + 5))
    assert process.returncode is not None and run.held is None


def test_a_job_that_nobody_was_seen_to_hold_is_not_copied(monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = stage(monkeypatch)
    monkeypatch.setattr(watch, "read", AsyncMock(return_value=(WON, steps())))
    held_bytes = Mock()
    monkeypatch.setattr(watch, "held_bytes", held_bytes)
    watched(run)
    snapshot: Any = watch.snapshot
    assert not snapshot.called and not held_bytes.called
    assert not run.sessions and not run.record["failed_looks"]


# `steps` reports 108.2 millionths of a dollar and leaves 620 uncertain.
@pytest.mark.parametrize(
    ("limit", "usd"), [("COST_STOP_USD", 0.0001), ("COST_STOP_TOTAL_USD", 0.0007)]
)
def test_look_error_then_cost_stop_still_watches_to_final(
    limit: str, usd: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(watch, "to_thread", inline)
    run = watch.Run(Mock(spec=Workers), "fake")
    final = replace(job(), status=JobStatus.CANCELLED, error=MARKER)
    read = AsyncMock(side_effect=[ValueError(MARKER), (job(), steps()), (final, steps())])
    monkeypatch.setattr(watch, "read", read)
    monkeypatch.setattr(settings, limit, usd)
    monkeypatch.setattr(settings, "GONE_SECONDS", 0)
    monkeypatch.setattr(settings, "POLL_SECONDS", 0)
    monkeypatch.setattr(watch, "containers_left", lambda _: 0)
    api = Api(Mock(post=AsyncMock(return_value=Mock())), Mock())
    asyncio.run(run.watch(api, JobView.model_validate(job()), time.monotonic() + 5))
    assert run.record["failed_looks"] == {"ValueError": 1}
    assert not run.record["errors"]
    assert run.record["end"]["status"] == "cancelled"
    assert run.record["cost"]["stopped"]
    assert read.await_count == 3
    assert isinstance(api.client.post, AsyncMock)
    api.client.post.assert_awaited_once_with(f"/jobs/{JOB}/cancel")


def test_a_run_below_both_cost_stops_is_not_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = stage(monkeypatch)
    monkeypatch.setattr(settings, "COST_STOP_USD", 0.00011)
    monkeypatch.setattr(settings, "COST_STOP_TOTAL_USD", 0.00073)
    # The first look has all calls: 108.2 millionths, and 728.2 with the uncertain ones.
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=[(job(), steps()), (WON, steps())]))
    post = AsyncMock(return_value=Mock())
    asyncio.run(run.watch(Api(Mock(post=post), Mock()), FIRST, time.monotonic() + 5))
    assert run.record["end"]["status"] == "succeeded"
    assert not post.called and not run.record["cost"]["stopped"]


def test_a_refused_cancel_is_asked_again_and_an_accepted_one_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = stage(monkeypatch)
    final = replace(job(), status=JobStatus.CANCELLED)
    states = [*[(job(), steps())] * 3, (final, steps())]
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=states))
    monkeypatch.setattr(settings, "COST_STOP_USD", 0.0001)
    observe = AsyncMock()
    monkeypatch.setattr(run, "observe", observe)
    refused = Mock(raise_for_status=Mock(side_effect=ValueError(MARKER)))
    post = AsyncMock(side_effect=[refused, Mock(), Mock()])
    asyncio.run(run.watch(Api(Mock(post=post), Mock()), FIRST, time.monotonic() + 5))
    assert [each.args for each in post.await_args_list] == [(f"/jobs/{JOB}/cancel",)] * 2
    observe.assert_awaited_once()  # The job runs on until the cancel is accepted.
    assert run.record["cost"]["stopped"] and run.record["end"]["status"] == "cancelled"
    assert run.record["failed_looks"] == {"ValueError": 1}


def test_an_accepted_cancel_is_in_the_record_when_every_later_look_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = stage(monkeypatch)
    states = itertools.chain([(job(), steps())], itertools.repeat(ConnectionResetError()))
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=states))
    monkeypatch.setattr(settings, "COST_STOP_USD", 0.0001)
    monkeypatch.setattr(watch, "time", Mock(monotonic=Mock(side_effect=itertools.count())))
    post = AsyncMock(return_value=Mock())
    with pytest.raises(TimeoutError):
        asyncio.run(run.watch(Api(Mock(post=post), Mock()), FIRST, 9))
    post.assert_awaited_once()
    assert run.record["cost"]["stopped"] and "end" not in run.record


def test_a_cancel_has_the_time_of_a_whole_read(monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = stage(monkeypatch)
    states = [(job(), steps()), (WON, steps())]
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=states))
    monkeypatch.setattr(settings, "COST_STOP_USD", 0.0001)
    given: list[float | None] = []

    async def post(_: str) -> Mock:
        given.append(limits.call_args.args[0])
        return Mock()

    limits = Mock(side_effect=asyncio.timeout)
    monkeypatch.setattr(asyncio, "timeout", limits)
    asyncio.run(run.watch(Api(Mock(post=post), Mock()), FIRST, time.monotonic() + 20))
    assert given == [settings.READ_SECONDS]


def test_a_cancel_without_an_answer_does_not_hold_up_the_watch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = stage(monkeypatch)
    states = [(job(), steps()), (WON, steps())]
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=states))
    monkeypatch.setattr(settings, "COST_STOP_USD", 0.0001)
    monkeypatch.setattr(settings, "READ_SECONDS", 0.2)
    post = Mock(side_effect=lambda _: asyncio.sleep(30))
    begun = time.monotonic()
    asyncio.run(run.watch(Api(Mock(post=post), Mock()), FIRST, begun + 20))
    assert time.monotonic() - begun < 10
    assert run.record["end"]["status"] == "succeeded"
    assert run.record["failed_looks"] == {"TimeoutError": 1}


def test_a_cancel_whose_answer_was_lost_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = stage(monkeypatch)
    final = replace(job(), status=JobStatus.CANCELLED)
    states = [(job(), steps()), (final, steps())]
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=states))
    monkeypatch.setattr(settings, "COST_STOP_USD", 0.0001)
    post = AsyncMock(side_effect=httpx2.ReadTimeout("lost"))
    asyncio.run(run.watch(Api(Mock(post=post), Mock()), FIRST, time.monotonic() + 5))
    assert run.record["cost"]["stopped"] and run.record["end"]["status"] == "cancelled"
    post.assert_awaited_once()


def test_an_ended_job_is_not_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = stage(monkeypatch)
    monkeypatch.setattr(watch, "read", AsyncMock(return_value=(WON, steps())))
    monkeypatch.setattr(settings, "COST_STOP_USD", 0.0001)
    post = AsyncMock(return_value=Mock())
    asyncio.run(run.watch(Api(Mock(post=post), Mock()), FIRST, time.monotonic() + 5))
    assert not post.called and not run.record["cost"]["stopped"]
    assert run.record["end"]["status"] == "succeeded"


@pytest.mark.parametrize("change", [{"token_budget": 1}, {"deadline": NOW}])
def test_a_limit_that_changed_for_one_look_shows_at_the_end(
    change: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = stage(monkeypatch)
    open_call = steps()[:4]
    # Two reads for the look with the kill, one with another limit, and one as it was.
    states = [(job(), open_call)] * 2 + [(replace(job(), **change), open_call), (job(), open_call)]
    monkeypatch.setattr(watch, "read", AsyncMock(side_effect=[*states, (WON, steps())]))
    watched(run)
    assert not run.record["kill"]["limits_kept"] and not run.record["end"]["limits_kept"]
    assert not run.record["failed_looks"]


def test_an_answer_the_rules_cannot_read_does_not_hide_the_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(watch, "to_thread", inline)
    run = watch.Run(Workers("database", {}, ""), "fake")
    final = replace(job(), status=JobStatus.SUCCEEDED)
    monkeypatch.setattr(watch, "read", AsyncMock(return_value=(final, steps())))
    monkeypatch.setattr(watch, "calls", Mock(side_effect=KeyError(MARKER)))
    monkeypatch.setattr(settings, "GONE_SECONDS", 0)
    monkeypatch.setattr(watch, "containers_left", lambda _: 0)
    asyncio.run(run.watch(Api(Mock(), Mock()), JobView.model_validate(job()), time.monotonic() + 5))
    assert run.record["end"]["status"] == "succeeded"
    assert run.record["failed_looks"] == {"KeyError": 2}  # the counts, and the line of them


@pytest.mark.parametrize("left", [3, None], ids=["counted", "failed"])
def test_the_end_is_what_the_job_and_its_last_container_left(
    left: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = stage(monkeypatch)
    # The first deadline passed at the last step. A later one of the job does not make up for it.
    late = NOW + timedelta(seconds=90)
    first = JobView.model_validate(replace(job(), deadline=late))
    final = replace(job(), status=JobStatus.FAILED, takeovers=2, tokens_used=30, token_budget=2000)
    lost = dict(exit_code=0, is_error=False, oom_killed=False)
    last = dict(exit_code=137, is_error=True, oom_killed=True)
    ends = [
        step(1, StepKind.CONTAINER_ENDED, **lost),
        replace(step(2, StepKind.CONTAINER_ENDED, 2, **last), created_at=late),
    ]
    monkeypatch.setattr(watch, "read", AsyncMock(return_value=(final, ends)))
    count = Mock(side_effect=OSError(MARKER)) if left is None else Mock(return_value=left)
    monkeypatch.setattr(watch, "containers_left", count)
    asyncio.run(run.watch(NO_API, first, time.monotonic() + 5))
    assert run.record["end"] == dict(
        seconds=90,
        status="failed",
        takeovers=2,
        before_deadline=False,
        limits_kept=False,
        tokens_used=30,
        token_budget=2000,
        containers_left=-1 if left is None else left,
        **last,
    )
    # A count that failed fails the run. It never reads as none left.
    assert run.record["errors"] == ([("containers", "OSError")] if left is None else [])


@pytest.mark.parametrize(("left", "in_time"), [(1, True), (0, False)])
def test_a_success_counts_by_its_last_step_and_not_by_the_look_that_finds_it(
    left: int, in_time: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = stage(monkeypatch)
    # The deadline passed before this look, and `left` seconds after the last step.
    first = JobView.model_validate(replace(job(), deadline=NOW + timedelta(seconds=left)))
    monkeypatch.setattr(watch, "read", AsyncMock(return_value=(WON, steps())))
    monkeypatch.setattr(watch, "datetime", Mock(now=lambda _: NOW + timedelta(hours=2)))
    asyncio.run(run.watch(NO_API, first, time.monotonic() + 5))
    end = run.record["end"]
    assert (end["before_deadline"], end["seconds"]) == (in_time, 0)


@pytest.mark.parametrize(("seconds", "after"), [(60, 1), (0, 2)])
def test_a_line_of_counts_comes_each_minute_after_the_kill_and_at_the_end(
    seconds: int, after: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert settings.PROGRESS_SECONDS == 60
    run, _ = stage(monkeypatch)
    monkeypatch.setattr(settings, "PROGRESS_SECONDS", seconds)
    rates = {name: 1000 * rate for name, rate in settings.USD_PER_MILLION.items()}
    monkeypatch.setattr(settings, "USD_PER_MILLION", rates)
    watched(run)
    counts = "epoch 1 calls 2 tokens 10 reported_usd 0.05 uncertain_usd 0.62 killed"
    end = "epoch 2 calls 4 tokens 10 reported_usd 0.11 uncertain_usd 0.62 killed yes"
    lines = capsys.readouterr().out.splitlines()
    assert lines == [f"{counts} no", *[f"{counts} yes"] * after, end]


def test_the_files_so_far_are_sealed_with_each_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = stage(monkeypatch)
    run.partial = tmp_path / "partial"
    sealed = Mock()
    monkeypatch.setattr(export, "partial", sealed)
    watched(run)
    held = []
    for call in sealed.call_args_list:
        files, *where = call.args
        assert files["session-0.jsonl"] == b"x"
        assert where == [settings.CERTIFICATE, run.partial]
        held.append(len(json.loads(files["steps.json"])))
    # One at the start, one after the kill, and the whole job at its end.
    assert held == [4, 4, len(steps())]


@pytest.mark.parametrize("which", ["key", "token"])
@pytest.mark.parametrize("place", ["steps", "session"])
def test_no_sealed_copy_with_a_secret_stays_and_none_follows(
    which: str, place: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The step can be cut at any time: the workflow uploads the copy that is there."""
    run, _ = stage(monkeypatch)
    run.repository = Forge("owner/name", "a" * 40, secrets.token_hex(20))
    secret = KEY if which == "key" else run.repository.token
    run.partial = tmp_path / "partial"
    sealed: list[bool] = []

    def seal(files: dict[str, bytes], _: Path, folder: Path) -> None:
        sealed.append(any(secret.encode() in data for data in files.values()))
        folder.mkdir(exist_ok=True)

    monkeypatch.setattr(export, "partial", seal)

    async def follow() -> None:
        assert run.partial
        await run.seal(run.partial, None)
        assert run.partial.exists() and not run.leaked
        if place == "steps":
            run.steps = [step(1, StepKind.TOOL_RESULT, content=secret)]
        else:
            run.sessions = {"one": base64.b64encode(b"x" + secret.encode())}
        await run.seal(run.partial, None)
        assert run.leaked and not run.partial.exists()
        run.steps, run.sessions = [], {}
        await run.seal(run.partial, None)
        assert not run.partial.exists()

    asyncio.run(follow())
    assert sealed == [False] and not run.record["failed_looks"]


@pytest.mark.parametrize("place", ["steps", "first", "second"])
def test_every_file_of_a_sealed_copy_is_scanned(
    place: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sealed = Mock()
    monkeypatch.setattr(export, "partial", sealed)
    seen = [step(1, StepKind.TOOL_RESULT, content=KEY if place == "steps" else "")]
    sessions = {
        each: base64.b64encode(KEY.encode() if place == each else b"x")
        for each in ("first", "second")
    }
    assert watch.seal_so_far(seen, sessions, tmp_path / "partial", [KEY])
    sealed.assert_not_called()


def test_a_sealed_copy_that_cannot_be_removed_is_a_failed_look(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = stage(monkeypatch)
    run.steps = [step(1, StepKind.TOOL_RESULT, content=KEY)]
    folder = tmp_path / "partial"
    folder.mkdir()
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", Mock(side_effect=remove_fails))
        asyncio.run(run.seal(folder, None))
    assert run.record["failed_looks"] == {"OSError": 1}
    assert run.leaked and folder.exists()
    run.steps = []
    asyncio.run(run.seal(folder, None))  # The next copy tries the removal again.
    assert not folder.exists()


def test_no_copy_is_sealed_after_an_earlier_one_that_finds_a_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = stage(monkeypatch)
    sealed = Mock()
    monkeypatch.setattr(export, "partial", sealed)

    async def earlier() -> None:
        run.leaked = True

    async def follow() -> None:
        await run.seal(tmp_path / "partial", asyncio.create_task(earlier()))

    asyncio.run(follow())
    sealed.assert_not_called()


def test_a_scan_that_fails_makes_no_sealed_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = stage(monkeypatch)
    sealed = Mock()
    monkeypatch.setattr(export, "partial", sealed)
    monkeypatch.setattr(export, "holds", Mock(side_effect=OSError(MARKER)))
    asyncio.run(run.seal(tmp_path / "partial", None))
    sealed.assert_not_called()
    assert run.record["failed_looks"] == {"OSError": 1}


def test_a_seal_that_fails_is_a_failed_look(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = stage(monkeypatch)
    run.partial = tmp_path / "partial"
    monkeypatch.setattr(export, "partial", Mock(side_effect=OSError(MARKER)))
    watched(run)
    assert run.record["failed_looks"] == {"OSError": 3}


def test_a_slow_seal_holds_up_nothing_and_only_the_last_waits_for_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = stage(monkeypatch)
    monkeypatch.setattr(watch, "to_thread", asyncio.to_thread)
    monkeypatch.setattr(settings, "PROGRESS_SECONDS", 0)
    run.partial = tmp_path / "partial"
    counted, busy = threading.Event(), threading.Lock()
    sealed = []

    def partial(files: dict[str, bytes], *_: Any) -> None:
        alone = busy.acquire(blocking=False)
        sealed.append((alone, counted.wait(3), len(json.loads(files["steps.json"]))))
        time.sleep(0.1)  # A watch that does not wait for the last one has ended by then.
        if alone:
            busy.release()

    def left(_: UUID) -> int:
        counted.set()  # the job has ended, and its containers are counted
        return 0

    monkeypatch.setattr(export, "partial", partial)
    monkeypatch.setattr(watch, "containers_left", left)
    watched(run)
    # The first held up neither a look nor that count. The last one has the job's end.
    assert sealed == [(True, True, 4), (True, True, len(steps()))]


def here(
    monkeypatch: pytest.MonkeyPatch, workspaces: Path, before: str = "", worker: str = "reader"
) -> None:
    """The worker's reads of a workspace run here, on this folder and after the code `before`."""

    def docker_cli(command: str, name: str, _python: str, *args: str) -> str:
        assert (command, name) == ("exec", worker)
        return subprocess.run(  # noqa: S603 - the script under test, without a shell
            [sys.executable, *args], capture_output=True, text=True, check=True, timeout=10
        ).stdout

    docker = f"""
import os, sys
assert sys.argv[1:5] == ["exec", "--interactive", {worker!r}, "python"], sys.argv
os.execv(sys.executable, [sys.executable, *sys.argv[5:]])
"""
    monkeypatch.setattr(claude_code_project, "LOCAL", [sys.executable, "-c", docker])
    monkeypatch.setattr(watch, "docker_cli", docker_cli)
    files = before + watch.FILES.replace("/workspaces", str(workspaces))
    monkeypatch.setattr(watch, "FILES", files)


@pytest.mark.parametrize(
    ("found", "report", "data"),
    [
        ("both", 7, b"{}\n"),
        ("no report", 0, b"{}\n"),
        ("a folder", 0, b"{}\n"),
        ("a pipe", 0, b"{}\n"),
        ("a linked folder", 7, b""),
        ("a link", None, b""),
    ],
)
def test_a_look_into_the_workspace_follows_no_link(
    found: str, report: int | None, data: bytes, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace, away = tmp_path / "workspaces" / str(JOB), tmp_path / "away"
    for root, text in ((workspace, "{}\n"), (away, MARKER)):
        session = root / ".home/.claude/projects/-workspace" / f"{OTHER}.jsonl"
        session.parent.mkdir(parents=True)
        session.write_text(text)
    path = workspace / "report.pl"
    if found == "a folder":
        path.mkdir()
    elif found == "a pipe":
        os.mkfifo(path)
    elif found == "a link":
        path.symlink_to(session)
    elif found != "no report":
        path.write_text("print 1")
    if found == "a linked folder":
        (workspace / ".home").rename(tmp_path / "home")
        (workspace / ".home").symlink_to(away / ".home")

    here(monkeypatch, workspace.parent)
    if report is None:
        with pytest.raises(subprocess.CalledProcessError):  # A failed look, which is counted.
            watch.snapshot("reader", JOB, str(OTHER))
        return
    assert watch.snapshot("reader", JOB, str(OTHER)) == (report, data)
    with pytest.raises(ValueError, match="badly formed"):  # The id becomes part of a path.
        watch.snapshot("reader", JOB, f"../{OTHER}")


@pytest.mark.parametrize("over", [0, 1])
def test_a_session_file_over_32_mib_is_not_read(
    over: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The job sets its size, also without writing it. The last copy stays."""
    session = tmp_path / str(JOB) / ".home/.claude/projects/-workspace" / f"{OTHER}.jsonl"
    session.parent.mkdir(parents=True)
    session.touch()
    size = 32 * 1024 * 1024 + over
    os.truncate(session, size)
    here(monkeypatch, tmp_path)
    report, data = watch.snapshot("reader", JOB, str(OTHER))
    assert (report, len(data)) == (0, 0 if over else size)


def test_a_session_file_that_grows_during_the_read_is_not_read_whole(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session = tmp_path / str(JOB) / ".home/.claude/projects/-workspace" / f"{OTHER}.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text("{}\n")
    # Small when the reader looks at it, then 8 GiB without a block on the disk. Half a GiB
    # of memory is enough for what the reader may take, and not for the file.
    grows = f"""
import os, resource
resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024,) * 2)
fstat = os.fstat
def grown(fd):
    info = fstat(fd)
    os.truncate({str(session)!r}, 8 * 1024 ** 3)
    return info
os.fstat = grown
"""
    here(monkeypatch, tmp_path, grows)
    assert watch.snapshot("reader", JOB, str(OTHER)) == (0, b"")
    assert session.stat().st_size == 8 * 1024**3
    session.unlink()


def test_exited_containers_of_the_job_are_left_containers_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docker = Mock(return_value="one\ntwo\n")
    monkeypatch.setattr(watch, "docker_cli", docker)
    assert watch.containers_left(JOB) == 2
    command, *options = docker.call_args.args
    assert command == "ps" and "--all" in options
    assert {f"label={LABEL}=1", f"label={JOB_LABEL}={JOB}"} <= set(options)


def sent(client: str, *signatures: str, session: str = "ours", status: int = 200) -> dict[str, Any]:
    """One request in the fake provider's log, with these thinking blocks from earlier turns."""
    turns = [
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "", "signature": signature},
                {"type": "tool_use", "id": signature, "name": "Bash", "input": {}},
            ],
        }
        for signature in signatures
    ]
    messages = [{"role": "user", "content": "Build it"}, *turns]
    return {
        "client": client, "session_id": session, "status": status, "body": {"messages": messages},
    }  # fmt: skip


@pytest.mark.parametrize(
    ("after", "kept"),
    [
        (("a", "b", "c"), 3),
        (("a", "b", "c", "d"), 3),
        (("a", "b"), 2),
        (("b", "c"), 0),
        (("a", "x", "c"), 1),
        ((), 0),
    ],
)
def test_thinking_is_compared_between_the_two_requests_around_the_kill(
    after: tuple[str, ...], kept: int
) -> None:
    log = [
        sent("other job", "z", session="theirs"),
        sent("one"),
        sent("one", "a"),
        sent("one", "a", "b", "c"),
        sent("other job", "z", session="theirs", status=400),
        sent("two", *after),
        sent("two", "a", "b", "c", "d"),
    ]
    assert watch.thinking(log, "ours") == {"before": 3, "kept": kept, "refused": 0}
    log[-1]["status"] = 400
    assert watch.thinking(log, "ours")["refused"] == 1
    # The kill was the end of it.
    assert watch.thinking(log[:5], "ours") == {"before": 3, "kept": 0, "refused": 0}
    assert watch.thinking([], "ours") == {"before": 0, "kept": 0, "refused": 0}
