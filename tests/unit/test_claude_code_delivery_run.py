"""One run around its job: the set-up, the free questions, the last read and what leaves the run."""

import asyncio
import inspect
import itertools
import json
import os
import re
import runpy
import secrets
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from functools import partial
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from test_claude_code_delivery import (
    JOB,
    MARKER,
    SKILLS,
    USAGE,
    good,
    ran,
    result,
    session,
    step,
    steps,
    use,
)
from test_claude_code_delivery_watch import OTHER, sent

import claude_code_project
from claude_code_delivery import (
    conftest,
    export,
    forge,
    probe,
    settings,
    test_delivery,
    verdicts,
    watch,
)
from claude_code_delivery import record as r
from claude_code_workers import COMPOSE_FILE, IMAGE, Workers
from lab.conftest import BOT
from runtime.store.steps import StepKind
from runtime.worker.model_proxy import FORWARDED_BETAS
from time_limit import rest

REPOSITORY = forge.Forge("owner/name", "a" * 40, "token")


@pytest.fixture(autouse=True)
def _no_pause_between_two_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "TRY_PAUSE_SECONDS", 0)


@pytest.mark.parametrize(
    ("chosen", "model", "key", "refused"),
    [
        ("fake", "", "", ""),
        ("claude", settings.MODEL, MARKER, ""),
        ("", settings.MODEL, MARKER, settings.BAD_PROVIDER),
        (MARKER, settings.MODEL, MARKER, settings.BAD_PROVIDER),
        ("claude", MARKER, MARKER, settings.BAD_MODEL),
        ("claude", settings.MODEL, "", settings.NO_KEY),
    ],
    ids=["fake", "claude", "no provider", "another provider", "another model", "no key"],
)
def test_the_api_needs_the_named_model_and_a_key(
    chosen: str, model: str, key: str, refused: str
) -> None:
    environ = {
        "CLAUDE_CODE_CHECK_PROVIDER": chosen,
        "CLAUDE_CODE_CHECK_MODEL": model,
        "CLAUDE_API_KEY": key,
    }
    if not refused:
        assert settings.provider(environ) == chosen
        return
    with pytest.raises(ValueError) as raised:
        settings.provider(environ)
    assert str(raised.value) == refused  # One of the fixed sentences: no value is quoted.


def delivery_fixture(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[Iterator[watch.Run], Any, dict[str, Any]]:
    """The `delivery` fixture on stand-ins for Docker and Gitea, before its first step.

    Returns it, its workers, and what it had when it started Gitea and the workers.
    """
    monkeypatch.setenv("CLAUDE_CODE_CHECK_PROVIDER", provider)
    monkeypatch.setenv("CLAUDE_CODE_CHECK_MODEL", settings.MODEL)
    monkeypatch.setenv("CLAUDE_API_KEY", MARKER)
    workers = Mock(spec=Workers, env={})
    seen: dict[str, Any] = {}

    def start() -> None:
        seen.update(gitea_at=time.monotonic(), gitea_key=os.environ.get("CLAUDE_API_KEY"))

    @contextmanager
    def started(*_: Any, **chosen: Any) -> Iterator[Any]:
        seen.update(chosen, key=os.environ.get("CLAUDE_API_KEY"), keyed=claude_code_project.keyed())
        yield workers

    # Put back after the test, also when it fails before the fixture has ended.
    monkeypatch.setattr(claude_code_project, "keyed", claude_code_project.keyed)
    monkeypatch.setattr(conftest, "started", started)
    monkeypatch.setattr(conftest, "image_present", lambda: True)
    monkeypatch.setattr(forge, "start", start)
    monkeypatch.setattr(forge, "set_up", Mock(return_value=REPOSITORY))
    return inspect.unwrap(conftest.delivery)("database", "http://fake"), workers, seen


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("provider", settings.PROVIDERS)
def test_the_set_up_gives_the_key_to_the_workers_only(
    provider: str,
    fails: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    delivery, workers, seen = delivery_fixture(provider, monkeypatch)
    if fails:
        monkeypatch.setattr(forge, "set_up", Mock(side_effect=ValueError(MARKER)))
    run = next(delivery)
    kept = "CLAUDE_API_KEY" in os.environ  # A failed assertion would print the environment.
    assert seen["gitea_key"] is None and not kept
    # The free run takes the paid path, with a key of its own and never the real one.
    paid, key = provider == "claude", seen["key"] or ""
    assert seen["keyed"] and (key == MARKER) is paid and len(key) >= len(MARKER)
    assert seen["files"][:2] == [COMPOSE_FILE, settings.OVERLAY]
    assert capsys.readouterr().out == "submissions 0\n"
    # A failed set-up still gives a run, so that its evidence is written.
    assert run.record["errors"] == ([("setup", "ValueError")] if fails else [])
    assert run.repository == (None if fails else REPOSITORY)
    assert workers.env == ({} if fails else REPOSITORY.settings())
    assert workers.up.called is not fails
    assert next(delivery, None) is None and claude_code_project.keyed() is paid


@pytest.mark.parametrize(
    ("provider", "url"),
    [("fake", "http://fake-provider:8000"), ("claude", "https://api.anthropic.com")],
)
def test_the_workers_call_the_runs_own_provider(
    provider: str, url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivery, workers, seen = delivery_fixture(provider, monkeypatch)
    before = time.monotonic()
    run = next(delivery)
    assert next(delivery, None) is None
    assert seen["provider_url"] == url
    # Compose takes the last file that sets it.
    text = "".join(path.read_text() for path in seen["files"])
    assert re.findall(r"^ +ANTHROPIC_BASE_URL: (\S+)$", text, re.M)[-1] == url
    workers.up.assert_called_once_with(settings.WORKERS)
    # From the fixture's own begin, so that Gitea's start counts.
    assert before <= run.began <= seen["gitea_at"]
    assert run.provider == provider and not run.record["errors"]


def test_preflight_refuses_each_failed_question_and_an_extra_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = good()["preflight"]
    assert probe.ready(before)
    bad: dict[str, Any] = {"workers_match": False, "wrong": ["login"]}
    for name in before:
        changed: Any = {**before, name: bad.get(name, [False, False])}
        assert not probe.ready(changed), name
    workers = Workers("database", {"CLAUDE_API_KEY": MARKER}, "")
    # The killed worker still counts, among the workers and among the holders.
    monkeypatch.setattr(
        workers, "names", lambda *, include_exited=False: ["killed", "two"][not include_exited :]
    )
    names = ["killed", "two"]

    def inspect(command: str, *args: str) -> str:
        if command == "ps":
            return " ".join(names["--all" not in args :])
        return json.dumps([{"Name": "/" + n, "Config": {"Env": ["name=" + MARKER]}} for n in args])

    monkeypatch.setattr(probe, "docker_cli", inspect)
    assert probe.holders(workers) == 2
    names.append("third")
    with pytest.raises(ValueError, match="Unexpected key holders"):
        probe.holders(workers)


def check_two(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], changed: Sequence[str]
) -> tuple[r.Preflight, list[str], list[str]]:
    """The free questions to workers "one" and "two". Those in `changed` have one other
    setting or answer. All else is as it should be.

    Returns what was found, which workers were asked, and the refused texts that were kept.
    """
    import yaml  # type: ignore[import-untyped]  # Installed with yamllint.

    overlay = yaml.safe_load(settings.OVERLAY.read_text())["services"]["coding-worker"]
    workers = Workers("database", {"CLAUDE_API_KEY": "key"}, "", provider_url="http://provider")
    monkeypatch.setattr(workers, "names", lambda: change.get("names", ["one", "two"]))
    environment = {
        **overlay["environment"],
        "CLAUDE_CODE_IMAGE": IMAGE,
        "WORKER_KINDS": "claude_code",
        "ANTHROPIC_BASE_URL": "http://provider",
        "ANTHROPIC_API_KEY": "key",
        "FORGE_URL": "http://gitea:3000",
        "FORGE_REPO": "owner/name",
        "FORGE_TOKEN": "token",
    }
    # Each status is 200, so that a wrong answer alone shows.
    answers = dict(user=200, bot=True, base="a" * 40, page=200, model=True, count=200, tokens=True)
    asked: list[str] = []
    refusals: list[str] = []

    def of(worker: str, values: dict[str, Any]) -> dict[str, Any]:
        return {k: change.get(k, v) if worker in changed else v for k, v in values.items()}

    def docker_cli(command: str, *args: str) -> str:
        if command == "exec":
            asked.append(args[0])
            assert args[-3:] == (BOT, settings.MODEL, ",".join(sorted(FORWARDED_BETAS)))
            return json.dumps({**of(args[0], answers), "refusals": [args[0]]})
        return json.dumps(
            [
                {
                    **of(each, {"Image": "image"}),
                    "Config": {"Env": [f"{k}={v}" for k, v in of(each, environment).items()]},
                }
                for each in args
            ]
        )

    monkeypatch.setattr(probe, "docker_cli", docker_cli)
    return probe.check(workers, REPOSITORY, refusals), asked, refusals


@pytest.mark.parametrize(
    ("answer", "name"),
    [
        ({}, None),
        ({"bot": False}, "login"),
        ({"base": MARKER}, "base commit"),
        ({"model": False}, "model"),
        ({"tokens": False}, "token count"),
    ],
)
@pytest.mark.parametrize("workers", [["two"], ["one", "two"]])
def test_a_refused_free_question_is_named_without_its_value(
    workers: list[str], answer: dict[str, Any], name: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = good()
    record["preflight"], _, _ = check_two(monkeypatch, answer, workers)
    assert record["preflight"]["workers_match"]  # what was wrong is an answer, not a setting
    assert record["preflight"]["wrong"] == ([name] if name else [])
    refused = verdicts.judge(record)["submission"]
    assert refused == ([f"Both workers did not pass every check: {name}."] if name else [])
    assert MARKER not in json.dumps(record)


def test_the_answers_of_each_worker_and_the_refused_texts_are_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    second = dict(user=401, bot=False, base=None, page=529, model=False, count=400, tokens=False)
    found, workers, refusals = check_two(monkeypatch, second, ["two"])
    assert workers == refusals == ["one", "two"]
    assert found == r.Preflight(
        workers_match=True,
        forge_user=[200, 401],
        forge_base=[True, False],
        model=[200, 529],
        count_tokens=[200, 400],
        wrong=["login", "base commit", "model", "token count"],
    )


@pytest.mark.parametrize(
    "change",
    [
        {"names": ["one"]},
        {"names": ["one", "two", "three"]},
        *(
            {name: "other"}
            for name in (
                "Image",
                "CLAUDE_CODE_IMAGE",
                "WORKER_KINDS",
                "ANTHROPIC_BASE_URL",
                "ANTHROPIC_API_KEY",
                "LEASE_SECONDS",
                "HEARTBEAT_SECONDS",
                "SANDBOX_DENY_NETWORKS",
                "TRACKER_URL",
                "FORGE_URL",
                "FORGE_REPO",
                "FORGE_TOKEN",
            )
        ),
    ],
    ids=lambda change: next(iter(change)),
)
def test_a_worker_with_another_setting_is_asked_nothing(
    change: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    found, workers, _ = check_two(monkeypatch, change, ["one"])
    assert not found["workers_match"] and not probe.ready(found)
    assert not workers  # It may hold another provider or another key.


@pytest.mark.parametrize("answers", ["fine", "wrong", "busy"])
def test_the_free_questions_send_the_agents_shape_and_survive_a_busy_provider(
    answers: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    environment = {
        "FORGE_URL": "http://forge",
        "FORGE_REPO": "owner/name",
        "FORGE_TOKEN": "token",
        "ANTHROPIC_BASE_URL": "http://provider",
        "ANTHROPIC_API_KEY": "key",
    }
    fine, busy = answers == "fine", answers == "busy"
    counted = []

    def handle(req: httpx2.Request) -> httpx2.Response:
        path = req.url.path
        if req.url.host == "forge":
            assert req.headers["Authorization"] == "token token"
            if path == "/api/v1/user":
                return httpx2.Response(200, json={"login": "bot" if fine else MARKER})
            assert path == "/api/v1/repos/owner/name/branches/main"
            return httpx2.Response(200, json={"commit": {"id": "a" * 40}})
        assert req.headers["x-api-key"] == "key"
        if path == "/v1/models/model":
            if busy:
                raise httpx2.ConnectError(MARKER)
            return httpx2.Response(200, json={"id": "model" if fine else MARKER})
        assert (req.method, path) == ("POST", "/v1/messages/count_tokens")
        counted.append((req.headers["anthropic-beta"], json.loads(req.content)))
        if busy:
            return httpx2.Response(529, text="x" * 3000)
        return httpx2.Response(200, json={"input_tokens": 9 if fine else 0})

    whole = httpx2.Client

    def client(*, trust_env: bool, **chosen: Any) -> httpx2.Client:
        assert not trust_env  # Else a proxy of the environment could see the key.
        return whole(transport=httpx2.MockTransport(handle), **chosen)

    monkeypatch.setattr(httpx2, "Client", client)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "argv", ["questions", "bot", "model", "one,two"])
    script = tmp_path / "questions.py"
    script.write_text(probe.QUESTIONS)
    runpy.run_path(str(script))
    found = json.loads(capsys.readouterr().out)
    effort = {"role": "system", "content": [], "output_config": {"effort": "medium"}}
    messages = [{"role": "user", "content": "Hello"}, effort]
    assert counted == [("one,two", {"model": "model", "messages": messages})]
    assert found == dict(
        refusals=["ConnectError", "x" * 2000] if busy else [],
        user=200,
        bot=fine,
        base="a" * 40,
        page=599 if busy else 200,
        model=fine,
        count=529 if busy else 200,
        tokens=fine,
    )


def ready_run(monkeypatch: pytest.MonkeyPatch) -> tuple[watch.Run, AsyncMock]:
    """A run whose free questions all pass, and the submission it would make."""
    workers = Workers("database", {"CLAUDE_API_KEY": secrets.token_urlsafe(32)}, "")
    run = watch.Run(workers, "fake", forge.Forge("owner/name", "a" * 40, secrets.token_hex(20)))
    run.record["key"] = r.Key(holders_before=-1, holders_after=-1, hits=-1)
    monkeypatch.setattr(workers, "log", lambda: [])
    monkeypatch.setattr(workers, "requests", lambda: [])
    monkeypatch.setattr(test_delivery, "time", Mock(monotonic=time.monotonic))  # no real pause
    monkeypatch.setattr(test_delivery, "docker_cli", lambda *_: "image\n")
    monkeypatch.setattr(probe, "check", lambda *_: good()["preflight"])
    monkeypatch.setattr(probe, "holders", Mock(side_effect=[OSError(MARKER), 2, 2]))
    submit = AsyncMock()
    monkeypatch.setattr(run, "submit", submit)
    return run, submit


# What is found before the POST, then: the pauses, how often the questions are asked, the POSTs.
READY: dict[str, tuple[list[int], int, int]] = {
    "ready": ([], 1, 1),
    "busy once": ([10], 2, 1),
    "refused": ([10, 30, 0], 3, 0),
    "another holder": ([], 1, 0),
    "set-up error": ([], 0, 0),
    "no repository": ([], 0, 0),
}


@pytest.mark.parametrize("found", READY)
def test_only_a_ready_run_submits_and_only_once(
    found: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    pauses, questions, posts = READY[found]
    run, submit = ready_run(monkeypatch)
    if found == "no repository":
        run.repository = None
    if found == "set-up error":
        run.record["errors"].append(("setup", "ValueError"))
    ready = good()["preflight"]
    refused: r.Preflight = {**ready, "count_tokens": [200, 529]}
    busy = [refused] * {"busy once": 1, "refused": 3}.get(found, 0)
    answers = itertools.chain(busy, itertools.repeat(ready))

    def check(workers: Workers, repository: forge.Forge, refusals: list[str]) -> r.Preflight:
        refusals.append("asked")
        return next(answers)

    monkeypatch.setattr(probe, "check", check)
    monkeypatch.setattr(probe, "holders", lambda _: 3 if found == "another holder" else 2)
    test_delivery.run_job(run)
    slept = vars(test_delivery)["time"].sleep.call_args_list
    assert [each.args for each in slept] == [(pause,) for pause in pauses]
    assert run.refusals == ["asked"] * questions
    sent = (settings.JOB_FILE.read_bytes(),)
    assert [each.args for each in submit.await_args_list] == [sent] * posts
    named = run.record["run"]
    assert (len(named["commit"]), named["image"]) == ((40, "image") if questions else (0, ""))


def test_a_free_question_that_raises_is_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    run, submit = ready_run(monkeypatch)
    check = Mock(side_effect=[OSError(MARKER), OSError(MARKER), good()["preflight"]])
    monkeypatch.setattr(probe, "check", check)
    test_delivery.run_job(run)
    assert check.call_count == settings.TRIES == 3
    check.assert_called_with(run.workers, run.repository, run.refusals)
    submit.assert_awaited_once()
    assert not run.record["errors"]


@pytest.mark.parametrize(("seconds", "posts"), [(0, 1), (290, 1), (310, 0)])
def test_nothing_is_submitted_after_a_slow_set_up(
    seconds: int, posts: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, submit = ready_run(monkeypatch)

    def check(*_: Any) -> r.Preflight:
        run.began = time.monotonic() - seconds  # The free questions took that long.
        return good()["preflight"]

    monkeypatch.setattr(probe, "check", check)
    test_delivery.run_job(run)
    assert submit.await_count == posts
    assert run.record["errors"] == ([] if posts else [("setup", "TooSlow")])
    assert "submission" not in run.record  # so its line fails, with no POST behind it


def test_a_watch_that_never_ends_is_cut_before_the_time_of_the_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, submit = ready_run(monkeypatch)
    ended = []

    async def hang(_: bytes) -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            ended.append("cancelled")
            raise

    submit.side_effect = hang
    monkeypatch.setitem(settings.WAIT_SECONDS, "fake", 0.1)
    monkeypatch.setattr(settings, "READ_SECONDS", 1)
    begun = time.monotonic()
    with pytest.raises(TimeoutError):
        test_delivery.run_job(run)
    assert 1.1 <= time.monotonic() - begun < 10
    # A watch that went on would change the record beside the last reads.
    assert ended == ["cancelled"]


@pytest.mark.parametrize("provider", ["fake", "claude"])
def test_what_the_watch_leaves_behind_gets_one_read_more(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = ready_run(monkeypatch)
    run.provider = provider
    limits = []

    def whole(seconds: float, call: Any, *args: Any) -> Any:
        limits.append(seconds)
        return call(*args)

    monkeypatch.setattr(test_delivery, "whole", whole)
    test_delivery.run_job(run)
    assert limits == [settings.WAIT_SECONDS[provider] + 2 * settings.READ_SECONDS]


def test_a_thread_that_hangs_after_the_watch_does_not_hold_up_the_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`asyncio.run` waits five minutes for a thread, such as one that seals a copy."""
    run, submit = ready_run(monkeypatch)
    release = Event()

    async def leaves_a_thread(_: bytes) -> None:
        asyncio.get_running_loop().run_in_executor(None, release.wait, 30)

    submit.side_effect = leaves_a_thread
    monkeypatch.setitem(settings.WAIT_SECONDS, "fake", 0.1)
    monkeypatch.setattr(settings, "READ_SECONDS", 0.2)
    begun = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            test_delivery.run_job(run)
        assert time.monotonic() - begun < 10
    finally:
        release.set()


@pytest.mark.parametrize("provider", ["fake", "claude"])
def test_the_hard_end_of_the_watch_is_one_read_after_the_wait_of_its_provider(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = ready_run(monkeypatch)
    run.provider = provider
    timeout = Mock(side_effect=asyncio.timeout)
    monkeypatch.setattr(asyncio, "timeout", timeout)
    asyncio.run(test_delivery.followed(run))
    timeout.assert_called_once_with(settings.WAIT_SECONDS[provider] + settings.READ_SECONDS)


def test_the_watch_has_one_read_past_its_wait_and_leaves_the_evidence_its_time() -> None:
    assert 2 * settings.READ_SECONDS < settings.EVIDENCE_SECONDS / 2


# A part of the last read that fails, and the lines that fail with it.
SECTIONS = {
    "nothing": [],
    "holders": ["after"],
    "steps": ["takeover", "forge"],
    "sessions": ["skills", "tests"],
    "forge": ["forge", "delivery", "answer"],
    "answer": ["answer"],
    "worker logs": [],
}


@pytest.mark.parametrize("failed", SECTIONS)
def test_a_section_that_cannot_be_read_fails_its_own_lines_only(
    failed: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = ready_run(monkeypatch)
    record: Any = good()
    for name in ("starts", "operations", "tests", "skills", "forge", "delivery", "answer"):
        del record[name]
    record["key"]["holders_after"] = -1
    run.record = record
    # A first container that ended without an answer, then the run of `steps`.
    run.steps = [step(0, StepKind.CONTAINER_ENDED, result=None), *steps()]
    run.owners = {1: "one", 2: "two"}
    skill = [use("Skill", "skill", skill="app-builder"), result("skill", error=None)]
    pushed = ran("push", "perl runtime-tool.pl push", text="pushed 4 files to app/one")
    run.sessions = session(*skill, *ran("failed", error=True), *ran("passed"), *pushed)
    log = [sent(worker, *"abcd", session=str(JOB)) for worker in ("one", "two")]
    monkeypatch.setattr(run.workers, "requests", lambda: log)
    read = Mock(return_value=(good()["forge"], good()["delivery"]))
    monkeypatch.setattr(forge, "read", read)
    monkeypatch.setattr(watch, "skill_hash", lambda folder: SKILLS[folder.name])
    sources: dict[str, tuple[Any, str]] = {
        "holders": (probe, "holders"),
        "steps": (watch, "operations"),
        "sessions": (watch, "activity"),
        "forge": (forge, "read"),
        "answer": (watch, "names_pull"),
        "worker logs": (run.workers, "log"),
    }
    if failed in sources:
        monkeypatch.setattr(*sources[failed], Mock(side_effect=KeyError(MARKER)))
    run.finish(tmp_path)
    assert run.record["errors"] == ([(failed, "KeyError")] if failed in sources else [])
    assert [line for line, each in verdicts.judge(run.record).items() if each] == SECTIONS[failed]
    if failed == "nothing":
        assert run.record == good()
        sample = json.loads(settings.JOB_FILE.read_bytes())["files"]["sample.tsv"].encode()
        read.assert_called_once_with(run.repository, ["a", "b"], sample, tmp_path)


@pytest.mark.parametrize("failures", [0, 2, 3])
def test_gitea_is_read_up_to_three_times_and_the_answer_apart(
    failures: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = ready_run(monkeypatch)
    run.steps = steps()
    whole = (good()["forge"], good()["delivery"])
    read = Mock(side_effect=[*[httpx2.ReadTimeout(MARKER)] * failures, whole])
    monkeypatch.setattr(forge, "read", read)
    run.finish(tmp_path)
    assert read.call_count == min(failures + 1, 3)
    assert {call.args[-1] for call in read.call_args_list} == {tmp_path}
    assert run.record["key"]["holders_after"] == 2
    lost = failures == 3
    assert run.record["errors"] == ([("forge", "ReadTimeout")] if lost else [])
    assert ("delivery" in run.record) is not lost
    assert run.record["answer"] == {"characters": 14, "names_pull_request": not lost}


def test_gitea_is_read_before_the_key_holders_and_the_worker_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = ready_run(monkeypatch)
    order: list[str] = []

    def read(name: str, answer: Any) -> Any:
        def ask(*_: Any) -> Any:
            order.append(name)
            return answer

        return ask

    monkeypatch.setattr(run.workers, "requests", read("requests", []))
    monkeypatch.setattr(forge, "read", read("forge", (good()["forge"], None)))
    monkeypatch.setattr(probe, "holders", read("holders", 2))
    monkeypatch.setattr(run.workers, "log", read("logs", [{"message": MARKER}]))
    run.steps = steps()
    run.finish(tmp_path)
    # What is slow at the end of the shared limit costs the parts that say least.
    assert order == ["requests", "forge", "holders", "logs"]
    assert run.logs == [{"message": MARKER}]


@pytest.mark.parametrize("failures", [0, 2, 3])
def test_the_worker_logs_are_read_up_to_three_times(
    failures: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = ready_run(monkeypatch)
    run.steps = steps()
    monkeypatch.setattr(forge, "read", Mock(return_value=(good()["forge"], None)))
    failed = [subprocess.TimeoutExpired("docker", 60)] * failures
    log = Mock(side_effect=[*failed, [{"message": MARKER}]])
    monkeypatch.setattr(run.workers, "log", log)
    run.finish(tmp_path)
    assert log.call_count == min(failures + 1, settings.TRIES)
    lost = failures == settings.TRIES
    assert run.record["errors"] == ([("worker logs", "TimeoutExpired")] if lost else [])
    assert run.logs == ([] if lost else [{"message": MARKER}])


def test_a_job_that_ended_without_an_answer_names_no_pull_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = ready_run(monkeypatch)
    # The answer of an earlier container is not the job's.
    run.steps = [*steps(), step(15, StepKind.CONTAINER_ENDED, 3, result=None)]
    monkeypatch.setattr(forge, "read", Mock(return_value=(good()["forge"], None)))
    run.finish(tmp_path)
    assert run.record["answer"] == {"characters": 0, "names_pull_request": False}
    assert not run.record["errors"] and "delivery" not in run.record


def claimed(epoch: int, worker: str, job_id: str = str(JOB)) -> dict[str, Any]:
    line = {"message": "job claimed", "job_id": job_id, "lease_epoch": epoch}
    return {**line, "logged_by": f"worker-{worker}"}


@pytest.mark.parametrize(
    ("logs", "owner"),
    [
        ([claimed(1, "one"), claimed(2, "two")], "two"),
        ([claimed(2, "one", str(OTHER)), claimed(1, "one")], ""),
        ([{**claimed(2, "two"), "message": "step"}], ""),
        ([claimed(1, "one"), claimed(2, "one")], "one"),
        ([claimed(1, "two"), claimed(2, "two")], "two"),  # What a look saw stays.
    ],
)
def test_an_owner_that_no_look_saw_comes_from_its_workers_log(
    logs: list[dict[str, Any]], owner: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The first look after the takeover can find the job at its end, without an owner."""
    run, _ = ready_run(monkeypatch)
    run.record = good()
    run.steps = steps()
    run.owners = {1: "one-1"}
    monkeypatch.setattr(run.workers, "log", lambda: logs)
    monkeypatch.setattr(run.workers, "hostname", lambda name: name.removeprefix("worker-"))
    monkeypatch.setattr(forge, "read", Mock(return_value=(good()["forge"], None)))
    run.finish(tmp_path)
    assert [start["owner"] for start in run.record["starts"]] == ["one", owner]
    same = "Two different owners did not start and resume one session."
    assert (same in verdicts.takeover(run.record)) is (owner != "two")
    assert not run.record["errors"]


@pytest.mark.parametrize("failures", [2, 3])
def test_a_workers_hostname_is_read_up_to_three_times(
    failures: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = ready_run(monkeypatch)
    run.record, run.steps = good(), steps()
    run.record["starts"][1]["owner"] = ""
    run.logs = [claimed(2, "two")]
    failed = [subprocess.TimeoutExpired("docker", 60)] * failures
    monkeypatch.setattr(run.workers, "hostname", Mock(side_effect=[*failed, "two"]))
    with pytest.raises(subprocess.TimeoutExpired) if failures == settings.TRIES else nullcontext():
        run.name_owners()
    assert run.record["starts"][1]["owner"] == ("" if failures == settings.TRIES else "two")


def test_output_omits_written_text_even_if_sealing_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    written: dict[str, str] = {}

    def text(place: str) -> str:
        """A value of its own for each place, so that a failure names the one that leaked."""
        return written.setdefault(place, f"private_{len(written)}_")

    workers = Workers("database", {"CLAUDE_API_KEY": text("key")}, "")
    run = watch.Run(workers, "fake", forge.Forge("owner/name", "a" * 40, text("token")))
    run.record = good()
    run.steps = steps()
    run.steps[2].payload.update(
        content=[
            use(text("tool name"), content=text("tool input")),
            {"type": "text", "text": text("answer")},
        ],
        stop_reason=text("stop reason"),
        error_type=text("error type"),
        id=text("answer id"),
        model=text("model"),
        usage={**USAGE, text("usage name"): 1},
    )
    run.steps[9].payload["input"] = {"branch": text("branch"), "message": text("message")}
    run.steps[11].payload["input"] = {"title": text("title"), "body": text("body")}
    run.steps[12].payload["content"] = text("tool result")
    run.steps[-1].payload["result"] = "Pull request 10 " + text("last answer")
    run.sessions = session(use("Skill", skill=text("skill")), use("Bash", command=text("command")))
    run.record["calls"] = watch.calls(run.steps)
    monkeypatch.setattr(workers, "log", lambda: [{"message": text("worker log")}])
    log = [sent(worker, text("signature"), session=str(JOB)) for worker in ("one", "two")]
    monkeypatch.setattr(workers, "requests", lambda: log)
    monkeypatch.setattr(probe, "holders", lambda _: 2)
    monkeypatch.setattr(forge, "read", Mock(return_value=(good()["forge"], good()["delivery"])))
    monkeypatch.setattr(export, "hits", Mock(return_value=0))
    order: list[str] = []
    files: set[str] = set()
    published: list[str] = []

    def seal(raw: Path, certificate: Path, out: Path) -> None:
        order.append("seal")
        files.update(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*.json*"))
        raise ValueError(text("seal error"))

    def publish(
        work: Path, checked: Path, names: tuple[str, ...], secrets: list[str], found: int
    ) -> int:
        order.append("publish")
        published.extend(names)
        return 0

    def printed(checked: Path) -> list[str]:
        order.append("print")
        return []

    monkeypatch.setattr(export, "seal", seal)
    monkeypatch.setattr(export, "publish", publish)
    monkeypatch.setattr(export, "printed", printed)
    run.finish(tmp_path)
    test_delivery.finish(run, tmp_path)
    output = capsys.readouterr()
    shown = output.out + output.err + (tmp_path / "record.json").read_text()
    assert [place for place, value in written.items() if value in shown] == []
    raw = {f"raw/{name}.json" for name in ("steps", "refusals", "workers")}
    assert files == {"record.json", "raw/session-0.jsonl", *raw}
    assert order == ["seal", "publish", "print"]
    assert published == list(test_delivery.PUBLIC)  # without `raw.cms`
    assert not run.record["answer"]["names_pull_request"]
    assert run.record["thinking"] == {"before": 1, "kept": 1, "refused": 0}
    assert run.record["errors"] == [("seal", "ValueError")]


@pytest.mark.parametrize(
    ("failed", "label"),
    [
        ("steps.json", "steps file"),
        ("session-0.jsonl", "session file"),
        ("session-1.jsonl", "session file"),
        ("refusals.json", "refusals"),
        ("workers.json", "worker logs file"),
    ],
)
def test_a_raw_file_that_cannot_be_written_costs_no_other(
    failed: str, label: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run = watch.Run(Mock(spec=Workers), "fake", steps=steps())
    run.sessions = {"one": b"x", "two": b"y"}
    bad: Any = object()  # neither JSON nor bytes
    if failed == "steps.json":
        run.steps = [bad]
    elif failed.startswith("session"):
        run.sessions["one" if "0" in failed else "two"] = bad
    elif failed == "refusals.json":
        run.refusals = [bad]
    elif failed == "workers.json":
        run.logs = [bad]
    whole = test_delivery.save(run, tmp_path)
    assert whole is (failed in ("refusals.json", "workers.json"))  # the partial copy lacks them
    assert run.record["errors"] == [(label, "TypeError")]
    left = {path.name for path in (tmp_path / "raw").iterdir() if path.stat().st_size}
    names = ("steps.json", "session-0.jsonl", "session-1.jsonl", "refusals.json", "workers.json")
    assert left == {*names} - {failed}


def finished(run: watch.Run, folder: Path) -> Path:
    """`finish` on the good record, with real files and scans. Returns `checked`."""
    work, partial = folder / "work", folder / "partial"
    work.mkdir(exist_ok=True)
    partial.mkdir()
    (partial / "raw.cms").write_bytes(b"sealed")
    test_delivery.finish(run, work)
    return folder / "checked"


@pytest.mark.parametrize("failed", ["raw", "seal"])
def test_an_error_before_the_export_is_in_the_published_record(
    failed: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = ready_run(monkeypatch)
    run.record = good()
    run.record["key"]["hits"] = -1
    steps_taken: dict[str, tuple[Any, str]] = {
        "raw": (test_delivery, "save"),
        "seal": (export, "seal"),
    }
    module, name = steps_taken[failed]
    whole = getattr(module, name)
    left = [ValueError(MARKER)]

    def fails_once(*args: Any) -> Any:
        answer = whole(*args)
        if left:
            raise left.pop()
        return answer

    monkeypatch.setattr(module, name, fails_once)
    checked = finished(run, tmp_path)
    assert run.record["errors"] == [(failed, "ValueError")]
    assert run.record["key"]["hits"] == 0
    published = json.loads((checked / "record.json").read_text())
    assert published["errors"] == [[failed, "ValueError"]]
    assert published["key"]["hits"] == 0


def a_bundle(work: Path) -> None:
    """A repository of one commit, as `forge.read` leaves it."""
    git = partial(forge.git, work / "mirror.git")
    (work / "mirror.git").mkdir(parents=True)
    git("init", "--bare", "-b", "main")
    tree = git("mktree").decode().strip()
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    head = git(*who, "commit-tree", tree, "-m", "one").decode().strip()
    git("update-ref", "refs/heads/main", head)
    git("bundle", "create", str(work / "delivery.bundle"), "--all")
    (work / "delivery.diff").write_text("diff")


# What of the checks of the bundle fails, how often, and whether the bundle leaves.
@pytest.mark.parametrize("command", ["cat-file", "bundle", "rev-list"])
@pytest.mark.parametrize(("failures", "leaves"), [(1, True), (2, True), (99, False)])
def test_a_bundle_that_cannot_be_checked_costs_no_other_file(
    command: str,
    failures: int,
    leaves: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run, _ = ready_run(monkeypatch)
    run.record = good()
    run.record["key"]["hits"] = -1
    a_bundle(tmp_path / "work")
    git, left = forge.git, iter(range(failures))

    def fails(folder: Path, *args: str) -> bytes:
        if args[0] == command and next(left, None) is not None:
            raise subprocess.TimeoutExpired("git", 90)
        return git(folder, *args)

    monkeypatch.setattr(export, "git", fails)
    checked = finished(run, tmp_path)
    kept = {"record.json", "raw.cms", "SHA256SUMS"}
    if leaves or command != "cat-file":  # The diff has files that only the mirror's scan reads.
        kept.add("delivery.diff")
    published = {path.name for path in checked.iterdir()}
    assert published == kept | ({"delivery.bundle"} if leaves else set())
    unread = [] if command != "cat-file" else [("scan", "TimeoutExpired")]
    assert run.record["errors"] == ([] if leaves else [*unread, ("bundle", "TimeoutExpired")])
    assert json.loads((checked / "record.json").read_text())["errors"] == [
        [*each] for each in run.record["errors"]
    ]
    assert run.record["key"]["hits"] == 0
    assert (tmp_path / "unchecked" / "delivery.bundle").exists() is not leaves
    assert not (tmp_path / "partial").exists()


@pytest.mark.parametrize("there", ["delivery.bundle", "mirror.git"])
def test_a_bundle_or_a_mirror_alone_is_set_aside(there: str, tmp_path: Path) -> None:
    work = tmp_path / "work"
    (work / there).mkdir(parents=True)
    assert export.set_aside(work, scanned=True)
    assert not (work / there).exists() and (tmp_path / "unchecked" / there).exists()
    assert not export.set_aside(work, scanned=True)


def test_the_export_without_the_bundle_is_tried_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = ready_run(monkeypatch)
    run.record = good()
    a_bundle(tmp_path / "work")
    whole, left = export.publish, iter(range(settings.TRIES + 1))

    def publish(*args: Any) -> int:
        if next(left, None) is not None:
            raise OSError(MARKER)
        return whole(*args)

    monkeypatch.setattr(export, "publish", publish)
    checked = finished(run, tmp_path)
    assert (checked / "delivery.diff").exists() and not (checked / "delivery.bundle").exists()


def test_a_hit_counted_before_the_bundle_was_set_aside_still_withholds_the_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = ready_run(monkeypatch)
    run.record = good()
    a_bundle(tmp_path / "work")
    # Only the mirror has the secret. Then it cannot be read, until it is set aside.
    scans = Mock(side_effect=[1, *[OSError(MARKER)] * settings.TRIES, 0, 0, 0])
    monkeypatch.setattr(export, "hits", scans)
    checked = finished(run, tmp_path)
    assert {path.name for path in checked.iterdir()} == {"record.json", "SHA256SUMS"}
    assert run.record["key"]["hits"] == 1


@pytest.mark.parametrize("held", [0, 3])
def test_a_secret_in_an_earlier_sealed_copy_counts_as_a_hit(
    held: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The copy itself was removed when the secret was found."""
    run, _ = ready_run(monkeypatch)
    run.record = good()
    run.leaked = True
    monkeypatch.setattr(test_delivery, "held_hits", Mock(return_value=held))
    (tmp_path / "work").mkdir()
    test_delivery.finish(run, tmp_path / "work")
    checked = tmp_path / "checked"
    assert {path.name for path in checked.iterdir()} == {"record.json", "SHA256SUMS"}
    assert json.loads((checked / "record.json").read_text())["key"]["hits"] == (held or 1)


def test_a_sealed_copy_with_a_secret_goes_before_the_long_work_on_the_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The step can be cut during the scan. The workflow then uploads the copy that is there."""
    run, _ = ready_run(monkeypatch)
    run.record = good()
    monkeypatch.setattr(test_delivery, "held_hits", Mock(return_value=1))
    there: list[bool] = []

    def scan(*_: Any) -> int:
        there.append((tmp_path / "partial").exists())
        return 0

    monkeypatch.setattr(export, "hits", scan)
    finished(run, tmp_path)
    assert there and not any(there)


@pytest.mark.parametrize("place", ["steps", "sessions", "refusals", "worker log"])
@pytest.mark.parametrize("which", ["key", "token"])
def test_a_secret_in_any_raw_file_withholds_all_but_the_record(
    which: str,
    place: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run, _ = ready_run(monkeypatch)
    run.record = good()
    assert run.repository
    secret = run.workers.env["CLAUDE_API_KEY"] if which == "key" else run.repository.token
    if place == "steps":
        run.steps = [step(1, StepKind.TOOL_RESULT, content=secret)]
    elif place == "sessions":
        run.sessions = {"one": secret.encode()}
    elif place == "refusals":
        run.refusals = [secret]
    else:
        run.logs = [{"message": secret}]
    checked = finished(run, tmp_path)
    assert {path.name for path in checked.iterdir()} == {"SHA256SUMS", "record.json"}
    record = json.loads((checked / "record.json").read_text())
    assert record["key"]["hits"] == 1
    # The log still has all nine lines and the record.
    printed = capsys.readouterr().out.splitlines()
    lines = [f"{line} {' '.join(each) or 'PASS'}" for line, each in verdicts.judge(record).items()]
    assert lines[-1] == "after The scan did not report zero hits."
    assert printed[:10] == [*lines, json.dumps(record, sort_keys=True)]


def save_and_fail(run: watch.Run, work: Path) -> bool:
    save(run, work)
    raise TypeError(MARKER)


save = test_delivery.save


@pytest.mark.parametrize(
    ("case", "files", "kept"),
    [
        ("whole", {"record.json", "raw.cms", "SHA256SUMS"}, False),
        # Without the final raw files it is the only copy of them that leaves the runner.
        ("no seal", {"record.json", "SHA256SUMS"}, True),
        ("no publish", None, True),
        ("no hits", None, True),  # Nothing says that the files are clean, or that they are not.
        # A hit withholds the sealed raw files, this copy of them too.
        ("hit", {"record.json", "SHA256SUMS"}, False),
        # The sealed files lack one, or nothing says that they are whole.
        ("steps file", {"record.json", "raw.cms", "SHA256SUMS"}, True),
        ("session file", {"record.json", "raw.cms", "SHA256SUMS"}, True),
        ("raw", {"record.json", "raw.cms", "SHA256SUMS"}, True),
        ("refusals", {"record.json", "raw.cms", "SHA256SUMS"}, False),
        ("session file and hit", {"record.json", "SHA256SUMS"}, False),
        # The partial copy has what the last file lacks.
        ("steps file with the key", {"record.json", "SHA256SUMS"}, False),
        ("session file with the key", {"record.json", "SHA256SUMS"}, False),
        # One look that saw the key is enough. Every later scan fails.
        ("no hits and a session with the key", None, False),
        ("no scan after a hit", None, False),
    ],
)
def test_the_partial_copy_stays_only_while_it_is_the_last_one_and_clean(
    case: str,
    files: set[str] | None,
    kept: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run, _ = ready_run(monkeypatch)
    run.record = good()
    run.record["key"]["hits"] = -1
    run.steps, run.sessions = steps(), {"one": b"x", "two": b"y"}
    bad: Any = object()  # no JSON
    key = run.workers.env["CLAUDE_API_KEY"]
    if case == "refusals":
        run.refusals = [bad]
    elif case == "raw":
        monkeypatch.setattr(test_delivery, "save", save_and_fail)
    if case.endswith(" with the key"):
        run.sessions["two"] = key.encode()
        if case.startswith("steps"):
            run.sessions["two"], run.steps = b"y", [step(1, StepKind.TOOL_RESULT, content=key)]
    elif case.endswith("hit"):
        run.refusals = [key]
    unwritten = {"steps": "steps.json", "session": "session-1.jsonl"}.get(case.split(" file")[0])
    write = Path.write_bytes

    def write_bytes(path: Path, data: bytes) -> int:
        if path.name == unwritten:
            raise OSError(28, MARKER)
        return write(path, data)

    monkeypatch.setattr(Path, "write_bytes", write_bytes)
    expired = subprocess.TimeoutExpired("openssl", 90)
    if case == "no scan after a hit":
        answers = itertools.chain([1], itertools.repeat(expired))
        monkeypatch.setattr(export, "hits", Mock(side_effect=answers))
    elif case.startswith("no "):
        failing = Mock(side_effect=expired)
        monkeypatch.setattr(export, case.split()[1], failing)
    checked = finished(run, tmp_path)
    published = {path.name for path in checked.iterdir()} if checked.exists() else None
    assert published == files
    assert (tmp_path / "partial" / "raw.cms").exists() is kept
    hit = case.endswith(("hit", " with the key"))
    assert run.record["key"]["hits"] == (-1 if case == "no hits" else hit)
    if published:
        record = json.loads((checked / "record.json").read_text())
        assert record["key"]["hits"] == hit
    failed = {
        "no seal": ["seal"],
        "no publish": ["publish"],
        "no hits": ["scan", "publish", "partial"],
        "no hits and a session with the key": ["scan", "publish"],
        "no scan after a hit": ["publish"],
    }
    errors = [(label, "TimeoutExpired") for label in failed.get(case, [])]
    if unwritten:
        errors = [(case.split(" file")[0] + " file", "OSError")]
    elif case in ("raw", "refusals"):
        errors = [(case, "TypeError")]
    assert run.record["errors"] == errors


@pytest.mark.parametrize("which", ["key", "token"])
def test_a_secret_in_the_record_never_reaches_the_log(
    which: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run, _ = ready_run(monkeypatch)
    run.record = good()
    assert run.repository
    secret = run.workers.env["CLAUDE_API_KEY"] if which == "key" else run.repository.token
    run.record["run"]["image"] = secret
    checked = finished(run, tmp_path)
    printed = capsys.readouterr()
    leaked = secret in printed.out + printed.err
    assert not leaked
    lines = printed.out.splitlines()
    assert [line.split()[0] for line in lines] == list(verdicts.judge(good()))
    assert run.record["errors"] == [("publish", "ValueError"), ("print", "ValueError")]
    # Nothing is published, and the sealed copy so far is withheld as after any other hit.
    assert not checked.exists() and not (tmp_path / "partial").exists()


def test_the_verdicts_come_before_a_clean_record(capsys: pytest.CaptureFixture[str]) -> None:
    test_delivery.report(good(), [secrets.token_hex(20)])
    *lines, record = capsys.readouterr().out.splitlines()
    assert lines == [f"{line} PASS" for line in verdicts.judge(good())]
    assert json.loads(record)["submission"]["posts"] == 1


@pytest.mark.parametrize("failed", ["", "run", "read", "line"])
def test_every_run_leaves_checked_files_and_only_a_good_one_passes(
    failed: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = ready_run(monkeypatch)
    checked = tmp_path / "fake" / "checked"
    checked.mkdir(parents=True)
    (checked / "record.json").write_text("an earlier run")

    def run_job(found: watch.Run) -> None:
        if failed == "run":
            raise ValueError(MARKER)
        found.record.update({**good(), "errors": found.record["errors"]})
        if failed == "line":
            found.record["end"]["takeovers"] = 0

    read = Mock(side_effect=ValueError(MARKER) if failed == "read" else None)
    monkeypatch.setattr(settings, "RECORDS", tmp_path)
    monkeypatch.setattr(test_delivery, "run_job", run_job)
    monkeypatch.setattr(run, "finish", read)
    with pytest.raises(AssertionError) if failed else nullcontext():
        test_delivery.test_delivery(run)
    read.assert_called_once_with(tmp_path / "fake" / "work")
    record = json.loads((checked / "record.json").read_text())
    assert record["errors"] == ([[failed, "ValueError"]] if failed in ("run", "read") else [])
    # What was never looked at does not read as found.
    assert record["key"]["holders_before"] == (-1 if failed == "run" else 2)
    assert (checked / "raw.cms").is_file()
    # The earlier run has another name now.
    (earlier,) = tmp_path.glob("fake-*/checked/record.json")
    assert earlier.read_text() == "an earlier run"


def test_a_run_that_cannot_keep_files_asks_nothing_and_prints_its_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run, submit = ready_run(monkeypatch)
    (tmp_path / "file").write_text("")
    check = Mock(return_value=good()["preflight"])
    monkeypatch.setattr(settings, "RECORDS", tmp_path / "file")
    monkeypatch.setattr(probe, "check", check)
    monkeypatch.setattr(run, "finish", Mock())
    with pytest.raises(AssertionError):
        test_delivery.test_delivery(run)
    assert not check.called and not submit.called
    printed = capsys.readouterr().out.splitlines()
    record = json.loads(next(line for line in printed if line.startswith("{")))
    assert record["errors"][0] == ["folder", "NotADirectoryError"] and "submission" not in record


@pytest.mark.parametrize(("provider", "wait"), [("fake", 480), ("claude", 3_900)])
def test_all_reads_share_one_limit_and_the_export_has_its_own(
    provider: str, wait: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = ready_run(monkeypatch)
    run.provider = provider
    run.began = time.monotonic() - 200  # the set-up so far
    left: list[float] = []

    def seen(*_: Any) -> None:
        left.append(rest())

    monkeypatch.setattr(settings, "RECORDS", tmp_path)
    monkeypatch.setattr(test_delivery, "run_job", seen)
    monkeypatch.setattr(run, "finish", seen)

    def finish(run: watch.Run, work: Path) -> None:
        seen()
        run.record.update(good())

    monkeypatch.setattr(test_delivery, "finish", finish)
    test_delivery.test_delivery(run)
    reads = 300 + wait + 300 - 200
    for found, limit in zip(left, (reads, reads, 180), strict=True):
        assert limit - 20 < found <= limit


def test_reads_that_used_up_their_limit_take_none_of_the_exports(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = ready_run(monkeypatch)
    run.began = time.monotonic() - 5_000
    left: list[float] = []
    monkeypatch.setattr(settings, "RECORDS", tmp_path)
    monkeypatch.setattr(test_delivery, "run_job", lambda _: left.append(rest()))
    monkeypatch.setattr(run, "finish", lambda _: left.append(rest()))

    def finish(run: watch.Run, work: Path) -> None:
        left.append(rest())
        run.record.update(good())

    monkeypatch.setattr(test_delivery, "finish", finish)
    test_delivery.test_delivery(run)
    job, read, exported = left
    assert max(job, read) < 0
    assert 160 < exported <= 180


def test_the_job_runs_with_a_folder_for_its_partial_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run, _ = ready_run(monkeypatch)
    folders = []
    monkeypatch.setattr(settings, "RECORDS", tmp_path)

    def run_job(run: watch.Run) -> None:
        assert run.partial and run.partial.is_dir()  # A copy does not make it.
        folders.append(run.partial)

    monkeypatch.setattr(test_delivery, "run_job", run_job)
    monkeypatch.setattr(run, "finish", lambda work: None)
    monkeypatch.setattr(test_delivery, "finish", lambda run, work: run.record.update(good()))
    test_delivery.test_delivery(run)
    # Beside `work`, which is scanned whole, and `checked`.
    assert folders == [tmp_path / "fake" / "partial"]
    assert (tmp_path / "fake" / "work").is_dir()


@pytest.mark.parametrize("provider", ["fake", "claude"])
def test_only_the_fake_is_asked_what_a_request_held(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(probe, "holders", lambda _: 2)  # The real one asks this host's Docker.
    workers = Mock(spec=Workers)
    workers.requests.return_value = [sent("one", "a", session=str(JOB))]
    run = watch.Run(workers, provider, steps=steps())
    run.finish(Path())
    assert workers.requests.call_count == (provider == "fake")
    assert ("thinking" in run.record) == (provider == "fake")
