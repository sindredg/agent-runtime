"""The chaos tests' record of what they did to the stack, and the cause of each failed renewal.

Run without the stack: the docker commands go to a stand-in, and the
workers' logs are written here.
"""

import json
from datetime import UTC, datetime, timedelta
from types import ModuleType
from typing import Any

import pytest

import chaos_record
from chaos_record import (
    BEFORE,
    DATABASE_CUT,
    KILLED,
    NEAR,
    OTHER_STOPPED,
    PAUSED,
    SKEW,
    SWITCHED_OFF,
    UNEXPLAINED,
    Act,
    Failure,
)

T0 = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
HEARTBEAT = 0.5


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def act(action: str, container: str, seconds: float, **more: Any) -> Act:
    return Act(action, container, at(seconds), HEARTBEAT, **more)


def failure(container: str, seconds: float) -> Failure:
    return Failure(container, at(seconds), "job-1", "TimeoutError")


def cause(line: Failure, acts: list[Act], *, switched_off: bool = False) -> str:
    [(_, found)] = chaos_record.causes([line], acts, switched_off=switched_off)
    return found


# The window rule

AFTER = 2 * HEARTBEAT + SKEW


def test_a_line_of_a_paused_worker_after_its_unpause_is_paused() -> None:
    acts = [act("pause", "aaaa", 10), act("unpause", "aaaa", 55)]

    assert cause(failure("aaaa", 55.2), acts) == PAUSED
    assert cause(failure("aaaa", 55 + AFTER - 0.01), acts) == PAUSED
    assert cause(failure("aaaa", 55 + AFTER + 0.01), acts) == UNEXPLAINED


def test_a_line_just_before_its_own_worker_is_killed_is_killed() -> None:
    acts = [act("kill", "aaaa", 10), act("start", "aaaa", 11)]

    assert cause(failure("aaaa", 10 - BEFORE + 0.01), acts) == KILLED
    assert cause(failure("aaaa", 10 - BEFORE - 0.01), acts) == UNEXPLAINED


def test_a_line_of_another_worker_is_never_explained_by_a_pause() -> None:
    acts = [act("pause", "aaaa", 20), act("unpause", "aaaa", 30)]

    assert cause(failure("bbbb", 25), acts) == UNEXPLAINED
    assert cause(failure("bbbb", 30.5), acts) == UNEXPLAINED


@pytest.mark.parametrize("stopped", ["kill", "stop"])
def test_a_line_near_another_worker_s_stop_is_that_stop(stopped: str) -> None:
    acts = [act(stopped, "aaaa", 10), act("start", "aaaa", 20)]

    assert cause(failure("bbbb", 10 - NEAR + 0.01), acts) == OTHER_STOPPED
    assert cause(failure("bbbb", 15), acts) == OTHER_STOPPED
    assert cause(failure("bbbb", 20 + NEAR - 0.01), acts) == OTHER_STOPPED
    assert cause(failure("bbbb", 10 - NEAR - 0.01), acts) == UNEXPLAINED
    assert cause(failure("bbbb", 20 + NEAR + 0.01), acts) == UNEXPLAINED
    # The stopped worker's own line is its kill, not another's stop.
    assert cause(failure("aaaa", 15), acts) == KILLED


def test_every_worker_s_line_during_a_cut_of_the_database_is_the_cut() -> None:
    acts = [act("cut", "postgres", 10), act("restore", "postgres", 100)]

    assert cause(failure("aaaa", 50), acts) == DATABASE_CUT
    assert cause(failure("bbbb", 100 + AFTER - 0.01), acts) == DATABASE_CUT
    assert cause(failure("bbbb", 100 + AFTER + 0.01), acts) == UNEXPLAINED


def test_a_pause_comes_before_a_cut_and_a_cut_before_a_kill() -> None:
    acts = [
        act("cut", "postgres", 0),
        act("pause", "aaaa", 1),
        act("kill", "bbbb", 2),
        act("restore", "postgres", 50),
        act("unpause", "aaaa", 40),
    ]

    assert cause(failure("aaaa", 40.5), acts) == PAUSED
    assert cause(failure("bbbb", 2.5), acts) == DATABASE_CUT


def test_a_switched_off_run_explains_only_what_nothing_else_does() -> None:
    acts = [act("kill", "aaaa", 10), act("start", "aaaa", 11)]

    assert cause(failure("aaaa", 10.5), acts, switched_off=True) == KILLED
    assert cause(failure("bbbb", 10.5), acts, switched_off=True) == OTHER_STOPPED
    assert cause(failure("bbbb", 30), acts, switched_off=True) == SWITCHED_OFF


def test_a_pause_nothing_undid_lasts_to_the_end() -> None:
    acts = [act("pause", "aaaa", 10)]

    assert cause(failure("aaaa", 10_000), acts) == PAUSED


def test_a_recreation_lasts_until_its_command_returned() -> None:
    acts = [act("recreate", "aaaa", 10, until=at(40))]

    assert cause(failure("aaaa", 39), acts) == KILLED
    assert cause(failure("aaaa", 40 + AFTER + 0.01), acts) == UNEXPLAINED


def test_a_short_id_and_a_full_id_name_one_container() -> None:
    acts = [act("kill", "aaaabbbbcccc", 10)]

    assert cause(failure("aaaabbbbccccdddd", 10.5), acts) == KILLED
    assert not chaos_record.same("", "aaaa")


def test_every_cause_is_counted_zero_or_not() -> None:
    acts = [act("kill", "aaaa", 10)]
    assigned = chaos_record.causes(
        [failure("aaaa", 10), failure("bbbb", 10), failure("bbbb", 30), failure("bbbb", 31)],
        acts,
        switched_off=False,
    )

    assert chaos_record.counts(assigned) == {
        KILLED: 1,
        PAUSED: 0,
        DATABASE_CUT: 0,
        OTHER_STOPPED: 1,
        SWITCHED_OFF: 0,
        UNEXPLAINED: 2,
    }


def test_an_unknown_action_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown action"):
        act("freeze", "aaaa", 0)


# Reading a worker's log


def line(seconds: float, message: str, **more: Any) -> str:
    """A worker's log line as `docker logs --timestamps` prints it."""
    entry = {"time": at(seconds).isoformat(), "message": message, **more}
    return f"{at(seconds).isoformat().replace('+00:00', 'Z')} {json.dumps(entry)}"


def test_the_renewal_failures_of_a_log_are_read_from_a_time_on() -> None:
    text = "\n".join(
        [
            line(
                1, "lease renewal failed", job_id="j1", exception="Traceback\n  ...\nTimeoutError"
            ),
            line(2, "step", job_id="j1"),
            "not json",
            line(3, "lease renewal failed", job_id="j2", error="OSError: refused"),
        ]
    )

    assert chaos_record.failures("aaaa", text) == [
        Failure("aaaa", at(1), "j1", "TimeoutError"),
        Failure("aaaa", at(3), "j2", "OSError: refused"),
    ]
    assert chaos_record.failures("aaaa", text, since=at(2)) == [
        Failure("aaaa", at(3), "j2", "OSError: refused")
    ]


def test_a_failpoint_exit_lasts_until_its_worker_starts_again() -> None:
    text = "\n".join(
        [
            line(0, "worker started"),
            line(5, chaos_record.FIRED, failpoint="after_claim"),
            line(9, "worker started"),
            line(20, chaos_record.FIRED, failpoint="after_claim"),
        ]
    )

    assert chaos_record.failpoint_exits("aaaa", text, HEARTBEAT) == [
        Act("failpoint", "aaaa", at(5), HEARTBEAT, until=at(9)),
        Act("failpoint", "aaaa", at(20), HEARTBEAT),
    ]
    assert chaos_record.failpoint_exits("aaaa", text, HEARTBEAT, since=at(10)) == [
        Act("failpoint", "aaaa", at(20), HEARTBEAT)
    ]


# The record on `Chaos`


class Docker:
    """Stands in for running docker commands. Answers `ps` with its list of workers."""

    def __init__(self, workers: list[str]) -> None:
        self.ran: list[tuple[str, ...]] = []
        self.workers = workers
        self.after_up: list[str] | None = None

    def __call__(self, *args: str, **options: Any) -> str:
        self.ran.append(args)
        if "up" in args and self.after_up is not None:
            self.workers = self.after_up
        if "ps" in args and "worker" in args:
            return "".join(f"{name} running\n" for name in self.workers)
        if args[:3] == ("docker", "compose", "ps"):
            return "pg0000000000\n"
        if args[:2] == ("docker", "exec"):
            return "accepting connections\n"
        if args[:2] == ("docker", "inspect"):
            return "healthy\n"
        return ""


@pytest.fixture
def stack(chaos: ModuleType) -> tuple[Any, Docker]:
    found = chaos.Chaos()
    docker = Docker(["aaaa00000000", "bbbb00000000"])
    found.run = docker
    return found, docker


def test_each_act_on_a_container_is_recorded_before_its_command(
    stack: tuple[Any, Docker],
) -> None:
    chaos, docker = stack

    chaos.kill("aaaa")
    chaos.start("aaaa")
    chaos.pause("bbbb")
    chaos.unpause("bbbb")
    chaos.stop("aaaa", grace=30)

    assert [(a.action, a.container) for a in chaos.acts] == [
        ("kill", "aaaa"),
        ("start", "aaaa"),
        ("pause", "bbbb"),
        ("unpause", "bbbb"),
        ("stop", "aaaa"),
    ]
    assert docker.ran == [
        ("docker", "kill", "aaaa"),
        ("docker", "start", "aaaa"),
        ("docker", "pause", "bbbb"),
        ("docker", "unpause", "bbbb"),
        ("docker", "stop", "--time", "30", "aaaa"),
    ]
    assert all(a.heartbeat == HEARTBEAT for a in chaos.acts)
    times = [a.at for a in chaos.acts]
    assert times == sorted(times)


def test_a_worker_that_workers_up_replaced_is_recorded_as_recreated(
    stack: tuple[Any, Docker], tmp_path: Any, monkeypatch: pytest.MonkeyPatch, chaos: ModuleType
) -> None:
    found, docker = stack
    monkeypatch.setattr(chaos, "CHAOS_DIR", tmp_path)
    docker.after_up = ["aaaa00000000", "cccc00000000"]

    found.workers_up(lease=30.0)

    [recreated] = found.acts
    assert (recreated.action, recreated.container) == ("recreate", "bbbb00000000")
    assert recreated.until is not None and recreated.until >= recreated.at
    assert found.lease == 30.0


def test_a_cut_of_the_database_and_its_restore_are_recorded(stack: tuple[Any, Docker]) -> None:
    chaos, docker = stack

    with pytest.raises(RuntimeError, match="inside the cut"), chaos.cut_database("paused"):
        raise RuntimeError("inside the cut")

    assert [(a.action, a.container) for a in chaos.acts] == [
        ("cut", "pg0000000000"),
        ("restore", "pg0000000000"),
    ]
    assert ("docker", "pause", "pg0000000000") in docker.ran
    assert ("docker", "unpause", "pg0000000000") in docker.ran
