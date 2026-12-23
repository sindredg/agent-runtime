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
from uuid import UUID

import pytest

import claude_code_keyed.conftest as keyed_conftest
import claude_code_keyed.test_claude_code_check as check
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
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind
from runtime.worker.model_proxy import REFUSED_LINE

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


def test_the_test_overlays_only_extend_the_distinct_service() -> None:
    import yaml  # type: ignore[import-untyped]  # Installed with yamllint.

    tests = COMPOSE_FILE.parents[1]
    files = [
        COMPOSE_FILE,
        COMPOSE_FILE.with_name("compose.claude-code-failpoint.yml"),
        tests / "claude_code_delivery/compose.delivery.yml",
        tests / "claude_code_keyed/compose.claude.yml",
        tests / "claude_code_kills/compose.default-lease.yml",
        tests / "claude_code_kills/compose.keep-older.yml",
    ]
    # Compose merges services by name. An old name would add a second service.
    for path in files:
        root = yaml.compose(path.read_text(), Loader=yaml.SafeLoader)
        (services,) = (value for key, value in root.value if key.value == "services")
        assert [key.value for key, _ in services.value] == ["coding-worker"], path
    assert "      service: worker\n" in COMPOSE_FILE.read_text()


@pytest.mark.parametrize("listed", ["", "a", "a b c", "a a"])
def test_up_requires_exactly_the_requested_workers(
    monkeypatch: pytest.MonkeyPatch, listed: str
) -> None:
    monkeypatch.setattr(Workers, "compose", lambda *_: listed)
    monkeypatch.setattr(claude_code_workers, "docker_cli", lambda *_: FAKE_PROVIDER)
    with pytest.raises(AssertionError, match="expected 2"):
        a_worker().up(2)


def test_up_checks_the_second_worker_too(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[tuple[str, ...]] = []

    def compose(_: Workers, *args: str) -> str:
        commands.append(args)
        return "one two"

    def docker_cli(_cmd: str, name: str, *_: str) -> str:
        return FAKE_PROVIDER if name == "one" else KEY

    monkeypatch.setattr(Workers, "compose", compose)
    monkeypatch.setattr(claude_code_workers, "docker_cli", docker_cli)
    with pytest.raises(AssertionError, match="wrong provider") as failed:
        a_worker().up(2)
    assert KEY not in str(failed.value)
    assert commands == [
        ("up", "--detach", "--wait", "--scale", "coding-worker=2"),
        ("ps", "--format", "{{.Names}}", "coding-worker"),
    ]


def test_log_requires_a_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Workers, "compose", lambda *_: "")
    with pytest.raises(AssertionError, match="no test worker listed"):
        a_worker().log()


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
JOB = UUID(int=1)


def request_step(seq: int = 7, bound: object = 5_000) -> Step:
    return Step(JOB, seq, StepKind.MODEL_REQUEST, {"request": 1, "input_bound": bound}, 1, NOW)


def a_job(**changes: Any) -> Job:
    given: dict[str, Any] = {
        "id": JOB,
        "status": JobStatus.SUCCEEDED,
        "error": None,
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
    given: dict[str, Any] = {
        "request": 7,
        "status": 200,
        "model": MODEL,
        "usage": usage,
        "tokens": 5_000,
    }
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
    requests = [request_step(), request_step(8, 3_000)]
    usage = {**an_answer()["usage"], "cache_read_input_tokens": 1_000, "output_tokens": 2_000}
    # Answers can arrive out of order. Output goes into the total only.
    answers = [an_answer(request=8, usage=usage), an_answer(content_dropped=True)]
    assert verdicts.k2(a_job(), requests, answers, 10_000) == verdicts.PASSED
    for smaller in (
        [request_step(bound=4_999), requests[1]],
        [requests[0], request_step(8, 2_999)],
    ):
        assert "reported input exceeds" in verdicts.k2(a_job(), smaller, answers, 10_000)


@pytest.mark.parametrize(
    ("requests", "answer"),
    [
        ([], an_answer()),
        ([request_step(1)], an_answer(request=True)),
        ([request_step(), request_step()], an_answer()),
        ([request_step()], an_answer(request=None)),
        ([request_step()], an_answer(request=1)),
    ],
)
def test_k2_requires_a_unique_request_step(requests: list[Step], answer: dict[str, Any]) -> None:
    job = a_job(tokens_used=5_000)
    assert "no unique request" in verdicts.k2(job, requests, [answer], 5_000)


def test_k2_rejects_two_answers_to_the_same_request() -> None:
    answers = [an_answer(), an_answer()]
    assert "no unique request" in verdicts.k2(a_job(), [request_step()], answers, 10_000)


@pytest.mark.parametrize("bound", [None, True, "5000", 5_000.0, 0, -1])
def test_k2_rejects_invalid_bounds(bound: object) -> None:
    job = a_job(tokens_used=5_000)
    said = verdicts.k2(job, [request_step(bound=bound)], [an_answer()], 5_000)
    assert "no valid input bound" in said


def test_k2_without_cache_tokens_is_not_exercised() -> None:
    usage = {**an_answer()["usage"], "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    said = verdicts.k2(
        a_job(tokens_used=1_000), [request_step()], [an_answer(usage=usage, tokens=1_000)], None
    )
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
    found = verdicts.k2(
        a_job(**{"tokens_used": 5_000, **job}), [request_step()], [an_answer(**answer)], fake_sum
    )
    assert found.startswith("FAIL") and said in found


def test_k2_counts_iterations_when_larger() -> None:
    usage = {**an_answer()["usage"], "iterations": 9_000}
    answer = an_answer(usage=usage, tokens=9_000)
    assert (
        verdicts.k2(a_job(tokens_used=9_000), [request_step()], [answer], None) == verdicts.PASSED
    )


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
        (checked(30.0, gone_in=None), "not seen gone 5 s after the job was found ended"),
        # Gone well before the deadline, but 500 s after the job was final.
        (checked(30.0, gone_in=500.0), "not seen gone 5 s after the job was found ended"),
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
    assert ran == [
        [
            "docker",
            "--host",
            "unix:///var/run/docker.sock",
            "image",
            "inspect",
            claude_code_workers.IMAGE,
        ]
    ]


def test_the_keyed_run_starts_with_the_image(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[list[str]] = []

    def run(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        ran.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("CLAUDE_CODE_CHECK_PROVIDER", "claude")
    monkeypatch.setenv("CLAUDE_CODE_CHECK_MODEL", MODEL)
    keyed_conftest.pytest_sessionstart(cast(pytest.Session, None))
    assert ran == [
        [
            "docker",
            "--host",
            "unix:///var/run/docker.sock",
            "image",
            "inspect",
            claude_code_workers.IMAGE,
        ]
    ]


def test_a_worker_is_found_by_the_hostname_in_its_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    hostnames = {"worker-1": "aa-1", "worker-2": "bb"}

    def docker_cli(*args: str) -> str:
        assert args[:-1] == ("inspect", "--format", "{{.Config.Hostname}}")
        return hostnames[args[-1]] + "\n"

    monkeypatch.setattr(claude_code_workers, "docker_cli", docker_cli)
    monkeypatch.setattr(Workers, "names", lambda _: list(hostnames))
    assert {name: a_worker().hostname(name) for name in hostnames} == hostnames
    assert a_worker().holding("aa-1-7") == "worker-1"
    with pytest.raises(AssertionError, match="no running worker"):
        a_worker().holding("aa-7")


def test_the_workers_log_includes_a_worker_that_exited(monkeypatch: pytest.MonkeyPatch) -> None:
    listed: list[tuple[str, ...]] = []

    def compose(_: Workers, *args: str, **__: Any) -> str:
        listed.append(args)
        return "worker-2\nworker-1\n"

    def run(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, f'{{"message": "{args[-1]}"}}\nnot json\n', "")

    monkeypatch.setattr(Workers, "compose", compose)
    monkeypatch.setattr(subprocess, "run", run)
    assert a_worker().log() == [
        {"message": name, "logged_by": name} for name in ("worker-1", "worker-2")
    ]
    assert listed == [("ps", "--all", "--format", "{{.Names}}", "coding-worker")]


def report_run(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], bound: int) -> Checked:
    result = checked(1.0)
    result.run = Run(
        a_job(tokens_used=answer["tokens"]),
        [request_step(bound=bound), Step(JOB, 8, StepKind.MODEL_RESPONSE, answer, 1, NOW)],
        [answer],
    )
    monkeypatch.setattr(check, "run_job", lambda *_: result)
    monkeypatch.setattr(Workers, "log", lambda _: [])
    return result


def test_only_the_api_allows_no_cache_and_still_checks_the_bound(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    usage = {**an_answer()["usage"], "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    answer = an_answer(usage=usage, tokens=1_000)
    report_run(monkeypatch, answer, 1_000)
    run = check.test_one_claude_code_job_through_its_workers_proxy
    run(a_worker(), Settings("claude", MODEL))
    assert f"K2 {verdicts.NOT_EXERCISED}" in capsys.readouterr().out
    with pytest.raises(AssertionError, match="K2"):
        run(a_worker(), Settings("fake", MODEL))
    report_run(monkeypatch, answer, 999)
    with pytest.raises(AssertionError, match="K2"):
        run(a_worker(), Settings("claude", MODEL))
    assert "K2 FAIL: reported input exceeds" in capsys.readouterr().out


def test_only_k2_can_lack_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    report_run(monkeypatch, an_answer(), 5_000)
    monkeypatch.setattr(check, "k1", lambda *_: verdicts.NOT_EXERCISED)
    with pytest.raises(AssertionError, match="K1"):
        check.test_one_claude_code_job_through_its_workers_proxy(
            a_worker(), Settings("claude", MODEL)
        )


@pytest.mark.parametrize(
    ("name", "given", "shown"),
    [
        ("Write", {"file_path": "/workspace/hello.txt", "content": "hello\n"}, "yes"),
        ("Write", {"file_path": "/workspace/hello.txt", "content": "bye"}, "other call"),
        ("Bash", {"command": "echo hello > hello.txt"}, "other call"),
        ("Read", {"file_path": "/workspace/a.txt"}, "no"),
    ],
)
def test_k4_says_yes_only_for_a_write_of_hello(
    name: str, given: dict[str, str], shown: str
) -> None:
    call = {"type": "tool_use", "name": name, "input": given}
    step = Step(JOB, 8, StepKind.MODEL_RESPONSE, {"content": [call]}, 1, NOW)
    assert verdicts.hello_requested([step]) == shown


def test_k4_and_the_printed_report_include_only_counts_and_fixed_labels(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = "private_marker"
    write = {
        "type": "tool_use",
        "name": "Write",
        "input": {"file_path": "/workspace/hello.txt", "content": "hello"},
    }
    answer = an_answer(content=[write, {"type": "text", "text": marker}], cut=False)
    result = report_run(monkeypatch, answer, 5_001)
    result.run.job = a_job(status=JobStatus.FAILED, error=marker, tokens_used=5_000)
    ended = {"ended": marker, "exit_code": 1, "result": marker}
    result.run.steps.append(Step(JOB, 9, StepKind.CONTAINER_ENDED, ended, 1, NOW))
    refusal = {
        "message": REFUSED_LINE,
        "job_id": str(JOB),
        "status": 400,
        "error_type": "invalid_request_error",
    }
    lines = [refusal, {**refusal, "status": marker, "error_type": marker}]
    monkeypatch.setattr(Workers, "log", lambda _: [*lines, {"message": marker}])
    expected = [
        f"K4 status failed error {len(marker)} characters",
        "K4 final 599.0 s before the deadline",
        "K4 container_ended ended other exit_code 1 oom_killed None is_error None",
        "K4 hello.txt Write requested with hello: yes",
        "K4 calls 1 most in flight 1",
        "K4 first input_bound 5001 tokens_used 5000",
        "K4 refusals {'400 invalid_request_error': 1, 'None other': 1}",
        "K4 calls that differ from the main loop's 0",
    ]
    assert verdicts.k4(result, lines) == expected
    with pytest.raises(AssertionError, match="K1"):
        check.test_one_claude_code_job_through_its_workers_proxy(
            a_worker(), Settings("fake", MODEL)
        )
    out = capsys.readouterr().out
    assert marker not in out
    assert "call 1 seq 7 input_bound 5001 status 200 input_tokens 1000" in out
    assert [line for line in out.splitlines() if line.startswith("K4")] == expected
