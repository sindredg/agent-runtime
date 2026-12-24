"""The helpers that the suites that run Docker share (`tests/stack_helpers.py`).

Run without the stack: the API is a stand-in that pages as the real one
does, and the commands are plain shell commands.
"""

import importlib
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2
import pytest

import stack_helpers


def steps_api(count: int) -> tuple[httpx2.Client, list[dict[str, str]]]:
    """A stand-in for the API with a job of `count` steps, and the query of each request.

    It answers as `GET /jobs/{id}/steps` does: the steps after `after`, at
    most `limit`, at most 1,000.
    """
    asked: list[dict[str, str]] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        query = dict(request.url.params)
        asked.append(query)
        after, limit = int(query.get("after", 0)), int(query.get("limit", 1000))
        if limit > 1000:
            return httpx2.Response(422)
        found = [{"seq": seq} for seq in range(after + 1, min(after + limit, count) + 1)]
        return httpx2.Response(200, json={"steps": found})

    client = httpx2.Client(base_url="http://api", transport=httpx2.MockTransport(answer))
    return client, asked


@pytest.mark.parametrize("count", [0, 1, 999, 1000, 1001, 2500])
def test_every_step_is_read_however_many_pages_it_takes(count: int) -> None:
    api, asked = steps_api(count)
    with api:
        found = stack_helpers.steps(api, "job-1")
    assert [step["seq"] for step in found] == list(range(1, count + 1))
    # A full page is followed by one more request, which comes back short.
    assert [query["after"] for query in asked] == [str(n) for n in range(0, count + 1, 1000)]
    # The page size is asked for, not left to the API's default.
    assert {query["limit"] for query in asked} == {"1000"}


def test_the_holder_is_the_container_the_lease_owner_names() -> None:
    def containers() -> list[str]:
        return ["0123456789abcdef", "fedcba9876543210"]

    assert stack_helpers.holder("fedcba987654:41", containers) == "fedcba9876543210"
    assert stack_helpers.holder("aaaaaaaaaaaa:41", containers) is None


@pytest.mark.parametrize("owner", [None, ""])
def test_a_job_without_an_owner_has_no_holder_and_no_container_is_listed(owner: str | None) -> None:
    def containers() -> list[str]:
        raise AssertionError("listing the containers is a docker command")

    assert stack_helpers.holder(owner, containers) is None


@pytest.fixture
def own_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """A wall clock of the test's own: the monotonic clock, plus what the test adds.

    The host's wall clock may step while a test runs. The arithmetic is
    checked on a clock that cannot.
    """
    forward = [0.0]
    monkeypatch.setattr(stack_helpers, "wall_clock", lambda: time.monotonic() + forward[0])
    return forward


def test_a_clock_set_by_more_than_the_limit_voids_the_test(own_clock: list[float]) -> None:
    started = stack_helpers.read_clocks()
    assert stack_helpers.clock_moved(started) is None
    own_clock[0] += stack_helpers.CLOCK_STEP_LIMIT / 2
    assert stack_helpers.clock_moved(started) is None
    own_clock[0] += 4.5
    assert stack_helpers.clock_moved(started) == (
        "the wall clock moved +5.0 s against the monotonic clock"
    )
    own_clock[0] -= 10
    assert stack_helpers.clock_moved(started) == (
        "the wall clock moved -5.0 s against the monotonic clock"
    )


def test_the_suites_check_the_host_wall_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suites keep the default clock: a step of the host's clock voids their test.

    Nothing exact is asserted: the host's clock is the one clock here that
    can step on its own.
    """
    started = stack_helpers.read_clocks()
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 60)
    assert stack_helpers.clock_moved(started) is not None


SPEAKS = "echo out; echo err >&2"


def test_a_command_gives_its_standard_output_and_its_error_output_only_when_asked() -> None:
    assert stack_helpers.docker("sh", "-c", SPEAKS) == "out\n"
    # `docker logs` passes the services' log on as standard error.
    assert stack_helpers.docker("sh", "-c", SPEAKS, both=True) == "out\nerr\n"


def test_a_failed_command_names_its_first_arguments_only() -> None:
    """The lab gives Gitea a password as an argument, and pytest prints the error."""
    args = ["sh", "-c", "exit 3", "one", "two", "three", "four", "five"]
    with pytest.raises(RuntimeError) as failed:
        stack_helpers.docker(*args, "--password", "not-a-real-password")
    assert "five" in str(failed.value)
    assert "not-a-real-password" not in str(failed.value)
    assert "--password" not in str(failed.value)
    assert stack_helpers.docker("sh", "-c", "exit 3", check=False) == ""


# Every read of a worker's log asks for standard error


class Docker:
    """Stands in for docker in a suite's conftest: one worker, and the options of each call."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    def __call__(self, *args: str, **options: Any) -> str:
        self.calls.append((args, options))
        if "ps" in args:
            return "0123456789abcdef running\n" if "--format" in args else "0123456789abcdef\n"
        return "a log line\n"

    def log_reads(self) -> list[dict[str, Any]]:
        return [options for args, options in self.calls if args[:2] == ("docker", "logs")]


SINCE = datetime(2026, 11, 29, tzinfo=UTC)


def test_the_chaos_suite_reads_a_log_with_its_error_output(
    chaos: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    docker = Docker()
    monkeypatch.setattr(chaos, "docker", docker)
    monkeypatch.setattr(chaos, "CHAOS_DIR", tmp_path)
    stack = chaos.Chaos()
    try:
        stack.save_logs()
        stack.worker_logs(SINCE)
    finally:
        for client in (stack.api, stack.provider, stack.tracker, stack.receiver):
            client.close()
    assert len(docker.log_reads()) == 2
    assert all(options.get("both") is True for options in docker.log_reads())
    [saved] = (tmp_path / "logs").iterdir()
    assert saved.read_text(encoding="utf-8") == "a log line\n"


def test_the_kill_suite_reads_a_log_with_its_error_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    kills = importlib.import_module("kills.conftest")
    docker = Docker()
    monkeypatch.setattr(kills, "docker", docker)
    stack = kills.Stack(kills.settings({}), tmp_path)
    try:
        stack.save_logs()
        stack.worker_logs(SINCE)
    finally:
        stack.api.close()
        stack.tracker.close()
    assert len(docker.log_reads()) == 2
    assert all(options.get("both") is True for options in docker.log_reads())


def test_the_lab_reads_a_log_with_its_error_output(monkeypatch: pytest.MonkeyPatch) -> None:
    lab = importlib.import_module("lab.conftest")
    docker = Docker()
    monkeypatch.setattr(lab, "docker", docker)
    stack = lab.Lab()
    try:
        stack.worker_logs(SINCE)
    finally:
        stack.api.close()
        stack.gitea.close()
    assert len(docker.log_reads()) == 1
    assert all(options.get("both") is True for options in docker.log_reads())


@pytest.mark.parametrize("suite", ["escape.conftest", "integration.test_sandbox"])
def test_a_container_that_does_not_start_shows_dockers_message(
    suite: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sandbox suites' own docker call, with a docker that fails as a real one can."""
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\necho 'docker: no such container' >&2\nexit 127\n")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    with pytest.raises(RuntimeError, match="failed with 127:\n\ndocker: no such container"):
        importlib.import_module(suite).docker_cli("run", "--rm", "an-image")
