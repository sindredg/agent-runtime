"""The shared helpers of the `claude_code` workers' tests, and the keyed check's settings.

No Docker and no database: the commands and the store calls are stand-ins.
"""

import asyncio
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import claude_code_keyed.conftest as keyed_conftest
import claude_code_workers
from claude_code_keyed import verdicts
from claude_code_keyed.settings import (
    BAD_MODEL,
    BAD_PROVIDER,
    BAD_SCENARIO,
    FAKE_MODEL,
    Settings,
    settings,
)
from claude_code_keyed.verdicts import Checked
from claude_code_workers import COMPOSE_FILE, FAKE_PROVIDER, Run, Watch, Workers
from runtime.store.jobs import Job

KEY = "sk-not-a-real-key"


def a_worker(**changes: Any) -> Workers:
    given: dict[str, Any] = {
        "database_url": "postgresql://app@db/test",
        "env": {"CLAUDE_API_KEY": KEY},
        "fake_provider_url": "http://127.0.0.1:8001",
    }
    return Workers(**{**given, **changes})


def test_the_workers_environment_is_not_in_their_repr() -> None:
    assert KEY not in repr(a_worker())


def test_compose_names_each_file_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[list[str]] = []

    def run(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        ran.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    overlay = Path("tests/claude_code_keyed/compose.claude.yml")
    a_worker(files=(COMPOSE_FILE, overlay)).compose("ps")
    a_worker().compose("ps")
    assert ran == [
        ["docker", "compose", "-p", claude_code_workers.PROJECT, "-f", str(COMPOSE_FILE),
         "-f", str(overlay), "ps"],
        ["docker", "compose", "-p", claude_code_workers.PROJECT, "-f", str(COMPOSE_FILE), "ps"],
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("expected", "found", "passes"),
    [
        (FAKE_PROVIDER, FAKE_PROVIDER, True),
        ("https://api.anthropic.com", "https://api.anthropic.com", True),
        ("https://api.anthropic.com", FAKE_PROVIDER, False),
        (FAKE_PROVIDER, "https://api.anthropic.com", False),
    ],
)
def test_up_checks_every_worker_against_the_expected_provider(
    monkeypatch: pytest.MonkeyPatch, expected: str, found: str, passes: bool
) -> None:
    asked: list[tuple[str, ...]] = []

    def docker_cli(*args: str) -> str:
        asked.append(args)
        return found + "\n"

    monkeypatch.setattr(claude_code_workers, "docker_cli", docker_cli)
    monkeypatch.setattr(Workers, "compose", lambda self, *args, **_: "worker-1\n")
    workers = a_worker(provider_url=expected)
    if passes:
        workers.up()
    else:
        with pytest.raises(AssertionError):
            workers.up()
    # Only the one variable is read: the environment can hold the key.
    assert asked == [("exec", "worker-1", "printenv", "ANTHROPIC_BASE_URL")]


def test_submit_puts_the_prompt_and_the_model_in_the_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[dict[str, Any]] = []

    async def create_job(conn: Any, **given: Any) -> Any:
        made.append(given)
        return given

    async def database_now(conn: Any) -> Any:
        from datetime import UTC, datetime

        return datetime(2026, 1, 1, tzinfo=UTC)

    class Engine:
        def begin(self) -> Any:
            class Begun:
                async def __aenter__(self) -> None:
                    return None

                async def __aexit__(self, *_: Any) -> None:
                    return None

            return Begun()

    monkeypatch.setattr(claude_code_workers, "create_job", create_job)
    monkeypatch.setattr(claude_code_workers, "database_now", database_now)
    asyncio.run(claude_code_workers.submit(Engine(), "Say hi.", "m", 10, 60))  # type: ignore[arg-type]
    (given,) = made
    assert given["spec"] == {"prompt": "Say hi.", "model": "m"}
    assert given["token_budget"] == 10


# The keyed check's settings


def env(provider: str | None, model: str | None = None) -> dict[str, str]:
    given = {"CLAUDE_CODE_CHECK_PROVIDER": provider, "CLAUDE_CODE_CHECK_MODEL": model}
    return {name: value for name, value in given.items() if value is not None}


@pytest.mark.parametrize(
    ("environ", "chosen"),
    [
        (env("fake"), Settings("fake", FAKE_MODEL)),
        (env("fake", "claude-code-waits"), Settings("fake", "claude-code-waits")),
        (env("claude", "claude-haiku-5-5"), Settings("claude", "claude-haiku-5-5")),
        (env("claude", "claude-sonnet-5-5"), Settings("claude", "claude-sonnet-5-5")),
    ],
)
def test_the_settings_take_a_provider_and_its_model(
    environ: dict[str, str], chosen: Settings
) -> None:
    assert settings(environ) == chosen


@pytest.mark.parametrize(
    ("environ", "refused"),
    [
        (env(None), BAD_PROVIDER),
        (env("Claude"), BAD_PROVIDER),
        (env("claude"), BAD_MODEL),
        (env("claude", "claude-opus-5-5"), BAD_MODEL),
        (env("claude", FAKE_MODEL), BAD_MODEL),
        (env("fake", "Not a name"), BAD_SCENARIO),
        (env("fake", "a\nb"), BAD_SCENARIO),
    ],
)
def test_the_settings_refuse_with_a_fixed_sentence(environ: dict[str, str], refused: str) -> None:
    with pytest.raises(ValueError, match=re.escape(refused)):
        settings(environ)


# The keyed check's verdicts and lines (tests/claude_code_keyed/verdicts.py)

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
MODEL = "claude-haiku-5-5"


def a_job(**changes: Any) -> Job:
    given: dict[str, Any] = {
        "spec": {"model": MODEL},
        "tokens_used": 10_000,
        "token_budget": 300_000,
        "deadline": NOW + timedelta(seconds=600),
    }
    return cast(Job, SimpleNamespace(**{**given, **changes}))


def an_answer(**changes: Any) -> dict[str, Any]:
    usage = {
        "input_tokens": 1_000,
        "cache_creation_input_tokens": 1_000,
        "cache_read_input_tokens": 3_000,
        "output_tokens": 0,
    }
    given: dict[str, Any] = {"status": 200, "model": MODEL, "usage": usage, "tokens": 5_000}
    return {**given, **changes}


def test_k1_passes_answers_from_the_jobs_model() -> None:
    assert verdicts.k1(a_job(), [an_answer()], []) == verdicts.PASSED


@pytest.mark.parametrize(
    ("answers", "refused", "said"),
    [
        ([], [], "no call was answered"),
        ([an_answer(), an_answer(status=429)], [], "a call was not answered 200"),
        ([an_answer(model="claude-sonnet-5-5")], [], "an answer names another model"),
        ([an_answer()], [{"status": 400}], "the worker refused a call of the job"),
    ],
)
def test_k1_fails_on_each_part(
    answers: list[dict[str, Any]], refused: list[dict[str, Any]], said: str
) -> None:
    assert said in verdicts.k1(a_job(), answers, refused)


def test_k2_passes_exact_counts_with_cache_tokens() -> None:
    answers = [an_answer(), an_answer()]
    assert verdicts.k2(a_job(), answers, 10_000) == verdicts.PASSED


def test_k2_without_cache_tokens_is_not_exercised() -> None:
    usage = {**an_answer()["usage"], "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    said = verdicts.k2(a_job(tokens_used=1_000), [an_answer(usage=usage, tokens=1_000)], None)
    assert said == verdicts.NOT_EXERCISED


@pytest.mark.parametrize(
    ("job", "answer", "fake_sum", "said"),
    [
        ({}, {"cut": True}, None, "a call was cut"),
        ({}, {"usage": {"input_tokens": 5_000}}, None, "no complete usage"),
        ({}, {"usage": {**an_answer()["usage"], "output_tokens": None}}, None, "no complete usage"),
        ({"tokens_used": 5_000}, {"tokens": 5_001}, None, "tokens differ from its usage"),
        ({"tokens_used": 4_999}, {}, None, "tokens_used differs"),
        ({"tokens_used": 5_000, "token_budget": 4_999}, {}, None, "over the budget"),
        ({"tokens_used": 5_000}, {}, 5_001, "differs from the fake's"),
    ],
)
def test_k2_fails_on_each_part(
    job: dict[str, Any], answer: dict[str, Any], fake_sum: int | None, said: str
) -> None:
    found = verdicts.k2(a_job(**{"tokens_used": 5_000, **job}), [an_answer(**answer)], fake_sum)
    assert found.startswith("FAIL") and said in found


def test_k2_counts_iterations_when_larger() -> None:
    usage = {**an_answer()["usage"], "iterations": 9_000}
    answer = an_answer(usage=usage, tokens=9_000)
    assert verdicts.k2(a_job(tokens_used=9_000), [answer], None) == verdicts.PASSED


def checked(final_in: float | None, both: bool = True, gone_in: float | None = 1.0) -> Checked:
    final_at = None if final_in is None else NOW + timedelta(seconds=final_in)
    seen = Watch(until=0.0)
    if both:
        seen.both_at = NOW + timedelta(seconds=1)
    if gone_in is not None and final_at is not None:
        seen.gone_at = final_at + timedelta(seconds=gone_in)
    return Checked(Run(a_job(), [], []), seen, final_at)


@pytest.mark.parametrize(
    ("final_in", "gone_in"), [(30.0, 1.0), (30.0, -0.5), (603.0, 4.0), (604.9, 0.1)]
)
def test_k3_passes_a_job_final_by_its_deadline_and_gone_after(
    final_in: float, gone_in: float
) -> None:
    assert verdicts.k3(a_job(), checked(final_in, gone_in=gone_in)) == verdicts.PASSED


@pytest.mark.parametrize(
    ("given", "said"),
    [
        (checked(None), "not final by its deadline"),
        (checked(605.5), "not final by its deadline"),
        (checked(30.0, both=False), "never listed"),
        (checked(30.0, gone_in=None), "listed past the job's end"),
        # Gone well before the deadline, but 500 s after the job was final.
        (checked(30.0, gone_in=500.0), "listed past the job's end"),
    ],
)
def test_k3_fails_on_each_part(given: Checked, said: str) -> None:
    assert said in verdicts.k3(a_job(), given)


def test_the_jobs_error_is_shown_as_its_length_only() -> None:
    text = "::error::the model's last words, or the coding agent's stderr"
    assert verdicts.error_shown(text) == f"{len(text)} characters"
    assert verdicts.error_shown(None) == "none"


def test_container_ended_is_shown_by_its_fixed_fields_only() -> None:
    payload = {
        "ended": "deadline",
        "exit_code": 124,
        "oom_killed": False,
        "is_error": None,
        "result": "the model's last words",
    }
    assert verdicts.ended_shown(payload) == (
        "ended deadline exit_code 124 oom_killed False is_error None"
    )
    odd = {"ended": "::warning::text", "exit_code": "1", "oom_killed": "yes", "is_error": 1}
    assert verdicts.ended_shown(odd) == "ended other exit_code None oom_killed None is_error None"
    assert verdicts.ended_shown(None) == "none"


def test_a_line_of_the_check_escapes_workflow_commands(capsys: pytest.CaptureFixture[str]) -> None:
    verdicts.show("::add-mask::x")
    assert not capsys.readouterr().out.startswith("::")


def test_the_keyed_run_refuses_to_start_without_the_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[list[str]] = []

    def run(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        ran.append(args)
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("CLAUDE_CODE_CHECK_PROVIDER", "claude")
    monkeypatch.setenv("CLAUDE_CODE_CHECK_MODEL", MODEL)
    with pytest.raises(pytest.exit.Exception, match="builds nothing"):
        keyed_conftest.pytest_sessionstart(cast(pytest.Session, None))
    # Only the look for the image: nothing built.
    assert ran == [["docker", "image", "inspect", claude_code_workers.IMAGE]]


def test_the_keyed_run_starts_with_the_image(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[list[str]] = []

    def run(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        ran.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("CLAUDE_CODE_CHECK_PROVIDER", "claude")
    monkeypatch.setenv("CLAUDE_CODE_CHECK_MODEL", MODEL)
    keyed_conftest.pytest_sessionstart(cast(pytest.Session, None))
    assert ran == [["docker", "image", "inspect", claude_code_workers.IMAGE]]


def test_the_workers_log_includes_a_worker_that_exited(monkeypatch: pytest.MonkeyPatch) -> None:
    listed: list[tuple[str, ...]] = []

    def compose(_: Workers, *args: str, **__: Any) -> str:
        listed.append(args)
        return "worker-2\nworker-1\n"

    def run(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, f'{{"message": "{args[-1]}"}}\nnot json\n', "")

    monkeypatch.setattr(Workers, "compose", compose)
    monkeypatch.setattr(subprocess, "run", run)
    assert a_worker().log() == [{"message": "worker-1"}, {"message": "worker-2"}]
    assert listed == [("ps", "--all", "--format", "{{.Names}}", "worker")]
