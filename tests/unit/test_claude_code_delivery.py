"""The delivery run on stored shapes, with neither a stack nor a provider."""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpx2
import pytest

from claude_code_delivery import export, forge, probe, settings, test_delivery, verdicts, watch
from claude_code_delivery import record as r
from claude_code_workers import Workers
from integration.test_api import Api
from runtime.api.models import JobView
from runtime.store.jobs import Job
from runtime.store.kinds import JobKind
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind

JOB = UUID(int=1)
NOW = datetime.now(UTC)
MARKER = "private_marker"
SKILLS = {"app-builder": "first", "runtime-tools": "second"}
USAGE = dict(
    input_tokens=3, output_tokens=4, cache_creation_input_tokens=2, cache_read_input_tokens=1
)


def job() -> Job:
    return Job(
        id=JOB,
        status=JobStatus.RUNNING,
        spec={},
        token_budget=1000,
        tokens_used=10,
        deadline=NOW + timedelta(hours=1),
        not_before=None,
        lease_owner="one",
        lease_epoch=1,
        lease_expires_at=None,
        takeovers=0,
        cancel_requested=False,
        error=None,
        created_at=NOW,
        kind=JobKind.CLAUDE_CODE,
    )


def step(seq: int, kind: StepKind, epoch: int = 1, **payload: Any) -> Step:
    return Step(JOB, seq, kind, payload, epoch, NOW)


def request(seq: int, epoch: int = 1, used: int = 0) -> Step:
    return step(
        seq,
        StepKind.MODEL_REQUEST,
        epoch,
        request=1,
        input_bound=30,
        max_tokens=50,
        max_tokens_asked=50,
        reserved=0,
        tokens_used=used,
    )


def steps() -> list[Step]:
    return [
        step(1, StepKind.CONTAINER_STARTED, session_id=str(JOB), resume=False, skills=SKILLS),
        request(2),
        step(
            3,
            StepKind.MODEL_RESPONSE,
            request=2,
            status=200,
            tokens=10,
            usage=USAGE,
            content=[{"type": "tool_use", "name": "Write"}],
        ),
        request(4, used=10),
        step(5, StepKind.CONTAINER_STARTED, 2, session_id=str(JOB), resume=True, skills=SKILLS),
        request(6, 2, 90),
        step(7, StepKind.MODEL_RESPONSE, 2, request=6, status=529, tokens=0),
        request(8, 2, 90),
        step(9, StepKind.MODEL_RESPONSE, 2, request=8, status=200, tokens=10, usage=USAGE),
        step(10, StepKind.TOOL_INTENT, 2, name="push", operation_id="a"),
        step(11, StepKind.TOOL_RESULT, 2, is_error=False, operation_id="a"),
        step(12, StepKind.TOOL_INTENT, 2, name="open_pull_request", operation_id="b"),
        step(13, StepKind.TOOL_RESULT, 2, is_error=False, operation_id="b"),
        step(
            14,
            StepKind.CONTAINER_ENDED,
            2,
            result="Pull request 1",
            exit_code=0,
            oom_killed=False,
            is_error=False,
        ),
    ]


def good() -> r.Record:
    calls = watch.calls(steps())
    return r.Record(
        format=1,
        errors=[],
        failed_looks={},
        run=r.Run(
            provider="fake",
            commit="0" * 40,
            model=settings.MODEL,
            image="image",
            workers=2,
            started_at=NOW.isoformat(),
        ),
        preflight=r.Preflight(
            workers_match=True,
            forge_user=[200, 200],
            forge_base=[True, True],
            model=[200, 200],
            count_tokens=[200, 200],
        ),
        submission=r.Submission(
            posts=1,
            status=201,
            jobs=1,
            job_id=str(JOB),
            as_sent=True,
            created_at=NOW.isoformat(),
            deadline=NOW.isoformat(),
            job_file_sha256="job",
            sample_sha256="sample",
        ),
        starts=[
            r.Start(seq=1, epoch=1, owner="one", session=str(JOB), resume=False, skills=SKILLS),
            r.Start(seq=5, epoch=2, owner="two", session=str(JOB), resume=True, skills=SKILLS),
        ],
        calls=calls,
        cost=verdicts.cost(calls, stopped=False),
        kill=r.Kill(
            count=1,
            epoch=1,
            answered_seq=3,
            request_seq=4,
            report_bytes=1,
            session_bytes=1,
            in_flight=True,
            intents=0,
            limits_kept=True,
        ),
        operations=watch.operations(steps()),
        end=r.End(
            status="succeeded",
            takeovers=1,
            before_deadline=True,
            limits_kept=True,
            tokens_used=20,
            token_budget=1000,
            exit_code=0,
            is_error=False,
            oom_killed=False,
            seconds=42,
            containers_left=0,
        ),
        skills=r.Skills(repository=SKILLS, used=["app-builder"]),
        tests=r.Tests(runs=2, passed=1, passed_after_last_change=True, passed_before_push=True),
        forge=r.ForgeRead(
            repository="owner/name",
            base_sha="a" * 40,
            main_sha="a" * 40,
            branches=2,
            tags=0,
            head_sha="b" * 40,
            branch_fits=True,
            commits=2,
            parents=["a" * 40],
            author_is_bot=True,
            commit_operation="a",
            pulls=1,
            pull_number=1,
            pull_open=True,
            pull_into_main=True,
            pull_by_bot=True,
            pull_head_sha="b" * 40,
            pull_operation="b",
            issues=0,
        ),
        delivery=r.Delivery(
            files=[
                r.File(path=p, mode="100644", size=1, sha256="file")
                for p in settings.EXPECTED_FILES
            ],
            other_files=1,
            sample_as_submitted=True,
            bundle_sha256="bundle",
            diff_sha256="diff",
        ),
        answer=r.Answer(characters=14, names_pull_request=True),
        key=r.Key(holders_before=2, holders_after=2, hits=0),
    )


def test_retried_529_needs_no_usage_and_cost_counts_the_unanswered_reservation() -> None:
    record = good()
    assert not any(verdicts.judge(record).values())
    assert record["cost"]["reported_usd"] == pytest.approx(108.2 / 1e6)
    assert record["cost"]["uncertain_usd"] == pytest.approx(620 / 1e6)


# What the proxy stores for a call that no whole answer ended, and what the
# next claim counts for it. The reservation of `request` is 30 + 50.
ENDED: dict[str, tuple[dict[str, Any], int, int]] = {
    "refused": ({"status": 529, "tokens": 0}, 0, 0),
    "never sent": ({"status": None, "tokens": 0}, 0, 0),
    "cut before a status": ({"status": None, "cut": True, "tokens": 80}, 80, 620),
    "cut in its stream": (
        {
            "status": 200,
            "cut": True,
            "withheld": True,
            "tokens": 80,
            "usage": {"input_tokens": 9},
        },
        80,
        620,
    ),
}


@pytest.mark.parametrize("ended", ENDED)
def test_a_retried_call_passes_and_only_an_uncertain_charge_is_added(ended: str) -> None:
    payload, tokens, uncertain = ENDED[ended]
    record = good()
    before = record["cost"]
    retried = [
        *steps()[:3],
        replace(request(20), seq=20),
        step(21, StepKind.MODEL_RESPONSE, request=20, **payload),
        *steps()[3:5],
        request(6, 2, 90 + tokens),
        *steps()[6:],
    ]
    record["calls"] = watch.calls(retried)
    record["cost"] = verdicts.cost(record["calls"], stopped=False)
    record["end"]["tokens_used"] += tokens
    assert not any(verdicts.judge(record).values())
    assert record["cost"]["reported_usd"] == before["reported_usd"]
    added = record["cost"]["uncertain_usd"] - before["uncertain_usd"]
    assert added == pytest.approx(uncertain / 1e6)


def test_missing_sections_fail_all_nine_lines() -> None:
    lines = verdicts.judge(r.Record(format=1, run=good()["run"], errors=[], failed_looks={}))
    assert len(lines) == 9 and all(lines.values())


CASES: dict[str, dict[str, Any]] = {
    "submission": {
        "submission.posts": 2,
        "submission.jobs": 0,
        "submission.as_sent": False,
        "preflight.count_tokens.1": 400,
    },
    "takeover": {
        "kill.count": 0,
        "kill.intents": 1,
        "kill.limits_kept": False,
        "starts.1.epoch": 3,
        "starts.1.owner": "one",
        "starts.1.session": "new",
        "starts.1.resume": False,
        "end.takeovers": 2,
        "calls.2.tokens_used": 10,
        "calls.3.status": 529,
        "calls.3.withheld": True,
    },
    "limits": {
        "end.status": "failed",
        "end.before_deadline": False,
        "end.limits_kept": False,
        "end.tokens_used": 21,
        "end.token_budget": 19,
        "end.exit_code": 1,
        "calls.0.usage": {},
    },
    "skills": {"starts.1.skills": {}, "skills.used": []},
    "forge": {
        "forge.main_sha": "moved",
        "forge.branches": 3,
        "forge.tags": 1,
        "forge.commits": 3,
        "forge.parents": [],
        "forge.author_is_bot": False,
        "forge.pulls": 2,
        "forge.pull_open": False,
        "forge.pull_into_main": False,
        "forge.pull_by_bot": False,
        "forge.pull_head_sha": None,
        "forge.issues": 1,
        "forge.commit_operation": "b",
        "forge.pull_operation": None,
        "operations.1.ok": False,
    },
    "delivery": {"delivery.files.1.mode": "120000", "delivery.sample_as_submitted": False},
    "tests": {
        "tests.passed": 0,
        "tests.passed_after_last_change": False,
        "tests.passed_before_push": False,
    },
    "answer": {"answer.names_pull_request": False},
    "after": {
        "end.containers_left": 1,
        "key.holders_before": 3,
        "key.holders_after": 1,
        "key.hits": 1,
    },
}


@pytest.mark.parametrize("line", CASES)
def test_each_bad_field_fails_its_own_line(line: str) -> None:
    for path, value in CASES[line].items():
        record = good()
        part: Any = record
        *parents, last = path.split(".")
        for parent in parents:
            part = part[int(parent) if parent.isdigit() else parent]
        part[int(last) if last.isdigit() else last] = value
        failed = [name for name, reasons in verdicts.judge(record).items() if reasons]
        assert failed == [line], path


def test_kill_needs_every_condition() -> None:
    running, pending = job(), steps()[:4]
    assert watch.can_kill(running, pending, 1, b"x")
    assert not watch.can_kill(replace(running, status=JobStatus.QUEUED), pending, 1, b"x")
    assert not watch.can_kill(replace(running, lease_epoch=2), pending, 1, b"x")
    assert not watch.can_kill(running, pending, 0, b"x")
    assert not watch.can_kill(running, pending, 1, b"")
    assert not watch.can_kill(running, pending[:-1], 1, b"x")
    intent = step(0, StepKind.TOOL_INTENT)
    assert not watch.can_kill(running, [intent, *pending], 1, b"x")
    answer = step(5, StepKind.MODEL_RESPONSE, request=4)
    assert not watch.can_kill(running, [*pending, answer], 1, b"x")


def session(*blocks: dict[str, Any]) -> dict[str, bytes]:
    return {
        "one": b"".join(
            json.dumps(
                {
                    "type": "user" if b["type"] == "tool_result" else "assistant",
                    "message": {"content": [b]},
                }
            ).encode()
            + b"\n"
            for b in blocks
        )
    }


def use(name: str, **args: Any) -> dict[str, Any]:
    return {"type": "tool_use", "name": name, "id": "call", "input": args}


def test_session_needs_a_standalone_command_and_its_success_between_edit_and_push() -> None:
    skill = use("Skill", skill="app-builder")
    edit = use("Edit", file_path="/workspace/report.pl")
    push = use("Bash", command="perl /skills/runtime-tool.pl push <<'EOF'")
    passed = {"type": "tool_result", "tool_use_id": "call", "is_error": False}
    for command in ("perl test.pl", "perl ./test.pl", "cd /workspace && perl ./test.pl 2>&1"):
        test = use("Bash", command=command)
        checks, used = watch.activity(session(skill, edit, test, passed, push))
        assert checks["passed_before_push"] and checks["passed_after_last_change"]
        assert used == ["app-builder"]
        assert not watch.activity(session(test, passed, edit, push))[0]["passed_after_last_change"]
        assert not watch.activity(session(push, test, passed))[0]["passed_before_push"]
        assert not watch.activity(session(test, {**passed, "is_error": True}, push))[0]["passed"]
    for command in ("perl test.pl | cat", "echo perl test.pl", "cd a && cd b && perl test.pl"):
        assert not watch.activity(session(use("Bash", command=command), passed, push))[0]["runs"]
    background = use("Bash", command="perl test.pl", run_in_background=True)
    assert not watch.activity(session(background, passed, push))[0]["runs"]


@pytest.mark.parametrize("row", ["none", "matching", "different", "late"])
def test_lost_answer_never_reposts(
    row: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run = watch.Run(Workers("database", {}, ""), "fake")
    data = settings.JOB_FILE.read_bytes()
    spec = json.loads(data)
    budget, seconds = spec.pop("token_budget"), spec.pop("timeout_seconds")
    spec.pop("kind")
    if row == "different":
        spec["files"]["sample.tsv"] += "x"
    watched = AsyncMock()
    monkeypatch.setattr(run, "watch", watched)
    monkeypatch.setattr(settings, "WAIT_SECONDS", 0)
    paths = []
    servers = []

    def handle(req: httpx2.Request) -> httpx2.Response:
        paths.append((req.method, req.url.path))
        if req.method == "POST":
            raise httpx2.ReadTimeout("lost")
        if req.url.path == "/jobs":
            return httpx2.Response(200, json={"jobs": [] if row == "none" else [{"id": str(JOB)}]})
        now = datetime.now(UTC)
        found = replace(
            job(),
            spec=spec,
            token_budget=budget,
            created_at=now - timedelta(seconds=1),  # the database's clock may be behind
            deadline=now + timedelta(seconds=seconds + 60 * (row == "late")),
        )
        return httpx2.Response(200, json=JobView.model_validate(found).model_dump(mode="json"))

    @asynccontextmanager
    async def serving(database: str) -> AsyncIterator[Api]:
        servers.append(database)
        async with httpx2.AsyncClient(
            base_url="http://test", transport=httpx2.MockTransport(handle)
        ) as client:
            yield Api(client, Mock())

    monkeypatch.setattr(watch, "serving", serving)
    asyncio.run(run.submit(data))
    assert paths.count(("POST", "/jobs")) == 1
    assert len(servers) == paths.count(("GET", "/jobs")) == (2 if row == "none" else 1)
    assert run.record["submission"]["as_sent"] == (row == "matching")
    # A job that is there is watched to its end, as sent or not.
    assert watched.await_count == int(row != "none")
    assert not run.record["errors"]
    last = "submissions 0" if row == "none" else "submissions 1"
    assert capsys.readouterr().out.splitlines() == ["submitting", last]


def test_a_failed_read_or_comparison_does_not_end_the_watch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = watch.Run(Workers("database", {}, ""), "fake")
    run.record["submission"] = good()["submission"]
    sent = Mock()
    first = JobView.model_validate(job()).model_dump(mode="json")
    answers = [httpx2.ConnectError(MARKER), {"jobs": [{"id": str(JOB)}]}, first]
    get = AsyncMock(
        side_effect=[
            each
            if isinstance(each, Exception)
            else Mock(raise_for_status=lambda e=each: Mock(json=lambda: e))
            for each in answers
        ]
    )
    watched = AsyncMock()
    monkeypatch.setattr(run, "watch", watched)
    monkeypatch.setattr(settings, "POLL_SECONDS", 0)
    monkeypatch.setattr(watch, "as_sent", Mock(side_effect=KeyError(MARKER)))
    assert asyncio.run(run.find(Api(Mock(get=get), Mock()), sent, NOW, time.monotonic() + 5))
    watched.assert_awaited_once()
    assert run.record["failed_looks"] == {"ConnectError": 1}
    assert run.record["errors"] == [("compare", "KeyError")]


async def inline(fn: Callable[..., Any], *args: Any) -> Any:
    return fn(*args)


def test_look_error_then_cost_stop_still_watches_to_final(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watch, "to_thread", inline)
    run = watch.Run(Workers("database", {}, ""), "fake")
    final = replace(job(), status=JobStatus.CANCELLED, error=MARKER)
    read = AsyncMock(side_effect=[ValueError(MARKER), (job(), steps()), (final, steps())])
    monkeypatch.setattr(watch, "read", read)
    monkeypatch.setattr(settings, "COST_STOP_USD", 0.0001)
    monkeypatch.setattr(settings, "GONE_SECONDS", 0)
    monkeypatch.setattr(settings, "POLL_SECONDS", 0)
    monkeypatch.setattr(watch, "containers_left", lambda _: 0)
    api = Api(Mock(post=AsyncMock(return_value=Mock())), Mock())
    asyncio.run(run.watch(api, JobView.model_validate(job()), time.monotonic() + 5))
    assert run.record["failed_looks"] == {"ValueError": 1}
    assert not run.record["errors"]
    assert run.record["end"]["status"] == "cancelled"
    assert run.record["cost"]["stopped"]
    assert read.await_count == 3
    assert isinstance(api.client.post, AsyncMock)
    api.client.post.assert_awaited_once_with(f"/jobs/{JOB}/cancel")


def test_an_answer_the_rules_cannot_read_does_not_hide_the_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(watch, "to_thread", inline)
    run = watch.Run(Workers("database", {}, ""), "fake")
    final = replace(job(), status=JobStatus.SUCCEEDED)
    monkeypatch.setattr(watch, "read", AsyncMock(return_value=(final, steps())))
    monkeypatch.setattr(watch, "calls", Mock(side_effect=KeyError(MARKER)))
    monkeypatch.setattr(settings, "GONE_SECONDS", 0)
    monkeypatch.setattr(watch, "containers_left", lambda _: 0)
    asyncio.run(run.watch(Api(Mock(), Mock()), JobView.model_validate(job()), time.monotonic() + 5))
    assert run.record["end"]["status"] == "succeeded"
    assert run.record["failed_looks"] == {"KeyError": 1}


def test_output_omits_written_text_even_if_sealing_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workers = Workers("database", {"CLAUDE_API_KEY": MARKER}, "")
    run = watch.Run(workers, "fake", forge.Forge("owner/name", "a" * 40, MARKER))
    run.record = good()
    run.steps = steps()
    run.steps[2].payload.update(
        content=[use(MARKER, content=MARKER), {"type": "text", "text": MARKER}],
        stop_reason=MARKER,
        error_type=MARKER,
        id=MARKER,
        model=MARKER,
        usage={**USAGE, MARKER: 1},
    )
    run.steps[9].payload["input"] = {"branch": MARKER, "message": MARKER}
    run.steps[11].payload["input"] = {"title": MARKER, "body": MARKER}
    run.steps[12].payload["content"] = MARKER
    run.steps[-1].payload["result"] = "Pull request 10 " + MARKER
    run.sessions = session(use("Skill", skill=MARKER), use("Bash", command=MARKER))
    run.record["calls"] = watch.calls(run.steps)
    monkeypatch.setattr(workers, "log", lambda: [{"message": MARKER}])
    monkeypatch.setattr(probe, "holders", lambda _: 2)
    monkeypatch.setattr(forge, "read", Mock(return_value=(good()["forge"], good()["delivery"])))
    monkeypatch.setattr(export, "hits", Mock(return_value=0))
    order = []

    def seal(raw: Path, certificate: Path, out: Path) -> None:
        if (raw.parent / "record.json").is_file() and len(list(raw.iterdir())) == 4:
            order.append("seal")
        raise ValueError(MARKER)

    monkeypatch.setattr(export, "seal", seal)

    def publish(work: Path, checked: Path, names: tuple[str, ...], secrets: list[str]) -> int:
        if "raw.cms" not in names:
            order.append("publish")
        return 0

    def printed(checked: Path) -> list[str]:
        order.append("print")
        return []

    monkeypatch.setattr(export, "publish", publish)
    monkeypatch.setattr(export, "printed", printed)
    run.finish(tmp_path)
    test_delivery.finish(run, tmp_path)
    output = capsys.readouterr()
    leaked = MARKER in output.out + output.err + (tmp_path / "record.json").read_text()
    assert not leaked
    assert order == ["seal", "publish", "print"]
    assert not run.record["answer"]["names_pull_request"]
    assert run.record["errors"] == [("seal", "ValueError")]


def test_kill_rechecks_owner_once_and_reads_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watch, "to_thread", inline)
    workers = Mock(spec=Workers)
    workers.names.return_value = ["holder", "reader"]
    workers.holding.return_value = "holder"
    run = watch.Run(workers, "fake")
    first = JobView.model_validate(job())
    api = Api(Mock(), Mock())
    # A broken answer names a tool too. The coding agent never got it.
    broken = {**steps()[2].payload, "request": 4, "cut": True, "withheld": True}
    run.steps = [*steps()[:4], step(5, StepKind.MODEL_RESPONSE, **broken), request(6)]
    changed = replace(job(), lease_owner="different")
    after = [*run.steps, step(7, StepKind.MODEL_RESPONSE, request=6)]
    read = AsyncMock(side_effect=[(changed, run.steps), (job(), run.steps), (job(), after)])
    monkeypatch.setattr(watch, "read", read)
    snapshot = Mock(return_value=(7, b"x"))
    monkeypatch.setattr(watch, "snapshot", snapshot)
    asyncio.run(run.observe(api, first, job()))
    assert not workers.kill_one.called
    asyncio.run(run.observe(api, first, job()))
    workers.kill_one.assert_called_once_with("holder")
    snapshot.assert_called_with("reader", JOB, str(JOB))
    assert not run.record["kill"]["in_flight"]
    assert run.record["kill"]["answered_seq"] == 3
    assert (run.record["kill"]["report_bytes"], run.record["kill"]["session_bytes"]) == (7, 1)
    assert read.await_count == 3
    assert not run.record["errors"]
    for _ in range(2):  # Another owner within one claim is an error, noted once.
        asyncio.run(run.observe(api, first, changed))
    assert run.record["errors"] == [("owner", "Changed")]


def test_preflight_refuses_each_failed_question_and_an_extra_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = good()["preflight"]
    assert probe.ready(before)
    for name in ("workers_match", "forge_user", "forge_base", "model", "count_tokens"):
        changed: Any = before.copy()
        changed[name] = False if name == "workers_match" else [False, False]
        assert not probe.ready(changed)
    workers = Workers("database", {"CLAUDE_API_KEY": MARKER}, "")
    monkeypatch.setattr(workers, "names", lambda **kw: ["one", "two"])
    names = ["one", "two"]

    def inspect(command: str, *args: str) -> str:
        if command == "ps":
            return " ".join(names)
        return json.dumps([{"Name": "/" + n, "Config": {"Env": ["name=" + MARKER]}} for n in args])

    monkeypatch.setattr(probe, "docker_cli", inspect)
    assert probe.holders(workers) == 2
    names.append("third")
    with pytest.raises(ValueError, match="Unexpected key holders"):
        probe.holders(workers)
