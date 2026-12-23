"""The shared time limit of the delivery run: what is left of it, and who sees it."""

import asyncio
import math
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from threading import Event, current_thread
from typing import Any
from unittest.mock import Mock

import httpx2
import pytest

import claude_code_project
import time_limit
from claude_code_delivery import export, forge
from claude_code_workers import Workers
from time_limit import at_most, rest, whole, within


def test_the_nearer_limit_counts_and_the_outer_one_comes_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(time_limit, "time", Mock(monotonic=clock))
    assert rest() == math.inf and at_most(90) == 90  # without a limit each has its own
    with within(50):
        assert (rest(), at_most(90), at_most(20)) == (50, 50, 20)
        with within(10):
            assert at_most(90) == 10
        with within(80):  # never later than the outer one
            assert at_most(90) == 50
        clock.return_value = 130
        assert at_most(90) == 20
        with pytest.raises(KeyError), within(1):
            raise KeyError
        assert at_most(90) == 20
        clock.return_value = 150
        for seconds in (90, 0.001):
            with pytest.raises(TimeoutError, match="No time is left"):
                at_most(seconds)
    assert at_most(90) == 90


def test_a_task_and_its_thread_keep_the_limit() -> None:
    async def threaded() -> float:
        return await asyncio.to_thread(at_most, 90)

    async def main() -> float:
        return await asyncio.create_task(threaded())

    with within(5):
        assert 0 < asyncio.run(main()) <= 5


def test_a_call_that_does_not_end_is_left_behind() -> None:
    with pytest.raises(TimeoutError):
        whole(0.05, Event().wait, 30)
    assert whole(30, max, 1, 2) == 2
    with pytest.raises(ZeroDivisionError):
        whole(30, divmod, 1, 0)
    with pytest.raises(SystemExit):  # Every end counts, or the caller waits for the limit.
        whole(30, sys.exit, 1)


def test_a_call_that_was_left_behind_does_not_keep_the_process() -> None:
    assert whole(30, lambda: current_thread().daemon)


def test_a_call_with_an_end_keeps_the_shared_limit() -> None:
    with within(5):
        assert 0 < whole(30, at_most, 90) <= 5


def test_the_fakes_log_ends_with_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(httpx2, "get", lambda *_, **__: Event().wait(30))
    begun = time.monotonic()
    with within(0.2), pytest.raises(TimeoutError):
        workers().requests()
    assert time.monotonic() - begun < 10


def test_each_page_of_gitea_gets_what_is_left_by_then(monkeypatch: pytest.MonkeyPatch) -> None:
    ends, reads = [], []

    def respond(request: httpx2.Request) -> httpx2.Response:
        reads.append(request.extensions["timeout"]["read"])
        return httpx2.Response(200, json=[{}], headers={"X-Total-Count": "2"})

    def ended(seconds: float, call: Any, *args: Any, **kwargs: Any) -> Any:
        ends.append(seconds)
        return call(*args, **kwargs)

    monkeypatch.setattr(forge, "at_most", Mock(side_effect=[9, 4]))
    monkeypatch.setattr(forge, "whole", ended)
    with httpx2.Client(base_url="http://gitea", transport=httpx2.MockTransport(respond)) as api:
        assert forge._listed(api, "/tags") == [{}, {}]
    assert ends == reads == [9, 4]


def test_a_page_that_arrives_byte_by_byte_ends_with_the_limit() -> None:
    """Each byte comes in time for the read timeout, and the page never ends."""

    def drip() -> Iterator[bytes]:
        while True:
            time.sleep(0.05)
            yield b" "

    pages = httpx2.MockTransport(lambda _: httpx2.Response(200, content=drip()))
    begun = time.monotonic()
    with (
        httpx2.Client(base_url="http://gitea", transport=pages) as api,
        within(0.3),
        pytest.raises(TimeoutError),
    ):
        forge._listed(api, "/tags")
    assert time.monotonic() - begun < 10


def workers() -> Workers:
    return Workers("database", {}, "http://fake")


def listed(_: Path) -> object:
    def respond(request: httpx2.Request) -> httpx2.Response:
        used.append(request.extensions["timeout"]["read"])
        return httpx2.Response(200, json=[], headers={"X-Total-Count": "0"})

    with httpx2.Client(base_url="http://gitea", transport=httpx2.MockTransport(respond)) as api:
        return forge._listed(api, "/tags")


used: list[float] = []
# Each command that takes the shared limit, and its own.
COMMANDS: dict[str, tuple[float, Callable[[Path], object]]] = {
    "docker": (90, lambda _: claude_code_project.local_docker("ps")),
    "compose": (300, lambda _: workers().compose("ps")),
    "worker logs": (60, lambda _: workers().log()),
    "the fake's log": (30, lambda _: workers().requests()),
    "git": (90, lambda folder: forge.git(folder, "status")),
    "a page of Gitea": (10, listed),
    "openssl": (90, lambda folder: export.seal(folder, folder / "test.crt", folder / "sealed")),
}


@pytest.mark.parametrize("command", COMMANDS)
def test_a_command_gets_its_own_limit_or_what_is_left(
    command: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    own, ask = COMMANDS[command]
    used.clear()

    def run(args: list[str], *, timeout: float, **chosen: Any) -> Any:
        used.append(timeout)
        empty = "" if chosen.get("text") else b""
        return subprocess.CompletedProcess(args, 0, empty, empty)

    def get(url: str, *, timeout: float) -> Any:
        used.append(timeout)
        return Mock(json=list)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(httpx2, "get", get)
    if command == "worker logs":
        monkeypatch.setattr(Workers, "names", lambda *_, **__: ["one"])
    monkeypatch.setattr(claude_code_project, "keyed", lambda: True)
    ask(tmp_path)
    assert used == [own]
    with within(7):
        ask(tmp_path)
    assert 0 < used.pop() <= 7
    with within(0), pytest.raises(TimeoutError, match="No time is left"):
        ask(tmp_path)
    assert used == [own]  # it was never started
