"""The cut tests' reading of a run against the SC-009 pass line (`tests/database_cut.py`).

Run without the stack: docker goes to a stand-in, and the logs and the
fakes' records are written here.
"""

import json
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import database_cut
from database_cut import (
    CUT_SECONDS,
    IN_FLIGHT_WITHIN,
    NEW_ACTION_WITHIN,
    Action,
    ContainerEvent,
    EventLog,
    Measured,
)
from fake_provider.app import default_scenarios

T0 = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def measured(actions: list[Action], end: float | None, **more: Any) -> Measured:
    return Measured(
        loss=at(0),
        back_at=at(90),
        actions=actions,
        in_flight_end=None if end is None else at(end),
        in_flight_how="the container died",
        old_sources={"172.20.0.5"},
        old_epoch=1,
        **more,
    )


def test_a_new_action_within_the_line_or_after_the_database_is_back_passes() -> None:
    run = measured(
        [
            Action("model call", at(-3), "172.20.0.5"),
            Action("model call", at(NEW_ACTION_WITHIN), "172.20.0.5"),
            Action("container start", at(91), "sandbox-1", 1),
            Action("model call", at(100), "172.20.0.6"),
        ],
        end=30,
    )

    assert run.problems() == []


def test_a_new_action_past_the_line_while_the_database_is_gone_is_a_miss() -> None:
    run = measured([Action("container start", at(NEW_ACTION_WITHIN + 0.1), "sandbox-1", 1)], 30)

    assert run.problems() == ["new action container start by sandbox-1 +5.1 s after the loss"]


def test_an_action_of_the_old_holder_after_a_takeover_is_a_miss() -> None:
    late = [
        Action("model call", at(110), "172.20.0.5"),
        Action("container start", at(111), "sandbox-2", 1),
        Action("model call", at(112), "172.20.0.6"),
    ]
    run = measured(late, 30, takeover_at=at(100))

    assert run.late_actions() == late[:2]


def test_in_flight_work_past_its_line_or_never_ended_is_a_miss_after_the_new_actions() -> None:
    late = measured([Action("model call", at(10), "172.20.0.5")], IN_FLIGHT_WITHIN + 1)
    never = measured([], None)

    assert measured([], IN_FLIGHT_WITHIN).problems() == []
    assert late.problems() == [
        "new action model call by 172.20.0.5 +10.0 s after the loss",
        "in-flight work ended 61.0 s after the loss (the container died)",
    ]
    assert never.problems() == ["in-flight work did not end (the container died)"]


def test_the_record_gives_each_time_from_the_loss() -> None:
    run = measured([Action("model call", at(2), "172.20.0.5")], 40, takeover_at=at(97))

    assert run.record() == {
        "actions_after_the_loss": [["model call", "172.20.0.5", None, 2.0]],
        "back_after_seconds": 90.0,
        "in_flight_ended_after_seconds": 40.0,
        "in_flight_ended_by": "the container died",
        "takeover_after_seconds": 97.0,
        "late_actions": 0,
    }


class Docker:
    def __init__(self, answers: dict[str, str] | None = None) -> None:
        self.ran: list[tuple[str, ...]] = []
        self.answers = answers or {}

    def __call__(self, *args: str, **options: Any) -> str:
        self.ran.append(args)
        if args[:2] == ("docker", "inspect"):
            return "healthy\n"
        return self.answers.get(args[1], "")


@pytest.mark.parametrize(
    ("form", "cut", "restore"),
    [
        ("paused", ("docker", "pause", "pg"), ("docker", "unpause", "pg")),
        ("stopped", ("docker", "stop", "--time", "30", "pg"), ("docker", "start", "pg")),
    ],
)
def test_a_cut_is_restored_and_waited_for_also_when_the_body_fails(
    form: str, cut: tuple[str, ...], restore: tuple[str, ...]
) -> None:
    docker = Docker()
    heard: list[str] = []

    with (
        pytest.raises(RuntimeError, match="the body failed"),
        database_cut.cut("pg", form, docker, lambda action, _: heard.append(action)) as done,
    ):
        raise RuntimeError("the body failed")

    assert docker.ran[0] == cut
    assert docker.ran[1] == restore
    assert docker.ran[2][:4] == ("docker", "exec", "pg", "pg_isready")
    assert heard == ["cut", "restore"]
    assert done.began is not None and done.answering_at is not None
    assert done.began <= done.restore_sent <= done.answering_at  # type: ignore[operator]


def test_an_unknown_form_cuts_nothing() -> None:
    docker = Docker()

    with pytest.raises(ValueError, match="unknown form"), database_cut.cut("pg", "cut off", docker):
        pass

    assert docker.ran == []


def docker_event(action: str, name: str, seconds: float, epoch: str = "1") -> str:
    actor = {"Attributes": {"name": name, "agent-runtime.lease-epoch": epoch}}
    nano = int(at(seconds).timestamp() * 1e9)
    return json.dumps({"Action": action, "Actor": actor, "timeNano": nano})


# Stands in for `docker`: writes its arguments to the file named first, prints
# the events given in EVENTS, and keeps following like `docker events` does.
FOLLOWS = """
import json, os, sys, time
with open(sys.argv[1], "w") as out:
    json.dump(sys.argv[2:], out)
print(os.environ["EVENTS"], flush=True)
time.sleep(60)
"""


def test_container_starts_and_ends_are_followed_from_docker_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = "\n".join(
        [
            docker_event("create", "sandbox-1", 0),
            docker_event("die", "sandbox-1", 70),
            docker_event("start", "sandbox-1", 1),
            docker_event("destroy", "sandbox-1", 71),
            "not json",
            docker_event("start", "sandbox-2", 80, "2"),
        ]
    )
    monkeypatch.setenv("EVENTS", out)
    argv = tmp_path / "argv.json"

    with EventLog("job-1", at(-5), (sys.executable, "-c", FOLLOWS, str(argv))) as watched:
        deadline = time.monotonic() + 30
        while not argv.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        events = watched.events(settle=0.5)

    assert [(e.name, e.action, e.epoch) for e in events] == [
        ("sandbox-1", "start", 1),
        ("sandbox-1", "die", 1),
        ("sandbox-1", "destroy", 1),
        ("sandbox-2", "start", 2),
    ]
    assert database_cut.container_starts(events) == [
        Action("container start", events[0].at, "sandbox-1", 1),
        Action("container start", events[3].at, "sandbox-2", 2),
    ]
    called = json.loads(argv.read_text())
    assert called[0] == "events"
    assert "label=agent-runtime.job=job-1" in called
    assert called[called.index("--since") + 1] == f"{at(-5).timestamp():.3f}"


def test_in_flight_containers_end_when_the_last_of_them_died() -> None:
    events = [
        ContainerEvent("guard", "die", at(50), 1),
        ContainerEvent("sandbox", "die", at(52), 1),
    ]

    assert database_cut.ended(events, ["sandbox", "guard"]) == at(52)
    assert database_cut.ended(events[:1], ["sandbox", "guard"]) is None


def log(*entries: dict[str, Any]) -> str:
    return "\n".join(json.dumps(entry) for entry in entries)


def test_the_first_line_that_gives_the_call_up_is_its_end() -> None:
    text = log(
        {"time": at(-1).isoformat(), "message": "job halted", "job_id": "j1"},
        {"time": at(5).isoformat(), "message": "lease renewal failed", "job_id": "j1"},
        {"time": at(6).isoformat(), "message": "job dropped: the lease is gone", "job_id": "j2"},
        {"time": at(7).isoformat(), "message": "step", "job_id": "j1", "kind": "model_response"},
        {"time": at(8).isoformat(), "message": "job dropped: the lease is gone", "job_id": "j1"},
    )

    assert database_cut.given_up(text, "j1", at(0)) == (at(7), "the answer was stored")
    assert database_cut.given_up(text, "j1", at(7.5)) == (at(8), "job dropped: the lease is gone")
    assert database_cut.given_up(text, "j3", at(0)) is None


def test_a_takeover_is_the_first_claim_under_a_later_epoch() -> None:
    first = log(
        {"time": at(0).isoformat(), "message": "job claimed", "job_id": "j1", "lease_epoch": 1}
    )
    second = log(
        {"time": at(99).isoformat(), "message": "job claimed", "job_id": "j1", "lease_epoch": 3},
        {"time": at(98).isoformat(), "message": "job claimed", "job_id": "j1", "lease_epoch": 2},
    )

    assert database_cut.takeover([first, second], "j1", 1) == at(98)
    assert database_cut.takeover([first], "j1", 1) is None


def test_the_scenarios_hold_their_work_longer_than_the_in_flight_line() -> None:
    """The held answer and the command outlast the line by themselves; the short answer
    arrives inside the cut."""
    scenarios = default_scenarios()
    held = scenarios["cut-held-answer"].turns[0].delay_seconds
    inside = scenarios["cut-answer-inside"].turns[0].delay_seconds
    command = scenarios["cut-long-command"].turns[0].content[0]

    assert held == database_cut.HELD_SECONDS > IN_FLIGHT_WITHIN
    assert inside < CUT_SECONDS - NEW_ACTION_WITHIN
    assert f"sleep {database_cut.COMMAND_SECONDS:g}" in command.input["command"]  # type: ignore[union-attr]
    assert max(database_cut.COMMAND_SECONDS, CUT_SECONDS) < database_cut.SANDBOX_TIMEOUT


def test_a_run_waits_for_a_quiet_machine_and_records_the_load_it_got(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loads = iter([3.5, 2.4, 1.9, 0.5])
    slept: list[float] = []
    monkeypatch.setattr("os.getloadavg", lambda: (next(loads), 0.0, 0.0))
    monkeypatch.setattr("time.sleep", slept.append)

    assert database_cut.quiet() == 1.9
    assert slept == [5, 5]


def test_a_machine_that_stays_busy_starts_the_run_at_the_end_of_the_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("os.getloadavg", lambda: (4.0, 0.0, 0.0))
    monkeypatch.setattr("time.sleep", lambda _: None)

    assert database_cut.quiet(within=0) == 4.0
