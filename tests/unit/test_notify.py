"""The notification's POST and its setting (ADR 0029), without a database.

The POST goes to the configured address and nowhere else: no redirect is
followed and no proxy from the environment is used. One deadline covers the
whole request, and a stop gives it up.
"""

import asyncio
import contextlib
import dataclasses
import logging
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID

import httpx2
import pytest
from httpx2._urlparse import MAX_URL_LENGTH
from sqlalchemy.dialects import postgresql

from fake_receiver.app import create_app
from fake_receiver.serve import serving
from runtime.config import ConfigError, WorkerConfig
from runtime.logs import configure_logging
from runtime.store.held import QuestionReason
from runtime.store.notify import CLAIM_AHEAD, Due, claim_statement, retry_in
from runtime.worker import notify
from runtime.worker.notify import body, post

WORKER_ENV = {"DATABASE_URL": "postgresql://u:p@h/db", "ANTHROPIC_API_KEY": "k", "MODEL": "m"}
JOB = UUID("01890000-0000-7000-8000-000000000001")
DUE = Due(JOB, 3, QuestionReason.BEFORE_RUN, 1, "create_issue")


def received(url: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = httpx2.get(f"{url}/notifications").json()
    return found


# --- the setting


def test_notify_url_unset_means_no_notifications() -> None:
    assert WorkerConfig.from_env(WORKER_ENV).notify_url is None


@pytest.mark.parametrize(
    "value",
    [
        "http://receiver:8000/notifications",
        "https://hooks.example/T0/B1/abc/",
        "http://receiver/hook?token=abc",
        "http://10.0.0.5:9000",
    ],
)
def test_notify_url_is_kept_exactly_as_given(value: str) -> None:
    """The POST goes to that address: no slash trimmed, the query kept."""
    assert WorkerConfig.from_env({**WORKER_ENV, "NOTIFY_URL": value}).notify_url == value


@pytest.mark.parametrize(
    "value",
    [
        "receiver:8000",
        "ftp://receiver/pw",
        "file:///etc/pw",
        "http://",
        "http:///pw",
        "http://user:pw@receiver",
        "http://pw@receiver",
        "http:user:pw@receiver",
        "http://receiver/hook#pw",
        "http://receiver:port/pw",
        "http://[::1/pw",
        "http://receiver/a pw",
        "http://receiver/\npw",
        "http://999.1.1.1/pw",
    ],
)
def test_a_notify_url_that_cannot_be_used_is_refused_without_repeating_it(value: str) -> None:
    with pytest.raises(ConfigError, match="NOTIFY_URL") as raised:
        WorkerConfig.from_env({**WORKER_ENV, "NOTIFY_URL": value})
    assert "pw" not in str(raised.value)


def test_notify_url_is_not_in_the_settings_repr() -> None:
    config = WorkerConfig.from_env({**WORKER_ENV, "NOTIFY_URL": "http://r/hook?token=secret1"})
    assert "secret1" not in repr(config)


# --- what is sent


def test_the_body_names_job_question_tool_and_reason_and_nothing_else() -> None:
    assert body(DUE) == {
        "id": f"{JOB}:3",
        "job_id": str(JOB),
        "question": 3,
        "tool": "create_issue",
        "reason": "before_run",
    }


def test_the_claims_push_outlasts_the_post_by_2_seconds() -> None:
    """A POST still running when its row comes due again would be sent twice."""
    assert CLAIM_AHEAD.total_seconds() >= notify.POST_WITHIN + 2


def test_tries_after_a_failure_wait_2_4_8_16_then_30_seconds() -> None:
    waits = [retry_in(attempts).total_seconds() for attempts in range(1, 8)]
    assert waits == [2, 4, 8, 16, 30, 30, 30]


# --- the POST


def test_a_post_reaches_the_receiver_with_the_body() -> None:
    async def run() -> tuple[int, list[dict[str, Any]]]:
        async with serving(create_app()) as url:
            status = await post(f"{url}/notifications", DUE)
            return status, await asyncio.to_thread(received, url)

    status, arrivals = asyncio.run(run())
    assert status == 200
    assert [a["body"] for a in arrivals] == [body(DUE)]
    assert arrivals[0]["content_type"] == "application/json"


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_is_not_followed(status: int) -> None:
    """The address called is the configured one. A redirect is a failure, not a hop."""

    async def run() -> tuple[int, list[dict[str, Any]]]:
        async with serving(create_app()) as url:
            await asyncio.to_thread(
                httpx2.post, f"{url}/_fake/answers", json={"answers": [{"status": status}]}
            )
            answered = await post(f"{url}/notifications", DUE)
            return answered, await asyncio.to_thread(received, url)

    answered, arrivals = asyncio.run(run())
    assert answered == status
    assert len(arrivals) == 1


# A relative `Location` as long as a URL may be: it parses alone, and joined
# to the receiver's address it is too long.
UNJOINABLE = "/" + "a" * (MAX_URL_LENGTH - 1)


def a_redirect_then_ok(location: str) -> httpx2.MockTransport:
    """Answers the first POST with a redirect to `location`, every later one with 200."""
    posts = 0

    def answer(request: httpx2.Request) -> httpx2.Response:
        nonlocal posts
        posts += 1
        if posts == 1:
            return httpx2.Response(302, headers={"location": location})
        return httpx2.Response(200)

    return httpx2.MockTransport(answer)


class Rows:
    """Stands for the store: due rows claimed in order, and what was recorded for each."""

    def __init__(self, *due: Due) -> None:
        self.due = list(due)
        self.failed: list[Due] = []
        self.delivered: list[Due] = []

    async def close_settled(self, conn: Any) -> int:
        return 0

    async def claim_due(self, conn: Any) -> Due | None:
        return self.due.pop(0) if self.due else None

    async def record_failed(self, conn: Any, due: Due) -> bool:
        self.failed.append(due)
        return True

    async def record_delivered(self, conn: Any, due: Due) -> bool:
        self.delivered.append(due)
        return True


class Engine:
    @contextlib.asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        yield None


# Too long once joined; an empty host, which the client refuses with a ValueError.
@pytest.mark.parametrize(
    ("location", "failure"), [(UNJOINABLE, "InvalidURL"), ("//:80", "ValueError")]
)
def test_a_redirect_that_cannot_be_read_is_a_failed_post(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, location: str, failure: str
) -> None:
    """The row is recorded as failed, so it gets its backoff, and the next row goes out."""
    first, second = DUE, dataclasses.replace(DUE, question=5)
    rows = Rows(first, second)
    for name in ("close_settled", "claim_due", "record_failed", "record_delivered"):
        monkeypatch.setattr(notify, name, getattr(rows, name))

    delivered = asyncio.run(
        notify.deliver_due(
            Engine(),  # type: ignore[arg-type]
            "http://receiver/notifications",
            asyncio.Event(),
            a_redirect_then_ok(location),
        )
    )

    assert delivered == 1
    assert (rows.failed, rows.delivered) == ([first], [second])
    failures = [r for r in caplog.records if r.getMessage() == "notification not delivered"]
    assert [r.failure for r in failures] == [failure]  # type: ignore[attr-defined]


def test_a_proxy_named_in_the_environment_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    """Through a proxy, the POST would go elsewhere first. Port 9 of 127.0.0.1 answers nothing."""
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    async def run() -> int:
        async with serving(create_app()) as url:
            return await post(f"{url}/notifications", DUE)

    assert asyncio.run(run()) == 200


def test_one_deadline_covers_the_whole_post(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notify, "POST_WITHIN", 0.5)

    async def run() -> float:
        async with serving(create_app()) as url:
            await asyncio.to_thread(
                httpx2.post, f"{url}/_fake/answers", json={"answers": [{"hang": 5}]}
            )
            started = time.monotonic()
            with pytest.raises(TimeoutError):
                await post(f"{url}/notifications", DUE)
            return time.monotonic() - started

    assert asyncio.run(run()) < 2


def test_a_stop_gives_up_a_post_in_flight() -> None:
    """A worker told to stop does not wait for the receiver: the row comes due again."""

    async def run() -> tuple[int | None, float]:
        stop = asyncio.Event()
        async with serving(create_app()) as url:
            await asyncio.to_thread(
                httpx2.post, f"{url}/_fake/answers", json={"answers": [{"hang": 5}]}
            )
            work = asyncio.create_task(post(f"{url}/notifications", DUE))
            asyncio.get_running_loop().call_later(0.3, stop.set)
            started = time.monotonic()
            result = await notify._unless_stopped(stop, work)
            return result, time.monotonic() - started

    result, took = asyncio.run(run())
    assert result is None
    assert took < 2


def test_a_failed_round_is_logged_and_the_loop_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The loop runs in the worker's task group: an error that left it would stop the worker."""
    rounds = 0
    stop = asyncio.Event()

    async def deliver_due(*_: Any) -> int:
        nonlocal rounds
        rounds += 1
        if rounds == 3:
            stop.set()
        raise OSError("the database went away")

    monkeypatch.setattr(notify, "deliver_due", deliver_due)
    asyncio.run(notify.keep_notifying(None, "http://r/", stop, interval=0.01))  # type: ignore[arg-type]
    assert rounds == 3
    assert [r.getMessage() for r in caplog.records].count("notification round failed") == 3


def test_the_answers_body_is_not_read() -> None:
    """A receiver could send more than the worker can hold: here a body without end."""

    async def run() -> tuple[int, float]:
        async with serving(create_app()) as url:
            await asyncio.to_thread(
                httpx2.post, f"{url}/_fake/answers", json={"answers": [{"endless_body": True}]}
            )
            started = time.monotonic()
            status = await post(f"{url}/notifications", DUE)
            return status, time.monotonic() - started

    status, took = asyncio.run(run())
    assert status == 200
    assert took < 2


@pytest.fixture
def logging_as_the_worker() -> Iterator[None]:
    """The worker's logging, put back as it was after the test."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    quieted = logging.getLogger("httpx2").level
    configure_logging()
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    logging.getLogger("httpx2").setLevel(quieted)


class Kept(logging.Handler):
    """Keeps every record the root logger hands it."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.mark.usefixtures("logging_as_the_worker")
def test_a_delivered_posts_address_is_not_logged() -> None:
    """httpx2 logs each answered request with its URL, which can hold a token.

    The records are read as the root logger gets them, under the worker's
    logging setup: a record held back by a logger's level never gets there.
    """
    kept = Kept()
    logging.getLogger().addHandler(kept)

    async def run() -> int:
        async with serving(create_app()) as url:
            status = await post(f"{url}/notifications?key=tokenInQuery", DUE)
        logging.getLogger("runtime.worker").info("posted")
        return status

    assert asyncio.run(run()) == 200
    # The handler sees what the worker logs at INFO.
    assert "posted" in [record.getMessage() for record in kept.records]
    # The receiver serves in this process too, and its access log is its own.
    # The worker runs no uvicorn.
    for record in kept.records:
        if record.name.partition(".")[0] != "uvicorn":
            assert "tokenInQuery" not in record.getMessage(), record.name


def test_a_cancelled_wait_cancels_the_post_too() -> None:
    """A task group that cancels the loop leaves no POST running on its own."""

    async def run() -> bool:
        work = asyncio.create_task(asyncio.sleep(30, result=200))
        waiting = asyncio.create_task(notify._unless_stopped(asyncio.Event(), work))
        await asyncio.sleep(0.1)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        return work.cancelled()

    assert asyncio.run(run())


def test_the_claim_picks_its_row_once_in_a_materialized_query() -> None:
    """Inside an `IN`, a `LIMIT 1 ... SKIP LOCKED` could run again per row and claim several."""
    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    sql = " ".join(str(claim_statement().compile(dialect=dialect)).split())
    picked = sql[: sql.index(" UPDATE notifications ")]
    assert picked.startswith("WITH due AS MATERIALIZED (SELECT")
    assert picked.endswith("LIMIT %(param_1)s::INTEGER FOR UPDATE SKIP LOCKED)")
    assert "FROM due WHERE notifications.job_id = due.job_id" in sql
    assert " IN " not in sql
