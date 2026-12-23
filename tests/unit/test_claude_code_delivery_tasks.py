"""The delivery run's tasks: what each submits, how its workers are lost and how it is judged."""

import asyncio
import hashlib
import json
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock
from uuid import UUID

import pytest
from test_claude_code_delivery import JOB, MARKER, NOW, SKILLS, USAGE, good, job, step
from test_claude_code_delivery_run import REPOSITORY, delivery_fixture
from test_claude_code_delivery_watch import FIRST, NO_API, inline

from claude_code_delivery import conftest, probe, settings, verdicts, watch
from claude_code_delivery import record as r
from claude_code_workers import Workers
from fake_provider.scenario import ToolUseBlock, load_scenarios
from runtime.api.models import JobSubmission
from runtime.store.jobs import Job
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind

SPEC = "A tab is shown as →.\n"


@pytest.fixture
def spec(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A small text in the place of the fetched specification."""
    path = tmp_path / "spec.txt"
    path.write_text(SPEC)
    monkeypatch.setattr(settings, "SPEC_FILE", path)
    monkeypatch.setattr(settings, "SPEC_SHA256", hashlib.sha256(SPEC.encode()).hexdigest())
    return path


# What each task submits


@pytest.mark.parametrize("name", [None, "", *settings.TASKS])
def test_a_task_is_named_or_the_dashboard(name: str | None) -> None:
    environ = {} if name is None else {"CLAUDE_CODE_DELIVERY_TASK": name}
    assert settings.task(environ).name == (name or "dashboard")


def test_an_unknown_task_is_refused_without_its_value() -> None:
    with pytest.raises(ValueError) as raised:
        settings.task({"CLAUDE_CODE_DELIVERY_TASK": MARKER})
    assert str(raised.value) == settings.BAD_TASK


def test_one_worker_more_than_are_lost() -> None:
    found = {t.name: (t.kills, t.answers, t.stop_tool, t.workers) for t in settings.TASKS.values()}
    assert found == {
        "dashboard": (1, 0, "", 2),
        "markdown": (3, 2, "", 4),
        "markdown-kills": (5, 2, "", 6),
        "markdown-push": (0, 0, "push", 2),
        "markdown-haiku": (3, 2, "", 4),
        "site": (3, 2, "", 4),
        "site-kills": (5, 2, "", 6),
    }
    assert settings.DASHBOARD.files == ("README.md", "report.pl", "sample.tsv", "test.pl")
    markdown = settings.TASKS["markdown"]
    assert markdown.files == ("README.md", "markdown.pl", "spec.txt", "test.pl")
    site = settings.TASKS["site"]
    assert site.files == ("README.md", "markdown.pl", "site.pl", "spec.txt", "test.pl")
    assert (site.built, site.given) == (markdown.built, markdown.given)
    assert settings.TASKS["site-kills"].files == site.files


def test_the_dashboard_submits_its_file_and_the_markdown_tasks_the_same_job(spec: Path) -> None:
    assert settings.DASHBOARD.submission() == settings.JOB_FILE.read_bytes()
    submitted = {t.name: t.submission() for t in settings.TASKS.values()}
    del submitted["dashboard"]
    haiku = submitted.pop("markdown-haiku")
    sites = [json.loads(submitted.pop(name)) for name in ("site", "site-kills")]
    assert len(submitted) == 3 and len(set(submitted.values())) == 1
    markdown = json.loads(submitted["markdown"])
    # Only the model is another one.
    assert json.loads(haiku) == {**markdown, "model": "claude-haiku-5-5"}
    prompts = [site["prompt"] for site in sites]
    assert sites == [{**markdown, "prompt": prompt} for prompt in prompts]
    assert len({markdown["prompt"], *prompts}) == 3


@pytest.mark.parametrize("name", [name for name in settings.TASKS if name != "dashboard"])
def test_a_task_with_the_specification_submits_it_and_only_another_app(
    name: str, spec: Path
) -> None:
    task = settings.TASKS[name]
    sent = JobSubmission.model_validate_json(task.submission())
    assert sent.model == task.model
    assert sent.files == {"spec.txt": SPEC}
    assert watch.sample(task) == SPEC.encode()
    # All but the app is the dashboard's.
    ours, theirs = (
        {k: v for k, v in json.loads(path.read_bytes()).items() if k not in ("prompt", "files")}
        for path in (task.job_file, settings.JOB_FILE)
    )
    assert ours == theirs
    assert "files" not in json.loads(task.job_file.read_bytes())


@pytest.mark.parametrize("name", settings.TASKS)
def test_the_job_asks_for_each_file_that_has_to_be_there(name: str) -> None:
    task = settings.TASKS[name]
    prompt = json.loads(task.job_file.read_bytes())["prompt"]
    assert [path for path in task.files if f"`{path}`" not in prompt] == []


@pytest.mark.parametrize("found", ["changed", "missing"])
@pytest.mark.parametrize("name", ["markdown", "site"])
def test_another_specification_starts_nothing(
    name: str, found: str, spec: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivery, _, seen = delivery_fixture("fake", monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_DELIVERY_TASK", name)
    docker = Mock()
    monkeypatch.setattr(conftest, "docker", docker)
    if found == "changed":
        spec.write_text(SPEC + "\n")
    else:
        spec.unlink()
    with pytest.raises(ValueError) as raised:
        next(delivery)
    assert str(raised.value) == settings.BAD_SPEC
    assert not seen and not docker.called


@pytest.mark.parametrize("name", settings.TASKS)
def test_a_paid_run_on_another_tasks_model_starts_nothing(
    name: str, spec: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivery, _, seen = delivery_fixture("claude", monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_DELIVERY_TASK", name)
    (other,) = settings.USD_PER_MILLION.keys() - {settings.TASKS[name].model}
    monkeypatch.setenv("CLAUDE_CODE_CHECK_MODEL", other)
    with pytest.raises(ValueError) as raised:
        next(delivery)
    assert str(raised.value) == settings.BAD_MODEL
    assert not seen


@pytest.mark.parametrize("provider", settings.PROVIDERS)
@pytest.mark.parametrize("name", settings.TASKS)
def test_the_set_up_has_the_tasks_workers_stop_point_and_scenario(
    name: str, provider: str, spec: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivery, workers, seen = delivery_fixture(provider, monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_DELIVERY_TASK", name)
    monkeypatch.setenv("CLAUDE_CODE_CHECK_MODEL", settings.TASKS[name].model)
    docker = Mock()
    monkeypatch.setattr(conftest, "docker", docker)
    run = next(delivery)
    assert next(delivery, None) is None
    task = settings.TASKS[name]
    assert run.task is task and not run.record["errors"]
    assert run.record["run"]["model"] == task.model
    workers.up.assert_called_once_with(task.workers)
    stops = name == "markdown-push"
    assert (settings.FAILPOINT_OVERLAY in seen["files"]) is stops
    stop = {"FAILPOINT": "after_tool_ran", "FAILPOINT_TOOL": "push"} if stops else {}
    assert workers.env == {**REPOSITORY.settings(), **stop}
    # The packaged scenario is the dashboard's. The Claude API needs none.
    assert docker.call_count == (provider == "fake" and name != "dashboard")
    for call in docker.call_args_list:
        assert str(settings.SCENARIOS_OVERLAY) in call.args
        assert call.args[-2:] == ("--no-deps", "fake-provider")


# The fake provider's part


SCENARIOS = load_scenarios(settings.HERE / "scenarios")
SCENARIO = SCENARIOS[settings.MODEL]


def called(turn: int) -> dict[str, Any]:
    block = SCENARIO.turns[turn].content[-1]
    assert isinstance(block, ToolUseBlock)
    return block.input


def test_every_model_of_a_task_has_its_rates_and_plays_the_same_scenario() -> None:
    models = {task.model for task in settings.TASKS.values()}
    assert models == settings.USD_PER_MILLION.keys() == SCENARIOS.keys()
    assert all(scenario == SCENARIO for scenario in SCENARIOS.values())


@pytest.mark.parametrize("missed", [0, 2])
@pytest.mark.parametrize("kills", [0, 3, 5])
def test_the_scenario_is_slow_often_enough_for_each_kill(kills: int, missed: int) -> None:
    """A claim is killed in a slow answer after two whole ones. The next gets that turn again."""
    assert called(1)["file_path"] == "/workspace/markdown.pl"
    slow = [turn.delay_seconds >= 8 for turn in SCENARIO.turns]
    done = answers = turn = 0
    while turn < len(slow):
        if done < kills and answers >= 2 and slow[turn]:
            if not missed:
                done, answers = done + 1, 0
                continue
            missed -= 1
        answers, turn = answers + 1, turn + 1
    assert done == kills
    last = SCENARIO.turns[-1].content[-1]
    assert last.type == "text" and watch.names_pull(last.text, 1)


def test_the_scenario_pushes_twice_with_the_same_words() -> None:
    """After an interrupted push the fake gives the next turn, and the same words are the same
    operation. After a stored result the runtime answers from its log."""
    commands = [called(turn).get("command", "") for turn in range(len(SCENARIO.turns) - 1)]
    pushes = [index for index, each in enumerate(commands) if "runtime-tool.pl push" in each]
    assert len(pushes) == 2 and pushes[1] == pushes[0] + 1
    assert commands[pushes[0]] == commands[pushes[1]]
    assert commands[pushes[0] - 1] == "perl test.pl"
    assert "open_pull_request" in commands[pushes[1] + 1]


def test_the_scenarios_scripts_pass_their_own_test(tmp_path: Path) -> None:
    files = [called(turn) for turn in range(1, 5)]
    for each in files:
        (tmp_path / Path(each["file_path"]).name).write_text(each["content"])
    # With the given file, all that `site` has to deliver.
    written = {path.name for path in tmp_path.iterdir()}
    assert written == {"markdown.pl", "test.pl", "README.md", "site.pl"}
    assert written == {*settings.TASKS["site"].files} - {"spec.txt"}
    (tmp_path / "in").mkdir()
    (tmp_path / "the out").mkdir()  # a shell would split it
    (tmp_path / "in" / "page.md").write_text("aaa\n")
    for script, printed in ((["test.pl"], "ok\n"), (["site.pl", "in", "the out"], "")):
        ran = subprocess.run(  # noqa: S603 - the scenario's own scripts
            ["perl", "-w", *script],  # noqa: S607 - perl from PATH
            cwd=tmp_path, capture_output=True, text=True, check=True, timeout=10,
        )  # fmt: skip
        assert (ran.stdout, ran.stderr) == (printed, "")
    assert (tmp_path / "the out" / "page.html").read_text() == "<p>aaa</p>\n"


# The kills


class Sim:
    """A job on workers "w1", "w2" and so on. Each look finds one answer more, in the next claim
    once the holder is gone. It ends in the claim that nobody kills."""

    def __init__(self, task: settings.Task, monkeypatch: pytest.MonkeyPatch) -> None:
        self.task = task
        self.steps: list[Step] = []
        self.epoch = 0
        self.running = [f"w{n}" for n in range(1, task.workers + 1)]
        self.targets: list[str] = []
        workers = Mock(spec=Workers)
        workers.names.side_effect = lambda **_: sorted(self.running)
        workers.holding.side_effect = lambda owner: owner
        workers.kill_one.side_effect = self.kill
        self.workers = workers
        self.run = watch.Run(workers, "fake", task)
        monkeypatch.setattr(watch, "read", self.read)
        monkeypatch.setattr(watch, "to_thread", inline)
        monkeypatch.setattr(watch, "snapshot", Mock(side_effect=self.snapshot))
        monkeypatch.setattr(watch, "hold", lambda *_: MagicMock(poll=lambda: None))
        monkeypatch.setattr(watch, "held_bytes", lambda _: b"")
        monkeypatch.setattr(watch, "containers_left", lambda _: 0)
        monkeypatch.setattr(watch, "ended_at", lambda _: NOW)
        for name in ("POLL_SECONDS", "SLOW_POLL_SECONDS", "GONE_SECONDS"):
            monkeypatch.setattr(settings, name, 0)

    @property
    def holder(self) -> str:
        return f"w{self.epoch}"

    def add(self, kind: StepKind, **payload: Any) -> int:
        seq = len(self.steps) + 1
        self.steps.append(step(seq, kind, self.epoch, **payload))
        return seq

    def ask(self) -> None:
        self.add(
            StepKind.MODEL_REQUEST, request=1, input_bound=30, max_tokens=50,
            max_tokens_asked=50, reserved=0, tokens_used=0,
        )  # fmt: skip

    def answers(self, epoch: int) -> int:
        return sum(s.kind == StepKind.MODEL_RESPONSE and s.lease_epoch == epoch for s in self.steps)

    def kill(self, name: str) -> None:
        self.targets.append(name)
        assert self.answers(self.epoch) == self.task.answers
        self.running.remove(name)

    def snapshot(self, worker: str, job_id: UUID, session: str, built: str) -> tuple[int, bytes]:
        assert worker in self.running and built == self.task.built
        return 7, b"x"

    async def read(self, engine: Any, job_id: UUID) -> tuple[Job, list[Step]]:
        lease = NOW.replace(year=NOW.year + 1)
        if not self.epoch or self.holder not in self.running:
            self.epoch += 1
            self.add(
                StepKind.CONTAINER_STARTED, session_id=str(JOB), resume=self.epoch > 1,
                skills=SKILLS,
            )  # fmt: skip
            self.ask()
        elif self.answers(self.epoch) < self.task.answers or self.epoch > self.task.kills:
            self.add(
                StepKind.MODEL_RESPONSE, request=len(self.steps), status=200, tokens=10,
                usage=USAGE, content=[{"type": "tool_use", "name": "Bash"}],
            )  # fmt: skip
            self.ask()
        ended = self.epoch > self.task.kills and self.answers(self.epoch) == 3
        found = replace(
            job(), lease_owner=self.holder, lease_epoch=self.epoch, lease_expires_at=lease,
            takeovers=self.epoch - 1, status=JobStatus.SUCCEEDED if ended else JobStatus.RUNNING,
        )  # fmt: skip
        return found, list(self.steps)

    def watch(self) -> None:
        asyncio.run(asyncio.wait_for(self.run.watch(NO_API, FIRST, time.monotonic() + 5), 10))
        assert self.run.record["end"]["status"] == "succeeded"


@pytest.mark.parametrize("name", settings.TASKS)
def test_each_claim_is_killed_on_its_own_worker_after_the_tasks_answers(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = settings.TASKS[name]
    sim = Sim(task, monkeypatch)
    sim.watch()
    assert sim.targets == [f"w{n}" for n in range(1, task.kills + 1)]
    kills = sim.run.record["kills"]
    assert [kill["epoch"] for kill in kills] == list(range(1, task.kills + 1))
    assert all(k["count"] == 1 and k["in_flight"] and k["limits_kept"] for k in kills)
    assert not sim.run.record["failed_looks"] and not sim.run.record["errors"]


def test_a_kill_confirmed_in_the_next_claim_never_hits_the_old_holder_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim = Sim(settings.TASKS["markdown"], monkeypatch)
    lost = iter(range(3))  # Docker lists nothing until the next claim has its two answers.

    def names(**_: Any) -> list[str]:
        if "w1" not in sim.running and next(lost, None) is not None:
            raise subprocess.TimeoutExpired("docker", 90)
        return sorted(sim.running)

    sim.workers.names.side_effect = names
    sim.watch()
    assert sim.targets == ["w1", "w2", "w3"]
    assert [kill["epoch"] for kill in sim.run.record["kills"]] == [1, 2, 3]


def test_looks_stay_fast_until_the_last_kill(monkeypatch: pytest.MonkeyPatch) -> None:
    sim = Sim(settings.TASKS["markdown"], monkeypatch)
    for name, value in (("POLL_SECONDS", 0.2), ("SLOW_POLL_SECONDS", 1.0)):
        monkeypatch.setattr(settings, name, value)
    pauses: set[tuple[int, float]] = set()

    async def sleep(seconds: float) -> None:
        if seconds:
            pauses.add((len(sim.targets), seconds))

    monkeypatch.setattr(asyncio, "sleep", sleep)
    sim.watch()
    assert pauses == {(0, 0.2), (1, 0.2), (2, 0.2), (3, 1.0)}


def claim(epoch: int, first: int, answers: int, **last: Any) -> list[Step]:
    """A claim with this many answers and then an open request."""
    found = [step(first, StepKind.CONTAINER_STARTED, epoch)]
    for seq in range(first + 1, first + 1 + 2 * answers, 2):
        found.append(step(seq, StepKind.MODEL_REQUEST, epoch))
        payload = {"status": 200, **(last if seq == first + 2 * answers - 1 else {})}
        found.append(step(seq + 1, StepKind.MODEL_RESPONSE, epoch, request=seq, **payload))
    return [*found, step(first + 1 + 2 * answers, StepKind.MODEL_REQUEST, epoch)]


def test_a_later_claim_needs_its_own_answers_and_only_killed_claims_before_it() -> None:
    second = replace(job(), lease_epoch=2)
    steps = [*claim(1, 1, 2), *claim(2, 7, 2)]

    def fits(found: list[Step], killed: list[int], row: Job = second) -> bool:
        return watch.can_kill(row, found, 1, b"x", 2, killed)

    assert fits(steps, [1])
    # Claim 1 asked the model and was not killed.
    assert not fits(steps, [])
    # Claim 2 has one answer of its own. Those of claim 1 do not count.
    assert not fits([*claim(1, 1, 2), *claim(2, 7, 1)], [1])
    # One that was refused is no answer.
    assert not fits([*claim(1, 1, 2), *claim(2, 7, 2, status=529)], [1])
    # Nor is one that broke off, or that the runtime held back.
    assert not fits([*claim(1, 1, 2), *claim(2, 7, 2, cut=True)], [1])
    assert not fits([*claim(1, 1, 2), *claim(2, 7, 2, withheld=True)], [1])
    # The open request is the killed claim's, and claim 2 has not asked yet.
    assert not watch.can_kill(second, claim(1, 1, 2), 1, b"x", 0, [1])
    # The lease of a killed worker has not run out.
    assert not fits(claim(1, 1, 2), [1], job())


# The verdicts


def run_of(name: str) -> r.Record:
    """A good record of the task: every lost claim, and the one that delivers."""
    task = settings.TASKS[name]
    steps: list[Step] = []
    used = 0

    def add(epoch: int, kind: StepKind, **payload: Any) -> int:
        steps.append(step(len(steps) + 1, kind, epoch, **payload))
        return len(steps)

    def ask(epoch: int, *, answered: bool) -> int:
        nonlocal used
        seq = add(
            epoch, StepKind.MODEL_REQUEST, request=1, input_bound=30, max_tokens=50,
            max_tokens_asked=50, reserved=0, tokens_used=used,
        )  # fmt: skip
        if answered:
            add(epoch, StepKind.MODEL_RESPONSE, request=seq, status=200, tokens=10, usage=USAGE)
        used += 10 if answered else 80
        return seq

    record = good()
    record["kills"] = []
    record["starts"] = []
    for epoch in range(1, task.workers + 1):
        seq = add(epoch, StepKind.CONTAINER_STARTED)
        record["starts"].append(
            r.Start(
                seq=seq,
                epoch=epoch,
                owner=f"w{epoch}",
                session=str(JOB),
                resume=epoch > 1,
                skills=SKILLS,
            )
        )
        for _ in range(2):
            ask(epoch, answered=True)
        if epoch <= task.kills:
            open_call = ask(epoch, answered=False)
            kill = good()["kills"][0]
            kill.update({"epoch": epoch, "answered_seq": open_call - 1, "request_seq": open_call})
            record["kills"].append(kill)
        if epoch == (1 if task.stop_tool else task.workers):
            add(epoch, StepKind.TOOL_INTENT, name="push", operation_id="a")
    add(task.workers, StepKind.TOOL_RESULT, is_error=False, operation_id="a")
    add(task.workers, StepKind.TOOL_INTENT, name="open_pull_request", operation_id="b")
    add(task.workers, StepKind.TOOL_RESULT, is_error=False, operation_id="b")
    if task.stop_tool:
        record["stop"] = r.Stop(intents=1, results=0, exit_code=137)
    record["run"].update({"task": name, "workers": task.workers})
    record["calls"] = watch.calls(steps)
    record["operations"] = watch.operations(steps)
    record["thinking"] = [r.Thinking(before=4, kept=4, refused=0)] * (task.workers - 1)
    record["end"]["takeovers"] = task.workers - 1
    record["end"]["tokens_used"] = sum(c["tokens"] for c in record["calls"])
    record["preflight"] = r.Preflight(
        workers_match=True,
        forge_user=[200] * task.workers,
        forge_base=[True] * task.workers,
        model=[200] * task.workers,
        count_tokens=[200] * task.workers,
        wrong=[],
    )
    record["delivery"]["files"] = [
        r.File(path=path, mode="100644", size=1, sha256="file") for path in task.files
    ]
    record["key"].update({"holders_before": task.workers, "holders_after": task.workers})
    return record


def failed(record: r.Record) -> list[str]:
    return [line for line, reasons in verdicts.judge(record).items() if reasons]


@pytest.mark.parametrize("name", settings.TASKS)
def test_a_good_run_of_each_task_passes_and_not_as_another_task(name: str) -> None:
    record, task = run_of(name), settings.TASKS[name]
    assert not failed(record)
    for other in settings.TASKS.values():
        record["run"]["task"] = other.name
        lines = failed(record)
        # Not told apart here: a task on another model, which the runtime holds every call to.
        lost = (task.kills, task.stop_tool) == (other.kills, other.stop_tool)
        assert ("takeover" not in lines) is lost
        assert ("delivery" not in lines) is (task.files == other.files)
        assert (not lines) is (lost and task.files == other.files)


# One broken rule each on a good run of `markdown` or `site`: claims 1 to 3 killed, 4 delivers.
KILLS: dict[str, dict[str, Any]] = {
    "a later kill is not confirmed": {"kills.2.count": 0},
    "a later claim lost a limit": {"kills.1.limits_kept": False},
    "a later kill found no file": {"kills.1.report_bytes": 0},
    "a later kill found no session": {"kills.2.session_bytes": 0},
    "a later kill names a request of another claim": {"kills.1.request_seq": 18},  # claim 3's
    "a later worker had lost the lease": {"kills.2.lease_left": 0},
    "a later killed claim had an intent": {"kills.1.intents": 1},
    "a kill that skipped a claim": {"kills.1.epoch": 3, "kills.1.request_seq": 18},
    "a last start that skipped a claim": {"starts.3.epoch": 5},
    "a third start that is new": {"starts.2.resume": False},
    "a third session": {"starts.2.session": "new"},
    "an owner that came back": {"starts.2.owner": "w1"},
    "a takeover more": {"end.takeovers": 4},
    "a first claim killed after one answer": {"calls.0.status": 529},
    "a later claim killed after one whole answer": {"calls.3.withheld": True},
    "a middle claim without an answer": {"calls.3.status": 529, "calls.4.status": 529},
    "charges lost at the second takeover": {"calls.6.tokens_used": 100},
    "charges lost at the third takeover": {"calls.9.tokens_used": 200},
    "a reservation at the second takeover": {"calls.6.reserved": 1},
    "thinking lost at the second takeover": {"thinking.1": r.Thinking(before=4, kept=3, refused=0)},
    "a refused block at the third takeover": {
        "thinking.2": r.Thinking(before=4, kept=4, refused=1)
    },
    "a takeover that nobody compared": {"thinking": [r.Thinking(before=4, kept=4, refused=0)] * 2},
}
# The same for `markdown-push`: claim 1 ends at its push, claim 2 delivers.
PUSH: dict[str, dict[str, Any]] = {
    "no intent of the first claim": {"stop.intents": 0},
    "two intents of the first claim": {"stop.intents": 2},
    "a result of the first claim": {"stop.results": 1},
    "a worker that ended otherwise": {"stop.exit_code": 1},
    "a worker that is not there": {"stop.exit_code": None},
    "the harness killed it": {"kills": good()["kills"]},
    "a new session": {"starts.1.resume": False},
    "the same worker": {"starts.1.owner": "w1"},
}


def broken(record: Any, fields: dict[str, Any]) -> r.Record:
    for path, value in fields.items():
        part = record
        *parents, last = path.split(".")
        for parent in parents:
            part = part[int(parent) if parent.isdigit() else parent]
        part[int(last) if last.isdigit() else last] = value
    found: r.Record = record
    return found


@pytest.mark.parametrize(
    ("name", "fields"),
    [
        *(("markdown", each) for each in KILLS.values()),
        *(("site", each) for each in KILLS.values()),
        *(("markdown-push", e) for e in PUSH.values()),
    ],
    ids=[*KILLS, *(f"site: {each}" for each in KILLS), *PUSH],
)
def test_one_broken_rule_of_a_task_fails_its_takeover_only(
    name: str, fields: dict[str, Any]
) -> None:
    assert failed(broken(run_of(name), fields)) == ["takeover"]


def test_a_push_run_without_its_stop_point_fails_the_takeover() -> None:
    record = run_of("markdown-push")
    del record["stop"]
    assert failed(record) == ["takeover"]


def test_a_job_that_was_too_short_for_the_last_kill_fails_the_takeover_only() -> None:
    """It ended in claim 3, unkilled: a good delivery, and not what the task asks for."""
    record = run_of("markdown")
    record["kills"].pop()
    record["starts"].pop()
    record["thinking"].pop()
    record["end"]["takeovers"] = 2
    record["calls"] = [c for c in record["calls"] if c["epoch"] < 4]
    record["end"]["tokens_used"] = sum(c["tokens"] for c in record["calls"])
    for operation in record["operations"]:
        operation["epoch"] = 3
    problems = verdicts.judge(record)
    assert problems.pop("takeover") == ["The number of kills is not the task's."]
    assert not any(problems.values())


@pytest.mark.parametrize(
    ("name", "operation", "epoch"),
    [("markdown", 0, 5), ("site", 0, 5), ("markdown-push", 0, 2), ("markdown-push", 1, 1)],
    ids=[
        "a push after the last claim",
        "site: a push after the last claim",
        "a push of the second claim",
        "a pull of the first claim",
    ],
)
def test_an_operation_counts_only_in_its_own_claim(name: str, operation: int, epoch: int) -> None:
    record = run_of(name)
    record["operations"][operation]["epoch"] = epoch
    assert failed(record) == ["forge"]


@pytest.mark.parametrize(
    ("name", "path"), [(task.name, path) for task in settings.TASKS.values() for path in task.files]
)
def test_each_of_the_tasks_own_files_has_to_be_there(name: str, path: str) -> None:
    record = run_of(name)
    files = record["delivery"]["files"]
    record["delivery"]["files"] = [each for each in files if each["path"] != path]
    assert failed(record) == ["delivery"]


def test_a_missing_website_builder_fails_only_the_task_that_asks_for_it() -> None:
    record = run_of("site")
    files = record["delivery"]["files"]
    record["delivery"]["files"] = [each for each in files if each["path"] != "site.pl"]
    assert failed(record) == ["delivery"]
    record["run"]["task"] = "markdown"
    assert not failed(record)


@pytest.mark.parametrize("when", ["holders_before", "holders_after"])
def test_every_worker_of_the_task_holds_the_key(when: str) -> None:
    assert failed(broken(run_of("markdown"), {f"key.{when}": 2})) == ["after"]


def test_every_worker_of_the_task_answers_the_free_questions() -> None:
    record = run_of("markdown")
    record["preflight"] = good()["preflight"]  # of two workers
    assert failed(record) == ["submission"]


@pytest.mark.parametrize(
    ("change", "stop"),
    [
        ("none", r.Stop(intents=1, results=0, exit_code=137)),
        ("result", r.Stop(intents=1, results=1, exit_code=137)),
        ("no effect, so run again", r.Stop(intents=2, results=0, exit_code=137)),
        ("other tool", r.Stop(intents=0, results=0, exit_code=137)),
        ("another owner", r.Stop(intents=1, results=0, exit_code=None)),
    ],
)
def test_the_stop_point_is_read_from_claim_1_and_its_worker(
    change: str, stop: r.Stop, monkeypatch: pytest.MonkeyPatch
) -> None:
    workers = Mock(spec=Workers)
    workers.names.side_effect = lambda *, include_exited: ["running", "ended"]
    workers.hostname.side_effect = {"running": "w2", "ended": "w1"}.get
    codes = {"running": "0\n", "ended": "137\n"}
    monkeypatch.setattr(watch, "docker_cli", lambda *args: codes[args[-1]])
    monkeypatch.setattr(probe, "holders", lambda _: 2)
    workers.log.return_value = []
    run = watch.Run(workers, "claude", settings.TASKS["markdown-push"])
    run.record["key"] = good()["key"]
    run.owners = {1: "w3-7" if change == "another owner" else "w1-7", 2: "w2-7"}
    name = "open_pull_request" if change == "other tool" else "push"
    started = {"session_id": str(JOB), "skills": SKILLS}
    run.steps = [
        step(1, StepKind.CONTAINER_STARTED, 1, resume=False, **started),
        step(2, StepKind.TOOL_INTENT, 1, name=name, operation_id="a"),
        step(3, StepKind.CONTAINER_STARTED, 2, resume=True, **started),
        step(5, StepKind.TOOL_RESULT, 1 if change == "result" else 2, operation_id="a",
             is_error=False),
    ]  # fmt: skip
    if change.startswith("no effect"):
        run.steps.insert(3, step(4, StepKind.TOOL_INTENT, 2, name="push", operation_id="a"))
    run.finish(Path())
    assert run.record["stop"] == stop
    assert not run.record["errors"]
