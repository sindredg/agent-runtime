"""The shared time limit of the delivery run: what is left of it, and who sees it."""

import asyncio
import math
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx2
import pytest

import claude_code_project
import time_limit
from claude_code_delivery import export, forge
from claude_code_workers import Workers
from time_limit import at_most, rest, within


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
