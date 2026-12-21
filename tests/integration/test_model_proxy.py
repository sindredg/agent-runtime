"""The model proxy of a `claude_code` claim, over real sockets, against Postgres (ADR 0048).

The proxy runs in the test's event loop with a claim held by hand: a job
claimed in the database, its lease (not renewed), its halt and its fenced
step writer. Upstream is the fake provider, served on a local port. The
client is an HTTP client on a real connection, as the coding agent's CLI is.
"""

import asyncio
import itertools
import json
import socket
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx2
import pytest
import uvicorn
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from fake_provider.app import create_app
from fake_provider.scenario import Scenario, parse_scenario
from runtime.config import ProviderConfig
from runtime.store.engine import sqlalchemy_url
from runtime.store.jobs import Job, claim_job, create_job, get_job
from runtime.store.steps import Step, StepKind
from runtime.worker import model_proxy
from runtime.worker.halt import Halt, HaltReason
from runtime.worker.held_job import HeldJob, StepWriter, read_log
from runtime.worker.lease import Lease
from runtime.worker.model_proxy import (
    CANCEL_TEXT,
    CONNECTIONS,
    DEADLINE_TEXT,
    HEADER_SECONDS,
    PEER_CONNECTIONS,
    PING,
    ROUTE,
    ClaimState,
    ModelProxy,
    Server,
    check_body,
    parse_stream,
    shut,
    start,
)

from .conftest import an_hour_ahead, expire_lease

MODEL = "proxied"
LEASE = timedelta(minutes=5)
# Each line's own wait, well past what its step takes on a loaded runner.
SETTLE_SECONDS = 20


def a_body(max_tokens: int = 100) -> bytes:
    return json.dumps(
        {
            "model": MODEL,
            "max_tokens": max_tokens,
            "stream": True,
            "messages": [{"role": "user", "content": "Say it is done."}],
        }
    ).encode()


def scenario(delay: float) -> Scenario:
    return parse_scenario(
        json.dumps(
            {"turns": [{"content": [{"type": "text", "text": "Done."}], "delay_seconds": delay}]}
        )
    )


@asynccontextmanager
async def serving(app: Any) -> AsyncIterator[int]:
    """Serve `app` on a local port, without signal handlers. Yields the port."""
    sock = socket.create_server(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    if isinstance(app, ModelProxy):
        server = app.server()
    else:
        server = Server(uvicorn.Config(app, lifespan="off", log_config=None, access_log=False))
    task = await start(server, sock)
    try:
        yield port
    finally:
        await shut(server, task)
        sock.close()


@dataclass
class Proxied:
    engine: AsyncEngine
    job: Job
    lease: Lease
    running: HeldJob
    state: ClaimState
    port: int
    fake: str
    client: httpx2.AsyncClient

    async def sent_upstream(self) -> list[dict[str, Any]]:
        answer = await self.client.get(f"{self.fake}/_fake/requests")
        return list(answer.json())

    async def steps(self) -> list[Step]:
        return await read_log(self.engine, self.job.id)

    async def of(self, kind: StepKind) -> list[dict[str, Any]]:
        return [step.payload for step in await self.steps() if step.kind is kind]

    def post(self, body: bytes, token: str | None = None) -> Awaitable[httpx2.Response]:
        return self.client.post(
            f"http://127.0.0.1:{self.port}{ROUTE}",
            content=body,
            headers=self.headers(token),
        )

    def stream(self, body: bytes) -> Any:
        return self.client.stream(
            "POST", f"http://127.0.0.1:{self.port}{ROUTE}", content=body, headers=self.headers()
        )

    def headers(self, token: str | None = None) -> dict[str, str]:
        return {
            "x-api-key": self.state.token if token is None else token,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }


def proxied[T](
    database_url: str,
    body: Callable[[Proxied], Awaitable[T]],
    *,
    delay: float = 0,
    budget: int = 100_000,
    ping_seconds: float = 10,
    fake_scenario: Scenario | None = None,
) -> T:
    """Run `body` with a claim held by hand, its proxy serving, and the fake upstream."""

    async def run() -> T:
        engine = create_async_engine(sqlalchemy_url(database_url), pool_size=5, max_overflow=0)
        try:
            async with engine.begin() as conn:
                await create_job(
                    conn,
                    spec={"prompt": "Build it."},
                    token_budget=budget,
                    deadline=await an_hour_ahead(conn),
                )
                job = await claim_job(conn, worker_id="w1", lease=LEASE)
            assert job is not None
            lease = Lease(job.id, job.lease_epoch, LEASE, claimed_at=time.monotonic())
            running = HeldJob(
                job, lease, Halt(job.id), asyncio.Event(), StepWriter(engine, lease, 0), []
            )
            fake = create_app({MODEL: fake_scenario or scenario(delay)})
            async with serving(fake) as fake_port:
                url = f"http://127.0.0.1:{fake_port}"
                provider = ProviderConfig(
                    api_key="sk-made-up-key", base_url=url, model=MODEL, max_tokens=1
                )
                proxy = ModelProxy(provider, ping_seconds=ping_seconds)
                await proxy.ready()
                state = proxy.register(running, MODEL)
                try:
                    async with (
                        serving(proxy) as port,
                        httpx2.AsyncClient(timeout=SETTLE_SECONDS + 40) as client,
                    ):
                        return await body(
                            Proxied(engine, job, lease, running, state, port, url, client)
                        )
                finally:
                    await state.close(within=SETTLE_SECONDS)
                    proxy.unregister(state)
                    await proxy.aclose()
        finally:
            await engine.dispose()

    return asyncio.run(run())


async def until[T](check: Callable[[], Awaitable[T | None]]) -> T:
    """`check()`'s first value that is not None, within SETTLE_SECONDS."""
    async with asyncio.timeout(SETTLE_SECONDS):
        while True:
            if (value := await check()) is not None:
                return value
            await asyncio.sleep(0.05)


def billed(entry: dict[str, Any]) -> int:
    usage = entry["usage"]
    return int(
        usage["input_tokens"]
        + usage["output_tokens"]
        + usage["cache_creation_input_tokens"]
        + usage["cache_read_input_tokens"]
    )


def test_an_answered_call_is_relayed_with_its_steps_and_tokens(database_url: str) -> None:
    async def body(on: Proxied) -> tuple[httpx2.Response, list[dict[str, Any]], list[Step]]:
        answer = await on.post(a_body())
        return answer, await on.sent_upstream(), await on.steps()

    answer, upstream, steps = proxied(database_url, body)
    assert answer.status_code == 200
    assert answer.headers["content-type"] == "text/event-stream"
    assert b"event: message_stop" in answer.content
    assert len(upstream) == 1
    assert upstream[0]["body"]["max_tokens"] == 100
    request, response = steps
    assert (request.kind, response.kind) == (StepKind.MODEL_REQUEST, StepKind.MODEL_RESPONSE)
    assert response.payload["request"] == request.seq
    assert response.payload["cut"] is False
    assert response.payload["tokens"] == billed(upstream[0])


@pytest.mark.parametrize("arrays", [96, 97], ids=["depth-100", "depth-101"])
def test_stored_tool_content_and_usage_at_the_depth_limit(database_url: str, arrays: int) -> None:
    value: Any = 1
    for _ in range(arrays):
        value = [value]
    block = {"type": "tool_use", "name": "read", "input": {"value": value}}
    turn = {"content": [block], "cache_read_tokens": 2, "cache_creation_tokens": 3}
    fake_scenario = parse_scenario(json.dumps({"turns": [turn]}))
    expected = [{**block, "id": "toolu_fake_proxied_00_00"}]

    async def body(on: Proxied) -> None:
        answer = await on.post(a_body(max_tokens=1000))
        assert answer.status_code == 200
        delivered = parse_stream(answer.content)
        assert delivered.complete
        assert delivered.content == expected
        assert delivered.stop_reason == "tool_use"
        (upstream,) = await on.sent_upstream()
        usage = upstream["usage"]
        assert (usage["cache_read_input_tokens"], usage["cache_creation_input_tokens"]) == (2, 3)
        assert delivered.usage == usage
        request, response = await on.steps()
        assert (request.kind, response.kind) == (StepKind.MODEL_REQUEST, StepKind.MODEL_RESPONSE)
        payload = response.payload
        assert payload["request"] == request.seq
        assert payload["cut"] is False
        assert payload["usage"] == usage
        async with on.engine.connect() as conn:
            job = await get_job(conn, on.job.id)
        assert job is not None
        assert job.tokens_used == payload["tokens"] == billed(upstream)
        if arrays == 96:
            assert payload["content"] == expected
            assert "content_dropped" not in payload
        else:
            assert "content" not in payload
            assert payload["content_dropped"] is True

    proxied(database_url, body, fake_scenario=fake_scenario)


def test_a_stale_token_gets_401_and_nothing_goes_upstream(database_url: str) -> None:
    """The claim's lease epoch moves on in the database; its lease here is never renewed."""

    async def body(on: Proxied) -> tuple[int, int, list[dict[str, Any]], list[Step]]:
        first = await on.post(a_body())
        async with on.engine.begin() as conn:
            await expire_lease(conn, on.job.id)
            taken = await claim_job(conn, worker_id="w2", lease=LEASE)
        assert taken is not None
        assert taken.lease_epoch == on.job.lease_epoch + 1
        second = await on.post(a_body())
        return first.status_code, second.status_code, await on.sent_upstream(), await on.steps()

    first, second, upstream, steps = proxied(database_url, body)
    assert len(upstream) == 1
    assert (first, second) == (200, 401)
    assert [step.kind for step in steps] == [StepKind.MODEL_REQUEST, StepKind.MODEL_RESPONSE]


@pytest.mark.parametrize(
    ("reason", "text"),
    [(HaltReason.DEADLINE, DEADLINE_TEXT), (HaltReason.CANCELLED, CANCEL_TEXT)],
)
def test_a_halted_claims_call_is_refused_and_nothing_goes_upstream(
    database_url: str, reason: HaltReason, text: str
) -> None:
    async def body(on: Proxied) -> tuple[httpx2.Response, list[dict[str, Any]], list[Step]]:
        on.running.halt.set(reason)
        answer = await on.post(a_body())
        return answer, await on.sent_upstream(), await on.steps()

    answer, upstream, steps = proxied(database_url, body)
    assert upstream == []
    assert answer.status_code == 400
    assert answer.json()["error"]["message"] == text
    assert steps == []


def test_an_answer_that_is_not_a_stream_gets_502_and_counts_its_reservation(
    database_url: str,
) -> None:
    async def body(on: Proxied) -> tuple[httpx2.Response, list[dict[str, Any]], Job | None]:
        fault = {"model": MODEL, "count": 1, "kind": "not_a_stream"}
        assert (await on.client.put(f"{on.fake}/_fake/fault", json=fault)).status_code == 204
        answer = await on.post(a_body())
        async with on.engine.connect() as conn:
            job = await get_job(conn, on.job.id)
        return answer, [step.payload for step in await on.steps()], job

    answer, (request, response), job = proxied(database_url, body)
    assert answer.status_code == 502
    assert b"html" not in answer.content
    # The provider may have spent tokens on it: the reservation counts.
    assert (response["status"], response["cut"]) == (200, True)
    assert response["tokens"] == request["input_bound"] + request["max_tokens"]
    assert job is not None
    assert job.tokens_used == response["tokens"]
    assert response["error_type"] == "not_an_event_stream"


def test_the_answer_is_released_only_after_its_response_step_is_committed(
    database_url: str,
) -> None:
    """The test holds the `model_response` write open; the client gets pings meanwhile."""

    async def body(on: Proxied) -> tuple[list[bytes], bool, list[dict[str, Any]]]:
        hold = asyncio.Event()
        committed = False
        append = on.running.writer.append

        async def held(kind: StepKind, payload: dict[str, Any], *, tokens: int = 0) -> Step:
            nonlocal committed
            if kind is StepKind.MODEL_RESPONSE:
                await hold.wait()
            step = await append(kind, payload, tokens=tokens)
            committed = committed or kind is StepKind.MODEL_RESPONSE
            return step

        on.running.writer.append = held  # type: ignore[method-assign]
        # Each chunk the client reads, with whether the step was committed when it came.
        read: list[tuple[bytes, bool]] = []
        async with on.stream(a_body()) as answer:
            assert answer.status_code == 200

            async def reading() -> None:
                async for chunk in answer.aiter_raw():
                    read.append((chunk, committed))

            reader = asyncio.ensure_future(reading())
            # The provider has answered in full; its answer is held for 1 s more.
            await until(lambda: _answered(on))
            await asyncio.sleep(1)
            before = [chunk for chunk, _ in read]
            responses = await on.of(StepKind.MODEL_RESPONSE)
            hold.set()
            await reader
        answered = [seen for chunk, seen in read if chunk.replace(PING, b"") != b""]
        seen_committed = bool(answered) and all(answered)
        return before, seen_committed, responses

    before, seen_committed, responses = proxied(database_url, body, ping_seconds=0.2)
    # Only pings while the write is held, and no response step yet.
    assert before
    assert all(chunk.replace(PING, b"") == b"" for chunk in before)
    assert responses == []
    assert seen_committed


async def _answered(on: Proxied) -> bool | None:
    upstream = await on.sent_upstream()
    return True if upstream and upstream[0].get("status") == 200 else None


def test_a_held_answer_gets_a_ping_at_least_every_ping_interval(database_url: str) -> None:
    """The provider takes 30 s; the client reads a ping at least every 10 s plus 1 s."""

    async def body(on: Proxied) -> list[float]:
        times: list[float] = []
        held = True
        async with on.stream(a_body()) as answer:
            assert answer.status_code == 200
            times.append(time.monotonic())
            # Up to the first chunk with more than pings: the answer.
            async for chunk in answer.aiter_raw():
                if held:
                    times.append(time.monotonic())
                held = held and chunk.replace(PING, b"") == b""
        return times

    times = proxied(database_url, body, delay=30)
    assert times[-1] - times[0] >= 29
    gaps = [later - earlier for earlier, later in itertools.pairwise(times)]
    assert max(gaps) <= 11, gaps


def test_a_client_that_goes_away_mid_hold_still_gets_its_call_recorded(
    database_url: str,
) -> None:
    async def body(on: Proxied) -> tuple[dict[str, Any], list[dict[str, Any]], Job | None]:
        async with on.stream(a_body()) as answer:
            assert answer.status_code == 200
        # The connection is closed with the stream; the provider still takes 2 s.
        await on.client.aclose()
        on.client = httpx2.AsyncClient()
        response = await until(lambda: _first(on, StepKind.MODEL_RESPONSE))
        async with on.engine.connect() as conn:
            job = await get_job(conn, on.job.id)
        upstream = await on.sent_upstream()
        await on.client.aclose()
        return response, upstream, job

    response, upstream, job = proxied(database_url, body, delay=2)
    assert response["cut"] is False
    assert response["status"] == 200
    assert response["tokens"] == billed(upstream[0])
    assert job is not None
    assert job.tokens_used == response["tokens"]


async def _first(on: Proxied, kind: StepKind) -> dict[str, Any] | None:
    found = await on.of(kind)
    return found[0] if found else None


def test_two_calls_at_once_the_second_waits_for_the_firsts_usage(database_url: str) -> None:
    """The second fits only once the first's real usage replaces its reservation."""
    bound = check_body(a_body(max_tokens=1_000_000), MODEL).bound

    async def body(on: Proxied) -> tuple[list[int], list[dict[str, Any]], list[Step]]:
        first = asyncio.ensure_future(on.post(a_body(max_tokens=1_000_000)))
        await until(lambda: _sent(on, 1))
        second = asyncio.ensure_future(on.post(a_body(max_tokens=1_000_000)))
        await asyncio.sleep(0.5)
        # Waiting: one request upstream, one request step, and the claim goes on.
        assert len(await on.sent_upstream()) == 1
        assert len(await on.of(StepKind.MODEL_REQUEST)) == 1
        assert not second.done()
        answers = [(await first).status_code, (await second).status_code]
        return answers, await on.sent_upstream(), await on.steps()

    answers, upstream, steps = proxied(database_url, body, delay=2, budget=3 * bound)
    assert answers == [200, 200]
    assert len(upstream) == 2
    one, answer, two, _ = steps
    assert one.payload["max_tokens"] == 2 * bound
    assert (two.payload["tokens_used"], two.payload["reserved"]) == (answer.payload["tokens"], 0)
    assert two.payload["max_tokens"] == 2 * bound - answer.payload["tokens"]
    assert [step.kind for step in steps] == [
        StepKind.MODEL_REQUEST,
        StepKind.MODEL_RESPONSE,
        StepKind.MODEL_REQUEST,
        StepKind.MODEL_RESPONSE,
    ]


async def _sent(on: Proxied, count: int) -> bool | None:
    return True if len(await on.sent_upstream()) >= count else None


# The server's connections


async def opened(port: int, host: str = "127.0.0.1") -> asyncio.StreamReader:
    """A raw connection to the proxy from `host`. Its writer closes with the test's loop."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port, local_addr=(host, 0))
    OPEN.append(writer)
    return reader


OPEN: list[asyncio.StreamWriter] = []


async def close_all() -> None:
    for writer in OPEN:
        writer.close()
    OPEN.clear()
    # The server sees each close before the next connection is counted.
    await asyncio.sleep(0.5)


async def closed_within(reader: asyncio.StreamReader, seconds: float) -> bytes | None:
    """What the server sent before it closed the connection, or None if still open."""
    try:
        async with asyncio.timeout(seconds):
            return await reader.read()
    except TimeoutError:
        return None
    except ConnectionResetError:
        return b""


def test_a_broken_answer_closes_after_pings_without_the_last_chunk(
    database_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def body(on: Proxied) -> None:
        fault = {"model": MODEL, "count": 1, "kind": "stream_error", "error": "api_error"}
        assert (await on.client.put(f"{on.fake}/_fake/fault", json=fault)).status_code == 204
        pinged = asyncio.Event()
        append = on.running.writer.append

        async def held(kind: StepKind, payload: dict[str, Any], *, tokens: int = 0) -> Step:
            if kind is StepKind.MODEL_RESPONSE:
                await pinged.wait()
            return await append(kind, payload, tokens=tokens)

        on.running.writer.append = held  # type: ignore[method-assign]
        data = a_body()
        headers = "".join(f"{key}: {value}\r\n" for key, value in on.headers().items())
        reader = await opened(on.port)
        try:
            OPEN[-1].write(
                f"POST {ROUTE} HTTP/1.1\r\nhost: localhost\r\n{headers}"
                f"content-length: {len(data)}\r\n\r\n".encode()
                + data
            )
            async with asyncio.timeout(SETTLE_SECONDS):
                head = await reader.readuntil(b"\r\n\r\n")
                assert head.startswith(b"HTTP/1.1 200")
                assert b"transfer-encoding: chunked" in head.lower()
                chunk = f"{len(PING):x}\r\n".encode() + PING + b"\r\n"
                assert await reader.readexactly(len(chunk)) == chunk
                pinged.set()
                # Each line up to the close is a ping's size. The last chunk's would be 0.
                while size := await reader.readline():
                    assert size == f"{len(PING):x}\r\n".encode()
                    assert await reader.readexactly(len(PING) + 2) == PING + b"\r\n"
        finally:
            pinged.set()
            await close_all()
        retry = await on.post(data)
        assert retry.status_code == 200
        assert parse_stream(retry.content).whole

    proxied(database_url, body, ping_seconds=0.1)
    assert not [r for r in caplog.records if r.name == "uvicorn.error"]


def test_an_answer_that_goes_silent_is_held_back_as_broken(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The provider opens the answer and then sends nothing, without closing."""
    monkeypatch.setattr(model_proxy, "UPSTREAM_TIMEOUT", httpx2.Timeout(30.0, read=0.5))

    async def body(on: Proxied) -> list[dict[str, Any]]:
        with pytest.raises(httpx2.RemoteProtocolError):
            await on.post(a_body())
        return await on.of(StepKind.MODEL_RESPONSE)

    (recorded,) = proxied(database_url, body, delay=SETTLE_SECONDS)
    assert (recorded["withheld"], recorded["cut"]) == (True, True)


def test_a_ninth_connection_from_one_address_is_closed_and_the_eight_stay(
    database_url: str,
) -> None:
    async def body(on: Proxied) -> tuple[bytes | None, list[bytes | None], int, int]:
        eight = [await opened(on.port) for _ in range(PEER_CONNECTIONS)]
        ninth = await closed_within(await opened(on.port), 2)
        stayed = await asyncio.gather(*(closed_within(each, 0.5) for each in eight))
        # Another address is served meanwhile.
        other = await opened(on.port, "127.0.0.2")
        later = await closed_within(other, 0.5)
        assert later is None
        await close_all()
        return ninth, stayed, (await on.post(a_body())).status_code, len(await on.steps())

    ninth, stayed, status, steps = proxied(database_url, body)
    assert ninth == b""
    assert stayed == [None] * PEER_CONNECTIONS
    assert (status, steps) == (200, 2)


def test_the_server_closes_a_connection_over_its_cap_of_32(database_url: str) -> None:
    async def body(on: Proxied) -> tuple[bytes | None, list[bytes | None], int]:
        hosts = [f"127.0.0.{n}" for n in range(1, CONNECTIONS // PEER_CONNECTIONS + 1)]
        held = [await opened(on.port, host) for host in hosts for _ in range(PEER_CONNECTIONS)]
        over = await closed_within(await opened(on.port, "127.0.0.200"), 2)
        stayed = await asyncio.gather(*(closed_within(each, 0.5) for each in held))
        await close_all()
        return over, stayed, (await on.post(a_body())).status_code

    over, stayed, status = proxied(database_url, body)
    assert over == b""
    assert stayed == [None] * CONNECTIONS
    assert status == 200


def test_a_connection_whose_headers_do_not_arrive_is_closed_after_the_deadline(
    database_url: str,
) -> None:
    """Silent from its start, part of a first request, and part of a second one."""

    async def body(on: Proxied) -> tuple[list[float], bytes, int]:
        start = time.monotonic()
        silent = await opened(on.port)
        partial = await opened(on.port)
        OPEN[-1].write(b"POST /v1/messages HTTP/1.1\r\nhost: x\r\n")
        second = await opened(on.port)
        OPEN[-1].write(b"GET / HTTP/1.1\r\nhost: x\r\n\r\n")
        first_answer = await second.readuntil(b"not found")
        await asyncio.sleep(2)
        second_start = time.monotonic()
        OPEN[-1].write(b"POST /v1/messages HTTP/1.1\r\n")

        async def closed_at(reader: asyncio.StreamReader, since: float) -> float:
            assert await closed_within(reader, HEADER_SECONDS + 5) is not None
            return time.monotonic() - since

        taken = await asyncio.gather(
            closed_at(silent, start), closed_at(partial, start), closed_at(second, second_start)
        )
        await close_all()
        return list(taken), first_answer, (await on.post(a_body())).status_code

    taken, first_answer, status = proxied(database_url, body)
    assert first_answer.startswith(b"HTTP/1.1 404")
    for seconds in taken:
        assert HEADER_SECONDS - 0.5 <= seconds <= HEADER_SECONDS + 3
    assert status == 200


def test_an_answer_sent_before_the_body_was_read_closes_the_connection(
    database_url: str,
) -> None:
    async def body(on: Proxied) -> bytes | None:
        reader = await opened(on.port)
        OPEN[-1].write(
            b"POST /v1/messages HTTP/1.1\r\nhost: x\r\nx-api-key: unknown\r\n"
            b"content-length: 1000\r\n\r\n{"
        )
        answer = await closed_within(reader, 2)
        await close_all()
        return answer

    answer = proxied(database_url, body)
    assert answer is not None
    assert answer.startswith(b"HTTP/1.1 401")
