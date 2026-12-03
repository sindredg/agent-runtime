"""Which directories under the workspace root the sweep takes for a job's, and how it runs."""

import asyncio
import logging
import uuid
from pathlib import Path
from typing import Any

import pytest

from runtime.sandbox.runner import JOB_LABEL, KIND_LABEL, LABEL
from runtime.worker import sweep
from runtime.worker.sweep import workspace_jobs

JOB = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947906")
STAGED = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947907")


def test_job_directories_and_staging_directories_are_found(tmp_path: Path) -> None:
    (tmp_path / str(JOB)).mkdir()
    (tmp_path / f".{STAGED}.new").mkdir()

    assert workspace_jobs(tmp_path) == {JOB, STAGED}


def test_anything_else_is_left_alone(tmp_path: Path) -> None:
    (tmp_path / "lost+found").mkdir()
    (tmp_path / ".cache").mkdir()
    # Not the canonical spelling of a job id.
    (tmp_path / str(JOB).upper()).mkdir()
    (tmp_path / JOB.hex).mkdir()
    # A file, and a link to a directory, with a job's name.
    (tmp_path / str(uuid.uuid4())).write_text("not a directory")
    target = tmp_path / "elsewhere"
    target.mkdir()
    (tmp_path / str(uuid.uuid4())).symlink_to(target)

    assert workspace_jobs(tmp_path) == set()


def test_a_root_that_does_not_exist_has_no_jobs(tmp_path: Path) -> None:
    assert workspace_jobs(tmp_path / "missing") == set()


class Docker:
    """Lists the given containers and records what is removed."""

    def __init__(self, found: list[dict[str, Any]]) -> None:
        self.found = found
        self.removed: list[str] = []

    async def containers(self, labels: dict[str, str]) -> list[dict[str, Any]]:
        return self.found

    async def remove(self, container_id: str) -> None:
        self.removed.append(container_id)


class Runner:
    def __init__(self, docker: Docker) -> None:
        self.docker = docker


def test_containers_without_a_job_id_stay_and_are_counted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    kind = {LABEL: "1", KIND_LABEL: "claude_code"}
    docker = Docker(
        [
            {"Id": "no-label", "Labels": kind},
            {"Id": "not-an-id", "Labels": {**kind, JOB_LABEL: "job-1"}},
            {"Id": "upper-case", "Labels": {**kind, JOB_LABEL: str(JOB).upper()}},
        ]
    )

    with caplog.at_level(logging.INFO, logger="runtime.worker"):
        stay = asyncio.run(sweep.sweep_containers(None, Runner(docker)))  # type: ignore[arg-type]

    assert stay == set()
    assert docker.removed == []
    (logged,) = [r for r in caplog.records if r.getMessage() == "containers without a job id left"]
    assert logged.__dict__["count"] == 3


def test_keep_sweeping_hands_its_runner_to_each_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without it a worker of the kind would never remove a container."""
    seen: list[object] = []
    stop = asyncio.Event()

    async def one_pass(engine: object, root: Path, claude_code: object = None) -> int:
        seen.append(claude_code)
        stop.set()
        return 0

    monkeypatch.setattr(sweep, "sweep_workspaces", one_pass)
    runner = object()

    async def scenario() -> None:
        async with asyncio.timeout(5):
            await sweep.keep_sweeping(None, tmp_path, stop, 60.0, runner)  # type: ignore[arg-type]

    asyncio.run(scenario())

    assert seen == [runner]


def test_a_pass_under_way_is_cancelled_when_the_worker_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Docker daemon that does not answer would otherwise hold up the worker's exit."""
    started = asyncio.Event()
    cancelled: list[bool] = []

    async def hangs(engine: object, root: Path, claude_code: object = None) -> int:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return 0

    monkeypatch.setattr(sweep, "sweep_workspaces", hangs)

    async def scenario() -> None:
        stop = asyncio.Event()
        sweeping = asyncio.create_task(sweep.keep_sweeping(None, tmp_path, stop, 60.0))  # type: ignore[arg-type]
        await started.wait()
        stop.set()
        async with asyncio.timeout(2):
            await sweeping

    asyncio.run(scenario())

    assert cancelled == [True]
