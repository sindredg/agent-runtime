"""The coding tests' subprocesses, with a stand-in for each program and the database."""

import asyncio
import inspect
import os
import subprocess
import sys
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

import claude_code_project as project
import claude_code_workers as workers
from claude_code_delivery import settings as delivery
from claude_code_keyed.conftest import OVERLAY
from integration.conftest import DEFAULT_DATABASE_URL
from runtime.provider.messages import CLAUDE_API_URL

MARKER = "synthetic-marker"
PATHS = {"PATH": "/test/bin", "HOME": "/test/home"}
HOST = "unix:///var/run/docker.sock"
LOCAL = ["docker", "--host", HOST]
OWNER = "agent-runtime.test-project=agent-runtime-claude-code-worker"
PROJECT = "agent-runtime-claude-code-worker"
JOB = UUID(int=13)


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict[str, str]]]:
    calls: list[tuple[list[str], dict[str, str]]] = []
    shell = {
        **PATHS,
        "CLAUDE_API_KEY": MARKER,
        "ANTHROPIC_API_KEY": MARKER,
        "CLAUDE_CODE_CHECK_PROVIDER": "claude",
        "DOCKER_GID": "999",
        "DOCKER_HOST": "other",
        "DOCKER_CONTEXT": "other",
        "DOCKER_CONFIG": "other",
        "DOCKER_SOCKET": "other",
        "COMPOSE_PROJECT_NAME": "other",
        "COMPOSE_FILE": "other",
        "COMPOSE_ENV_FILES": "other",
        "SKILLS_IMAGE": "other",
        "FAILPOINT": "after_claim",
    }
    monkeypatch.setattr(os, "environ", shell)
    monkeypatch.setattr(project, "group", lambda: "123")
    monkeypatch.setattr(workers, "SOCKET", "other")
    monkeypatch.setattr(
        workers, "temporary_database", lambda _: nullcontext(DEFAULT_DATABASE_URL + "_test")
    )

    def stub(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs.get("env") or dict(os.environ)))
        text = ""
        if "compose" in args and "ps" in args:
            text = "worker"
        if "exec" in args:
            text = (
                CLAUDE_API_URL
                if os.environ["CLAUDE_CODE_CHECK_PROVIDER"] == "claude"
                else workers.FAKE_PROVIDER
            )
        return subprocess.CompletedProcess(args, 0, text, "")

    monkeypatch.setattr(subprocess, "run", stub)
    return calls


def test_the_guard_and_worker_use_one_local_daemon(
    commands: list[tuple[list[str], dict[str, str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert project.main(["check"]) == 0
    assert commands.pop() == (
        [sys.executable, "scripts/switched_off.py", "unfinished"],
        {**PATHS, "DOCKER_HOST": HOST, "DOCKER_GID": "123", "COMPOSE_DISABLE_ENV_FILE": "1"},
    )
    assert workers.image_present()
    assert commands.pop() == ([*LOCAL, "image", "inspect", workers.IMAGE], PATHS)

    async def close() -> None:
        pass

    async def observe(worker: workers.Workers) -> None:
        monkeypatch.setattr(
            workers, "Docker", lambda socket: SimpleNamespace(socket=socket, aclose=close)
        )
        monkeypatch.setattr(
            workers, "create_async_engine", lambda *a, **kw: SimpleNamespace(dispose=close)
        )
        async with workers.connected(worker) as (_, docker):
            assert vars(docker)["socket"] == "/var/run/docker.sock"

    files = (workers.COMPOSE_FILE, OVERLAY)
    with workers.started(
        DEFAULT_DATABASE_URL, "fake", "approved", files=files, provider_url=CLAUDE_API_URL
    ) as worker:
        assert worker.log() == []
        asyncio.run(observe(worker))
    assert project.main(["cleanup"]) == 0
    compose = [
        *LOCAL,
        "compose",
        "--env-file",
        "/dev/null",
        "-p",
        PROJECT,
        "-f",
        str(files[0]),
        "-f",
        str(files[1]),
    ]
    expected = {
        **PATHS,
        "CLAUDE_API_KEY": MARKER,
        "DOCKER_GID": "123",
        "CLAUDE_CODE_WORKER_DATABASE": "runtime_test",
        "CLAUDE_CODE_TEST_IMAGE": "approved",
        "CLAUDE_CODE_WORKER_VOLUME": worker.env["CLAUDE_CODE_WORKER_VOLUME"],
        "CLAUDE_CODE_SKILLS_VOLUME": worker.skills_volume,
    }
    operations = []
    for args, env in commands:
        assert MARKER not in str(args)
        if "compose" in args:
            assert args[: len(compose)] == compose
            assert env == expected
            operations.append(args[len(compose)])
        elif args[0] == "make":
            assert args[2:4] == ["skills-load", f"SKILLS_VOLUME={worker.skills_volume}"]
            assert env == {**PATHS, "DOCKER_HOST": HOST}
            operations.append("skills")
        elif "alembic" in args:
            assert env == {**PATHS, "DATABASE_URL": DEFAULT_DATABASE_URL + "_test"}
            operations.append("migrate")
        else:
            assert args[:3] == LOCAL
            assert env == PATHS
            operations.append(args[3])
    assert operations == [
        "migrate",
        "volume",
        "volume",
        "skills",
        "up",
        "ps",
        "exec",
        "ps",
        "logs",
        "down",
        "ps",
        "volume",
        "ps",
        "volume",
    ]
    assert [args[3:] for args, _ in commands[1:3]] == [
        ["volume", "create", "--label", OWNER, expected[key]]
        for key in ("CLAUDE_CODE_WORKER_VOLUME", "CLAUDE_CODE_SKILLS_VOLUME")
    ]


def test_free_delivery_uses_the_keyed_path_with_the_fake_provider(
    commands: list[tuple[list[str], dict[str, str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_CHECK_PROVIDER", "fake")
    monkeypatch.setattr(project, "keyed", lambda: True)
    files = (workers.COMPOSE_FILE, delivery.OVERLAY)
    with workers.started(DEFAULT_DATABASE_URL, "fake", "approved", files=files):
        pass
    compose = [(args, env) for args, env in commands if "compose" in args]
    assert len(compose) == 3
    for args, env in compose:
        assert args[:6] == [*LOCAL, "compose", "--env-file", "/dev/null"]
        assert str(delivery.OVERLAY) in args
        names = set(env)
        assert "FAILPOINT" not in names
        assert "CLAUDE_API_KEY" in names


def test_fake_commands_keep_the_worker_image_and_failpoint(
    commands: list[tuple[list[str], dict[str, str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_CHECK_PROVIDER", "fake")
    monkeypatch.setenv("CLAUDE_CODE_WORKER_IMAGE", "local-test")
    with workers.started(DEFAULT_DATABASE_URL, "fake", "image") as worker:
        assert worker.log() == []
    compose = [(args, env) for args, env in commands if "compose" in args]
    assert len(compose) == 4
    for args, env in compose:
        assert args[:4] == ["docker", "compose", "-p", PROJECT]
        assert env["CLAUDE_CODE_WORKER_IMAGE"] == "local-test"
        assert env["FAILPOINT"] == "after_claim"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CLAUDE_CODE_WORKER_IMAGE", ""),
        ("CLAUDE_CODE_WORKER_IMAGE", MARKER),
        ("DATABASE_URL", MARKER),
        ("APP_DATABASE_URL", MARKER),
        ("APP_DATABASE_PASSWORD", MARKER),
        ("POSTGRES_PASSWORD", MARKER),
        ("POSTGRES_PORT", "9999"),
    ],
)
def test_the_keyed_check_refuses_overrides_before_any_command(
    commands: list[tuple[list[str], dict[str, str]]],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(name, value)
    assert project.main(["check"]) == 2
    assert MARKER not in capsys.readouterr().err
    with pytest.raises(ValueError), workers.started(DEFAULT_DATABASE_URL, "fake", "image"):
        pytest.fail("started")
    assert commands == []


def test_a_missing_image_after_precheck_never_builds(
    commands: list[tuple[list[str], dict[str, str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert workers.image_present()
    commands.clear()
    monkeypatch.setattr(workers, "image_present", lambda: False)
    with pytest.raises(pytest.fail.Exception, match="builds nothing"):
        next(inspect.unwrap(workers.real_image)())
    assert commands == []


def test_a_keyed_compose_failure_hides_stderr_and_still_reclaims_volumes(
    commands: list[tuple[list[str], dict[str, str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = subprocess.run

    def fail_down(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "down" in args:
            return subprocess.CompletedProcess(args, 1, "", MARKER)
        if "ls" in args:
            return subprocess.CompletedProcess(args, 0, "owned", "")
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_down)
    with (
        pytest.raises(workers.ComposeFailed) as failure,
        workers.started(DEFAULT_DATABASE_URL, "fake", "image", provider_url=CLAUDE_API_URL),
    ):
        pass
    assert MARKER not in str(failure.value)
    assert commands[-1] == ([*LOCAL, "volume", "rm", "owned"], PATHS)


def test_a_second_volume_failure_reclaims_the_first(
    commands: list[tuple[list[str], dict[str, str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[str] = []
    run = subprocess.run

    def fail_second(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "create" in args:
            if created:
                raise OSError("second volume")
            created.append(args[-1])
        if "ls" in args:
            return subprocess.CompletedProcess(args, 0, created[0], "")
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_second)
    with (
        pytest.raises(OSError, match="second volume"),
        workers.started(DEFAULT_DATABASE_URL, "fake", "image"),
    ):
        pass
    assert commands[-1] == ([*LOCAL, "volume", "rm", created[0]], PATHS)


def test_cleanup_removes_only_the_project_and_proven_jobs() -> None:
    removed: list[tuple[str, ...]] = []

    def docker(*args: str) -> str:
        if args[0] == "ps":
            assert "--all" in args
            if f"label=com.docker.compose.project={PROJECT}" in args:
                return "key-holder old-service"
            if "label=agent-runtime.sandbox=1" not in args:
                return "unrelated"
            if f"label=agent-runtime.job={JOB}" in args:
                return "container guard"
            if "volume=owned" in args:
                assert args[-1] == '{{.Label "agent-runtime.job"}}'
                return str(JOB)
            return "ambiguous-guard"
        if args[:2] == ("volume", "ls"):
            return "owned" if f"label={OWNER}" in args else "owned unlabelled unrelated"
        removed.append(args)
        return ""

    project.cleanup(docker)
    assert removed == [
        ("rm", "--force", "key-holder", "old-service"),
        ("rm", "--force", "container", "guard"),
        ("volume", "rm", "owned"),
    ]


def test_cleanup_failure_is_visible_without_diagnostics(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(*_: str) -> str:
        raise OSError(MARKER)

    monkeypatch.setattr(project, "local_docker", fail)
    assert project.main(["cleanup"]) == 1
    assert capsys.readouterr() == ("", "Could not remove the coding test project.\n")


def test_a_cleanup_that_worked_prints_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The keyed recipe runs it in a public log, so it shows nothing it read."""
    calls: list[tuple[str, ...]] = []

    def docker(*args: str) -> str:
        calls.append(args)
        return str(JOB) if args[-2] == "--format" else MARKER

    monkeypatch.setattr(project, "local_docker", docker)
    assert project.main(["cleanup"]) == 0
    assert capsys.readouterr() == ("", "")
    assert calls[-1] == ("volume", "rm", MARKER)
