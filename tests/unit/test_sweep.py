"""Which directories under the workspace root the sweep takes for a job's, and how it runs."""

import asyncio
import logging
import uuid
from pathlib import Path
from typing import Any

import pytest

from runtime.sandbox.docker import SandboxError
from runtime.sandbox.runner import EPOCH_LABEL, JOB_LABEL, KIND_LABEL, LABEL
from runtime.worker import sweep
from runtime.worker.sweep import workspace_jobs

JOB = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947906")
STAGED = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947907")


@pytest.mark.parametrize("staging", [f".{STAGED}.new", f".{STAGED}.{'ab' * 16}.new"])
def test_job_directories_and_staging_directories_are_found(tmp_path: Path, staging: str) -> None:
    (tmp_path / str(JOB)).mkdir()
    (tmp_path / staging).mkdir()

    assert workspace_jobs(tmp_path) == {JOB, STAGED}


def test_anything_else_is_left_alone(tmp_path: Path) -> None:
    (tmp_path / "lost+found").mkdir()
    (tmp_path / ".cache").mkdir()
    # Not the canonical spelling of a job id.
    (tmp_path / str(JOB).upper()).mkdir()
    (tmp_path / JOB.hex).mkdir()
    # Not a staging name: its part after the id is not 32 lower-case hex digits.
    (tmp_path / f".{JOB}.{'AB' * 16}.new").mkdir()
    (tmp_path / f".{JOB}.{'ab' * 15}.new").mkdir()
    (tmp_path / f".{JOB}.{'ab' * 17}.new").mkdir()
    (tmp_path / f".{JOB}.{'ab' * 16}.{'ab' * 16}.new").mkdir()
    (tmp_path / f".{str(JOB).upper()}.new").mkdir()
    # A file, and a link to a directory, with a job's name.
    (tmp_path / str(uuid.uuid4())).write_text("not a directory")
    target = tmp_path / "elsewhere"
    target.mkdir()
    (tmp_path / str(uuid.uuid4())).symlink_to(target)

    assert workspace_jobs(tmp_path) == set()


def test_a_root_that_does_not_exist_has_no_jobs(tmp_path: Path) -> None:
    assert workspace_jobs(tmp_path / "missing") == set()


class Docker:
    """Gives one answer per list, the last one again after that, and records what is removed.

    An answer that is an error is raised. The removal of a container in `stuck` fails.
    """

    def __init__(
        self, *answers: list[dict[str, Any]] | SandboxError, stuck: frozenset[str] = frozenset()
    ) -> None:
        self.answers = list(answers)
        self.stuck = stuck
        self.removed: list[str] = []

    async def containers(self, labels: dict[str, str]) -> list[dict[str, Any]]:
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, SandboxError):
            raise answer
        return answer

    async def remove(self, container_id: str) -> None:
        if container_id in self.stuck:
            raise SandboxError("Docker could not be reached")
        self.removed.append(container_id)


class Runner:
    def __init__(self, docker: Docker, *, keep_older: bool = False) -> None:
        self.docker = docker
        self.keep_older = keep_older


def container(id_: str, job_id: uuid.UUID, epoch: int) -> dict[str, Any]:
    labels = {LABEL: "1", KIND_LABEL: "claude_code", JOB_LABEL: str(job_id)}
    return {"Id": id_, "Labels": {**labels, EPOCH_LABEL: str(epoch)}}


def database(monkeypatch: pytest.MonkeyPatch, leases: dict[uuid.UUID, tuple[bool, int]]) -> None:
    """Stands in for the jobs table: `leases` gives each known job's (final, lease epoch)."""

    async def read_leases(engine: object, ids: set[uuid.UUID]) -> dict[uuid.UUID, tuple[bool, int]]:
        return {job_id: leases[job_id] for job_id in ids if job_id in leases}

    async def kept(engine: object, ids: set[uuid.UUID], **named: object) -> set[uuid.UUID]:
        return {job_id for job_id in ids if job_id in leases and not leases[job_id][0]}

    monkeypatch.setattr(sweep, "_leases", read_leases)
    monkeypatch.setattr(sweep, "kept_jobs", kept)


def pass_over(root: Path, docker: Docker) -> int:
    return asyncio.run(sweep.sweep_workspaces(None, root, Runner(docker)))  # type: ignore[arg-type]


def test_the_containers_that_stay_are_those_of_unknown_jobs_live_claims_and_failed_removals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jobs = {name: uuid.uuid4() for name in ("unknown", "live", "older", "final", "stuck")}
    database(
        monkeypatch,
        {
            jobs["live"]: (False, 3),
            jobs["older"]: (False, 3),
            jobs["final"]: (True, 3),
            jobs["stuck"]: (True, 3),
        },
    )
    docker = Docker(
        [
            container("unknown", jobs["unknown"], 1),
            container("live", jobs["live"], 3),
            container("older", jobs["older"], 2),
            container("final", jobs["final"], 3),
            container("stuck", jobs["stuck"], 3),
        ],
        stuck=frozenset({"stuck"}),
    )

    stay = asyncio.run(sweep.sweep_containers(None, Runner(docker)))  # type: ignore[arg-type]

    assert stay == {jobs["unknown"], jobs["live"], jobs["stuck"]}
    assert docker.removed == ["older", "final"]


def test_with_the_keep_setting_an_older_claims_container_stays_and_a_final_jobs_goes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jobs = {name: uuid.uuid4() for name in ("live", "older", "final")}
    database(
        monkeypatch, {jobs["live"]: (False, 3), jobs["older"]: (False, 3), jobs["final"]: (True, 3)}
    )
    docker = Docker(
        [
            container("live", jobs["live"], 3),
            container("older", jobs["older"], 2),
            container("final", jobs["final"], 2),
        ]
    )

    stay = asyncio.run(sweep.sweep_containers(None, Runner(docker, keep_older=True)))  # type: ignore[arg-type]

    assert stay == {jobs["live"], jobs["older"]}
    assert docker.removed == ["final"]


def test_a_container_made_during_a_pass_keeps_its_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not listed before the job's status was read, final at that read, listed after it."""
    database(monkeypatch, {JOB: (True, 3)})
    (tmp_path / str(JOB)).mkdir()

    removed = pass_over(tmp_path, Docker([], [container("late", JOB, 3)]))

    assert removed == 0
    assert (tmp_path / str(JOB)).is_dir()


def test_a_second_list_that_fails_skips_the_workspaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    database(monkeypatch, {JOB: (True, 3)})
    (tmp_path / str(JOB)).mkdir()

    removed = pass_over(tmp_path, Docker([], SandboxError("Docker could not be reached")))

    assert removed == 0
    assert (tmp_path / str(JOB)).is_dir()
    assert any(r.getMessage().startswith("container list failed") for r in caplog.records)


def test_a_container_not_removed_keeps_its_workspace_though_a_later_list_misses_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its removal failed: whether it is gone is not known."""
    database(monkeypatch, {JOB: (True, 3), STAGED: (True, 3)})
    for job_id in (JOB, STAGED):
        (tmp_path / str(job_id)).mkdir()
    docker = Docker(
        [container("stuck", JOB, 3), container("gone", STAGED, 3)], [], stuck=frozenset({"stuck"})
    )

    removed = pass_over(tmp_path, docker)

    assert removed == 1
    assert (tmp_path / str(JOB)).is_dir()
    assert not (tmp_path / str(STAGED)).exists()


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
