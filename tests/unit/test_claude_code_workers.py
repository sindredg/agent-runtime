"""The shared helpers of the `claude_code` workers' tests, and the keyed check's settings.

No Docker and no database: the commands and the store calls are stand-ins.
"""

import asyncio
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

import claude_code_workers
from claude_code_keyed.settings import (
    BAD_MODEL,
    BAD_PROVIDER,
    BAD_SCENARIO,
    FAKE_MODEL,
    Settings,
    settings,
)
from claude_code_workers import COMPOSE_FILE, FAKE_PROVIDER, Workers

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
