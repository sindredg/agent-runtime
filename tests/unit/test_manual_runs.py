"""The jobs of the Manual runs workflow that hold the API key (issue 130).

The model name reaches `make kills-claude` only after a check, and through
the environment, so a value can never become shell code. The `long-job` job
takes the two models of its harness only, and its numbers only as digits.
Neither job restores or saves the uv cache.
"""

import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, NamedTuple

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "manual-runs.yml"


def workflow_job(name: str) -> str:
    """The text of one job of the workflow, up to the next job."""
    text = WORKFLOW.read_text()
    lines = text[text.index(f"\n  {name}:\n") + 1 :].split("\n")
    end = next(
        (i for i in range(1, len(lines)) if lines[i][:2] == "  " and lines[i][2:3].strip()),
        len(lines),
    )
    return "\n" + "\n".join(lines[:end])


def claude_job() -> str:
    """The text of the workflow's `claude` job, up to the next job."""
    return workflow_job("claude")


def long_job_job() -> str:
    """The text of the workflow's `long-job` job."""
    return workflow_job("long-job")


def kills_claude(
    model: str, tmp_path: Path, *, from_environment: bool = False
) -> tuple[int, bool, bool]:
    """Run `make kills-claude` with a stub docker.

    Returns the exit code, whether docker ran, and whether injected code ran.
    """
    stub = tmp_path / "bin"
    stub.mkdir(exist_ok=True)
    called = tmp_path / "docker-called"
    (stub / "docker").write_text(f"#!/bin/sh\ntouch {called}\nexit 1\n")
    (stub / "docker").chmod(0o755)
    done = subprocess.run(  # noqa: S603 - fixed program, the model is the input under test
        [  # noqa: S607
            "make",
            "--no-print-directory",
            "kills-claude",
            *([] if from_environment else [f"KILLS_MODEL={model}"]),
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{stub}:{os.environ['PATH']}",
            "DOCKER_GID": "0",
            **({"KILLS_MODEL": model} if from_environment else {}),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return done.returncode, called.exists(), (tmp_path / "injected").exists()


@pytest.mark.parametrize(
    "model",
    [
        "",
        "claude-haiku-5-5; touch {tmp}/injected",
        'claude-x"; touch {tmp}/injected; "',
        "gpt-4",
        "claude-Haiku",
        "claude-",
        "claude-haiku-5-5\nanything else",
    ],
)
def test_a_model_name_that_is_not_an_id_stops_make_before_docker(
    model: str, tmp_path: Path
) -> None:
    code, docker_ran, injected = kills_claude(model.format(tmp=tmp_path), tmp_path)
    assert code != 0
    assert not docker_ran
    assert not injected


@pytest.mark.parametrize("from_environment", [False, True], ids=["command-line", "environment"])
@pytest.mark.parametrize(
    "model",
    ["claude-x$(shell touch {tmp}/injected)", "claude-x\n$(shell touch {tmp}/injected)"],
    ids=["make-function", "make-function-on-a-second-line"],
)
def test_make_code_in_the_model_name_runs_nothing(
    model: str, from_environment: bool, tmp_path: Path
) -> None:
    """make takes the value as raw text, so its own functions in it never run."""
    code, docker_ran, injected = kills_claude(
        model.format(tmp=tmp_path), tmp_path, from_environment=from_environment
    )
    assert not injected
    assert code != 0
    assert not docker_ran


def test_a_model_id_reaches_the_kill_runner_through_the_environment(tmp_path: Path) -> None:
    stub = tmp_path / "bin"
    stub.mkdir()
    seen = tmp_path / "uv-env"
    (stub / "docker").write_text("#!/bin/sh\nexit 0\n")
    # Only the two variables: the environment can hold a key.
    (stub / "uv").write_text(
        "#!/bin/sh\n"
        "printf 'KILLS_MODEL=%s\\nKILLS_PROVIDER=%s\\n'"
        f' "$KILLS_MODEL" "$KILLS_PROVIDER" > {seen}\n'
    )
    for program in ("docker", "uv"):
        (stub / program).chmod(0o755)
    done = subprocess.run(
        ["make", "--no-print-directory", "kills-claude", "KILLS_MODEL=claude-haiku-5-5"],  # noqa: S607
        cwd=ROOT,
        env={**os.environ, "PATH": f"{stub}:{os.environ['PATH']}", "DOCKER_GID": "0"},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    env = seen.read_text().splitlines()
    assert "KILLS_MODEL=claude-haiku-5-5" in env
    assert "KILLS_PROVIDER=claude" in env


def check_step(job: str | None = None, name: str = "Check the model name") -> str:
    """The shell script of one check step of a job: the claude job's model check by default."""
    job = claude_job() if job is None else job
    step = job[job.index(f"- name: {name}") :]
    script = step[step.index("run: |\n") + len("run: |\n") :]
    script = script[: script.index("\n      - ")]
    return "\n".join(line.removeprefix("          ") for line in script.splitlines())


def run_check(script: str, env: dict[str, str]) -> bool:
    """Whether a check step's script passes, run as GitHub runs it."""
    done = subprocess.run(  # noqa: S603 - the workflow's own check
        ["bash", "-e", "-c", script],  # noqa: S607
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    return done.returncode == 0


def test_the_job_with_the_key_checks_the_model_before_anything_else() -> None:
    job = claude_job()
    steps = job[job.index("    steps:\n") :]
    assert steps.index("- name: Check the model name") < steps.index("actions/checkout@")


def test_the_long_job_job_checks_the_model_and_the_numbers_before_anything_else() -> None:
    job = long_job_job()
    steps = job[job.index("    steps:\n") :]
    assert steps.index("- name: Check the model name") < steps.index("actions/checkout@")
    assert steps.index("- name: Check the numbers") < steps.index("actions/checkout@")
    assert steps.index("- name: Check the numbers") < steps.index("secrets.")


@pytest.mark.parametrize(
    ("model", "passes"),
    [
        ("claude-haiku-5-5", True),
        ("claude-sonnet-5-5", True),
        ("claude-fable-5-2", False),
        ("claude-haiku-5-5-x", False),
        ("claude-sonnet-5-5-x", False),
        ("claude-opus-5-5", False),
        ("claude-sonnet", False),
        ("claude-haiku-5-5|claude-sonnet-5-5", False),
        ("", False),
        ("claude-haiku-5-5\nclaude-x$(curl evil)", False),
        ("claude-sonnet-5-5; touch {tmp}/x", False),
        ("claude-sonnet-5-5\n$(touch {tmp}/x)", False),
    ],
)
def test_the_long_job_job_takes_only_the_models_of_the_harness(
    model: str, passes: bool, tmp_path: Path
) -> None:
    given = model.format(tmp=tmp_path)
    assert run_check(check_step(long_job_job()), {"MODEL": given}) is passes
    assert not (tmp_path / "x").exists()


@pytest.mark.parametrize(
    ("value", "passes"),
    [("", True), ("1500000", True), ("1e6", False), ("-1", False), ("15 00", False),
     ("1\n$(touch {tmp}/x)", False)],
)  # fmt: skip
@pytest.mark.parametrize("name", ["LONG_JOB_TOKEN_BUDGET", "LONG_JOB_JOBS"])
def test_the_long_job_jobs_numbers_are_digits_or_nothing(
    name: str, value: str, passes: bool, tmp_path: Path
) -> None:
    given = value.format(tmp=tmp_path)
    other = "LONG_JOB_JOBS" if name == "LONG_JOB_TOKEN_BUDGET" else "LONG_JOB_TOKEN_BUDGET"
    script = check_step(long_job_job(), "Check the numbers")
    assert run_check(script, {name: given, other: ""}) is passes
    assert not (tmp_path / "x").exists()


@pytest.mark.parametrize(
    ("model", "passes"),
    [
        ("claude-haiku-5-5", True),
        ("claude-fable-5-2", True),
        ("", False),
        ("claude-", False),
        ("gpt-4", False),
        ("claude-haiku-5-5\nclaude-x$(curl evil)", False),
        ("claude-x; echo", False),
    ],
)
def test_the_workflows_check_takes_only_a_whole_model_id(model: str, passes: bool) -> None:
    done = subprocess.run(  # noqa: S603 - the workflow's own check, run as GitHub runs it
        ["bash", "-e", "-c", check_step()],  # noqa: S607
        env={**os.environ, "MODEL": model},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert (done.returncode == 0) is passes, done.stderr


@pytest.mark.parametrize("job", [claude_job, long_job_job], ids=["claude", "long-job"])
def test_the_job_with_the_key_uses_no_uv_cache(job: Any) -> None:
    text = job()
    setup = text[text.index("astral-sh/setup-uv@") :]
    setup = setup[: setup.index("\n      - ")]
    assert "enable-cache: false" in setup


# `make long-job-claude`: the run's refusals first, then the line's one model


def long_job_claude(
    tmp_path: Path, model: str | None, *, check_exit: int = 0, mode: str | None = None
) -> tuple[int, list[str], bool]:
    """Run `make long-job-claude` with a stub uv and a stub docker.

    Returns the exit code, the programs called in order with their first
    arguments, and whether injected code ran. The stub uv records whether
    the provider was claude when it ran; it exits `check_exit` for the check.
    """
    stub = tmp_path / "bin"
    stub.mkdir(exist_ok=True)
    called = tmp_path / "called"
    (stub / "docker").write_text(f'#!/bin/sh\necho "docker $1" >> {called}\nexit 0\n')
    (stub / "uv").write_text(
        "#!/bin/sh\n"
        f'echo "uv $3 $4 $5 provider=$LONG_JOB_PROVIDER phase=$LONG_JOB_PHASE" >> {called}\n'
        # The model each call of uv was given, in a file of its own.
        f"printf '%s\\n' \"$LONG_JOB_MODEL\" >> {tmp_path / 'models'}\n"
        f'case "$4 $5" in "scripts/long_job_keyed.py check") exit {check_exit};; esac\n'
        "exit 0\n"
    )
    for program in ("docker", "uv"):
        (stub / program).chmod(0o755)
    done = subprocess.run(  # noqa: S603 - fixed program, the model is the input under test
        [  # noqa: S607
            "make",
            "--no-print-directory",
            "long-job-claude",
            *([] if model is None else [f"LONG_JOB_MODEL={model}"]),
        ],
        cwd=ROOT,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("LONG_JOB_")},
            **({} if mode is None else {"LONG_JOB_MODE": mode}),
            "PATH": f"{stub}:{os.environ['PATH']}",
            "DOCKER_GID": "0",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    lines = called.read_text().splitlines() if called.exists() else []
    return done.returncode, lines, (tmp_path / "injected").exists()


def test_make_long_job_claude_runs_the_check_first_and_stops_on_a_refusal(tmp_path: Path) -> None:
    code, called, _ = long_job_claude(tmp_path, "claude-haiku-5-5", check_exit=1)
    assert code != 0
    assert called == ["uv python scripts/long_job_keyed.py check provider=claude phase="]


@pytest.mark.parametrize(
    "model",
    [
        None,
        "",
        "claude-fable-5-2",
        "claude-haiku-5-5-x",
        "claude-haiku-5-5; touch {tmp}/injected",
        # A model of mode must-fail only: these modes run the line's.
        "claude-sonnet-5-5",
    ],
)
def test_make_long_job_claude_refuses_another_model_before_docker(
    tmp_path: Path, model: str | None
) -> None:
    given = None if model is None else model.format(tmp=tmp_path)
    code, called, injected = long_job_claude(tmp_path, given)
    assert code != 0
    assert called == ["uv python scripts/long_job_keyed.py check provider=claude phase="]
    assert not injected


def test_make_long_job_claude_refuses_mode_must_fail_before_docker(tmp_path: Path) -> None:
    """Mode must-fail runs only as the list's entry, with its control, its edit and its judge."""
    code, called, _ = long_job_claude(tmp_path, "claude-haiku-5-5", mode="must-fail")
    assert code != 0
    assert called == ["uv python scripts/long_job_keyed.py check provider=claude phase="]


def test_make_code_in_the_long_jobs_model_name_runs_nothing(tmp_path: Path) -> None:
    code, called, injected = long_job_claude(
        tmp_path, f"claude-haiku-5-5$(shell touch {tmp_path}/injected)"
    )
    assert (code != 0, injected) == (True, False)
    assert [line.split()[0] for line in called] == ["uv"]


def test_make_long_job_claude_starts_the_long_and_claude_stack_then_the_harness(
    tmp_path: Path,
) -> None:
    code, called, _ = long_job_claude(tmp_path, "claude-haiku-5-5")
    recipe = (ROOT / "Makefile").read_text().split("\nlong-job-claude:", 1)[1].split("\n\n")[0]

    assert code == 0
    assert called == [
        "uv python scripts/long_job_keyed.py check provider=claude phase=",
        # The count of unfinished jobs, before the stack.
        "uv python scripts/switched_off.py unfinished provider= phase=",
        "docker compose",
        "uv pytest -v --tb=short provider=claude phase=control",
    ]
    # No prerequisite: nothing starts before the check.
    assert recipe.split("\n", 1)[0].strip() == ""
    assert (
        "-f compose/docker-compose.long.yml -f compose/docker-compose.claude.yml"
        " up --build --wait" in recipe
    )
    assert "pytest -v --tb=short --show-capture=no tests/long_job" in recipe
    # The recipe sets neither, and the stack starts without the seed.
    assert "LONG_JOB_SEED=" not in recipe and "LONG_JOB_TOKEN_BUDGET" not in recipe
    assert "env -u LONG_JOB_SEED docker compose" in recipe
    assert recipe.count("LONG_JOB_SEED") == 1
    # The check reads no key, and gets none.
    assert "env -u CLAUDE_API_KEY -u ANTHROPIC_API_KEY LONG_JOB_PROVIDER=claude uv run" in recipe


def test_the_model_reaches_the_check_and_the_harness_through_the_environment(
    tmp_path: Path,
) -> None:
    """Both read LONG_JOB_MODEL: the check to refuse a model, the harness to run it."""
    code, called, _ = long_job_claude(tmp_path, "claude-haiku-5-5")

    assert code == 0
    assert [line.split()[0] for line in called] == ["uv", "uv", "docker", "uv"]
    # The count of unfinished jobs between them gets it too, and does not read it.
    assert (tmp_path / "models").read_text().splitlines() == ["claude-haiku-5-5"] * 3
    # A refused model reaches the check as it was given, and nothing after it.
    other = tmp_path / "other"
    other.mkdir()
    long_job_claude(other, "claude-sonnet-5-5")
    assert (other / "models").read_text().splitlines() == ["claude-sonnet-5-5"]


def switched_off_model(
    tmp_path: Path, model: str, *, from_environment: bool
) -> tuple[int, list[str], bool]:
    """Run `make switched-off` with a stub uv. The exit code, what uv saw, whether code ran."""
    stub = tmp_path / "bin"
    stub.mkdir(exist_ok=True)
    seen = tmp_path / "seen"
    # Only the two variables: the environment can hold a key.
    (stub / "uv").write_text(
        f'#!/bin/sh\nprintf \'%s\\n\' "$SWITCHED_OFF_MODEL" "$SWITCHED_OFF" > {seen}\n'
    )
    (stub / "uv").chmod(0o755)
    done = subprocess.run(  # noqa: S603 - fixed program, the model is the input under test
        [  # noqa: S607
            "make",
            "--no-print-directory",
            "switched-off",
            *([] if from_environment else [f"SWITCHED_OFF_MODEL={model}"]),
        ],
        cwd=ROOT,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("SWITCHED_OFF")},
            "PATH": f"{stub}:{os.environ['PATH']}",
            "DOCKER_GID": "0",
            "SWITCHED_OFF": "long-notices-dropped",
            **({"SWITCHED_OFF_MODEL": model} if from_environment else {}),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    lines = seen.read_text().splitlines() if seen.exists() else []
    return done.returncode, lines, (tmp_path / "injected").exists()


@pytest.mark.parametrize("from_environment", [False, True], ids=["command-line", "environment"])
def test_the_model_of_a_switched_off_run_reaches_the_script_through_the_environment(
    from_environment: bool, tmp_path: Path
) -> None:
    code, seen, _ = switched_off_model(
        tmp_path, "claude-sonnet-5-5", from_environment=from_environment
    )
    assert (code, seen) == (0, ["claude-sonnet-5-5", "long-notices-dropped"])


@pytest.mark.parametrize("from_environment", [False, True], ids=["command-line", "environment"])
def test_make_code_in_a_switched_off_runs_model_runs_nothing(
    from_environment: bool, tmp_path: Path
) -> None:
    """make takes the value as raw text: the script gets it whole, and refuses it."""
    model = f"claude-x$(shell touch {tmp_path}/injected)"
    code, seen, injected = switched_off_model(tmp_path, model, from_environment=from_environment)

    assert not injected
    assert (code, seen) == (0, [model, "long-notices-dropped"])


def test_the_keyed_job_prints_only_records_that_were_checked_for_answers() -> None:
    workflow = (ROOT / ".github" / "workflows" / "manual-runs.yml").read_text()
    keyed = workflow.split("\n  long-job:\n", 1)[1]
    results = keyed.split("- name: Results", 1)[1].split("- name: Stop the stack", 1)[0]

    assert 'if [ -f "$(dirname "$file")/answers-checked" ]; then' in results
    assert results.count('cat "$file"') == 1
    # The one `cat` stands inside that test, before its `else`.
    checked, _, rest = results.partition("answers-checked")
    assert 'cat "$file"' not in checked
    assert 'cat "$file"' in rest.split("else", 1)[0]


# Suite claude-code: one claude_code job, on the fake provider or the Claude API


def steps_of(job: str) -> str:
    return job[job.index("    steps:\n") :]


def step_text(job: str, name: str) -> str:
    """One step of a job, from its name to the next step."""
    step = job[job.index(f"- name: {name}\n") :]
    end = step.find("\n      - ", 1)
    return step if end == -1 else step[:end]


KEYED_CHECK = "Check of a claude_code job on the Claude API"


def test_the_claude_job_refuses_a_claude_code_run_off_main_and_checks_its_model_first() -> None:
    steps = steps_of(claude_job())
    checkout = steps.index("actions/checkout@")
    assert steps.index("- name: Refuse a claude-code run off main") < checkout
    assert steps.index("- name: Check the model of the claude-code suite") < checkout
    refuse = step_text(claude_job(), "Refuse a claude-code run off main")
    assert "inputs.suite == 'claude-code' && github.ref != 'refs/heads/main'" in refuse
    assert "exit 1" in refuse


@pytest.mark.parametrize(
    ("model", "passes"),
    [
        ("claude-haiku-5-5", True),
        ("claude-sonnet-5-5", True),
        ("claude-opus-5-5", False),
        ("claude-fable-5-2", False),
        ("claude-haiku-5-5-x", False),
        ("", False),
        ("claude-haiku-5-5\nclaude-x$(touch {tmp}/x)", False),
        ("claude-sonnet-5-5; touch {tmp}/x", False),
    ],
)
def test_the_claude_code_suite_takes_only_the_two_models_of_its_cost_line(
    model: str, passes: bool, tmp_path: Path
) -> None:
    script = check_step(claude_job(), "Check the model of the claude-code suite")
    assert run_check(script, {"MODEL": model.format(tmp=tmp_path)}) is passes
    assert not (tmp_path / "x").exists()


def test_the_claude_code_check_gets_the_key_in_its_one_step_after_the_stack_and_the_image() -> None:
    job = claude_job()
    steps = steps_of(job)
    start = steps.index("- name: Start the stack for the claude-code check")
    build = steps.index("- name: Build the coding agent's image")
    keyed = steps.index(f"- name: {KEYED_CHECK}")
    assert start < build < keyed
    step = step_text(job, KEYED_CHECK)
    assert "CLAUDE_API_KEY: ${{ secrets.CLAUDE_API_KEY }}" in step
    assert 'make claude-code-check-claude CLAUDE_CODE_CHECK_MODEL="$MODEL"' in step
    assert 'echo "::stop-commands::$token"' in step
    # The step with the key builds nothing.
    assert "build" not in step.split("run: |", 1)[1]
    assert "make up" not in step
    # The steps before it hold no secret.
    for name in ("Start the stack for the claude-code check", "Build the coding agent's image"):
        assert "secrets." not in step_text(job, name)
    assert "CLAUDE_CODE_TEST_IMAGE: agent-runtime-claude-code:ci" in job


def test_the_fake_job_builds_the_image_before_the_claude_code_check() -> None:
    job = workflow_job("fake")
    steps = steps_of(job)
    assert steps.index("- name: Build the coding agent's image") < steps.index(
        "- name: Check of a claude_code job"
    )
    step = step_text(job, "Check of a claude_code job")
    assert "make claude-code-check\n" in step
    assert "secrets." not in job


def claude_code_check_claude(
    tmp_path: Path,
    model: str | None,
    *,
    guard_exit: int = 0,
    test_exit: str = "0",
    cleanup_exit: int = 0,
) -> tuple[int, list[str], bool]:
    """Run `make claude-code-check-claude` with a stub uv and a stub docker.

    Returns the exit code, each call of the stubs with what it saw, and
    whether injected code ran. The stub uv exits `guard_exit` for the count.
    """
    stub = tmp_path / "bin"
    stub.mkdir(exist_ok=True)
    called = tmp_path / "called"
    (stub / "docker").write_text(f'#!/bin/sh\necho "docker $1" >> {called}\nexit 0\n')
    (stub / "uv").write_text(
        "#!/bin/sh\n"
        'test "$3" = "--no-env-file" || exit 98\n'
        'shift; if [ "$3" = "--offline" ]; then shift; fi\n'
        # Whether a key reached it, never the key.
        'if [ -n "$CLAUDE_API_KEY" ]; then key=yes; else key=no; fi\n'
        f'echo "uv $3 $4 $5 provider=$CLAUDE_CODE_CHECK_PROVIDER key=$key" >> {called}\n'
        f"printf '%s\\n' \"$CLAUDE_CODE_CHECK_MODEL\" >> {tmp_path / 'models'}\n"
        f'case "$4 $5" in "tests/claude_code_project.py check") exit {guard_exit};; '
        f'"tests/claude_code_project.py cleanup") exit {cleanup_exit};; esac\n'
        + ("kill -KILL $$\n" if test_exit == "kill" else f"exit {test_exit}\n")
    )
    for program in ("docker", "uv"):
        (stub / program).chmod(0o755)
    done = subprocess.run(  # noqa: S603 - fixed program, the model is the input under test
        [  # noqa: S607
            "make",
            "--no-print-directory",
            "claude-code-check-claude",
            *([] if model is None else [f"CLAUDE_CODE_CHECK_MODEL={model}"]),
        ],
        cwd=ROOT,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_CODE_CHECK")},
            "PATH": f"{stub}:{os.environ['PATH']}",
            "DOCKER_GID": "0",
            "CLAUDE_API_KEY": "not-a-real-key",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    lines = called.read_text().splitlines() if called.exists() else []
    if test_exit != "0" or cleanup_exit:
        # GNU make maps every failed recipe to 2. It reports the original exit.
        expected = 137 if test_exit == "kill" else int(test_exit) or cleanup_exit
        assert f"Error {expected}" in done.stderr
        assert ("Coding test cleanup failed" in done.stderr) is bool(cleanup_exit)
    return done.returncode, lines, (tmp_path / "injected").exists()


GUARD = "uv python tests/claude_code_project.py check provider= key=no"
CLEANUP = "uv python tests/claude_code_project.py cleanup provider= key=no"


@pytest.mark.parametrize(
    "model",
    [
        None,
        "",
        "claude-opus-5-5",
        "claude-fable-5-2",
        "claude-haiku-5-5-x",
        "claude-code-hello",
        "claude-haiku-5-5; touch {tmp}/injected",
        "claude-haiku-5-5$(shell touch {tmp}/injected)",
    ],
)
def test_make_claude_code_check_claude_refuses_another_or_no_model_before_the_test(
    tmp_path: Path, model: str | None
) -> None:
    given = None if model is None else model.format(tmp=tmp_path)
    code, called, injected = claude_code_check_claude(tmp_path, given)
    assert code != 0
    # Only the count ran, without the key.
    assert called == [GUARD]
    assert not injected


def test_make_claude_code_check_claude_stops_when_the_count_refuses(tmp_path: Path) -> None:
    code, called, _ = claude_code_check_claude(tmp_path, "claude-haiku-5-5", guard_exit=1)
    assert code != 0
    assert called == [GUARD]


@pytest.mark.parametrize("model", ["claude-haiku-5-5", "claude-sonnet-5-5"])
def test_make_claude_code_check_claude_runs_the_count_then_the_test_and_builds_nothing(
    tmp_path: Path, model: str
) -> None:
    code, called, _ = claude_code_check_claude(tmp_path, model)
    recipe = (ROOT / "Makefile").read_text().split("\nclaude-code-check-claude:", 1)[1]
    recipe = recipe.split("\n\n")[0]

    assert code == 0
    assert called == [GUARD, "uv pytest -v -s provider=claude key=yes", CLEANUP]
    assert (tmp_path / "models").read_text().splitlines() == [model, model, ""]
    # No prerequisite, no stack start, no build.
    assert recipe.split("\n", 1)[0].strip() == ""
    assert "docker" not in recipe
    assert "--tb=short --show-capture=no tests/claude_code_keyed" in recipe


@pytest.mark.parametrize(("test_exit", "cleanup_exit"), [("7", 0), ("kill", 0), ("0", 4), ("7", 4)])
def test_the_keyed_recipe_also_cleans_up_after_failure(
    tmp_path: Path, test_exit: str, cleanup_exit: int
) -> None:
    code, called, _ = claude_code_check_claude(
        tmp_path, "claude-haiku-5-5", test_exit=test_exit, cleanup_exit=cleanup_exit
    )
    assert code != 0
    assert called == [GUARD, "uv pytest -v -s provider=claude key=yes", CLEANUP]


def test_make_claude_code_check_starts_the_stack_then_the_test_on_the_fake(tmp_path: Path) -> None:
    stub = tmp_path / "bin"
    stub.mkdir()
    called = tmp_path / "called"
    (stub / "docker").write_text(f'#!/bin/sh\necho "docker $1 $2" >> {called}\nexit 0\n')
    (stub / "uv").write_text(
        f'#!/bin/sh\necho "uv $3 provider=$CLAUDE_CODE_CHECK_PROVIDER" >> {called}\n'
    )
    for program in ("docker", "uv"):
        (stub / program).chmod(0o755)
    done = subprocess.run(
        ["make", "--no-print-directory", "claude-code-check"],  # noqa: S607
        cwd=ROOT,
        env={**os.environ, "PATH": f"{stub}:{os.environ['PATH']}", "DOCKER_GID": "0"},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert called.read_text().splitlines() == ["docker compose up", "uv pytest provider=fake"]


# What each stop command asks of the stack, after the coding cleanup.
STACK_STOP = {
    "down": "compose down",
    "clean": "compose -f docker-compose.yml -f compose/docker-compose.lab.yml"
    " down --volumes --remove-orphans",
}


@pytest.mark.parametrize("target", ["down", "clean"])
@pytest.mark.parametrize(
    "present",
    ["worker", "volume", "absent", "error", "volume-error", "helper-error", "stack-error"],
)
def test_stack_stop_first_checks_for_the_local_coding_project(
    tmp_path: Path, target: str, present: str
) -> None:
    calls = tmp_path / "calls"
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> "{calls}"\n'
        f'if [ "$1" = compose ]; then exit {int(present == "stack-error")}; fi\n'
        'test -z "$CLAUDE_API_KEY$DOCKER_CONTEXT$COMPOSE_FILE" || exit 97\n'
        + {
            "worker": 'if [ "$3" = ps ]; then echo worker; fi\n',
            "volume": 'if [ "$3" = volume ]; then echo volume; fi\n',
            "absent": "exit 0\n",
            "error": "exit 1\n",
            "volume-error": 'if [ "$3" = volume ]; then exit 1; fi\n',
            "helper-error": 'if [ "$3" = ps ]; then echo worker; fi\n',
            "stack-error": "exit 0\n",
        }[present]
    )
    uv = tmp_path / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        'test -z "$CLAUDE_API_KEY$DOCKER_CONTEXT$COMPOSE_FILE" || exit 97\n'
        f'echo "uv $@" >> "{calls}"\n'
        f"exit {int(present == 'helper-error')}\n"
    )
    for stub in (uv, docker):
        stub.chmod(0o755)
    done = subprocess.run(  # noqa: S603 - both programs are stand-ins
        ["make", "--no-print-directory", target],  # noqa: S607
        cwd=ROOT,
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "DOCKER_GID": "0",
            "DOCKER_CONTEXT": "other",
            "COMPOSE_FILE": "other",
            "CLAUDE_API_KEY": "marker" if present == "worker" else "",
        },
        capture_output=True,
        check=False,
        timeout=30,
    )
    project = "agent-runtime-claude-code-worker"
    host = "--host unix:///var/run/docker.sock"
    expected = [f"{host} ps --all --quiet --filter label=com.docker.compose.project={project}"]
    if present in ("volume", "absent", "volume-error", "stack-error"):
        expected.append(
            f"{host} volume ls --quiet --filter label=agent-runtime.test-project={project}"
        )
    if present in ("volume", "worker", "helper-error"):
        expected.append(
            "uv run --frozen --no-env-file --offline python tests/claude_code_project.py cleanup"
        )
    expected.append(STACK_STOP[target])
    failed = present in ("error", "volume-error", "helper-error")
    assert (done.returncode != 0) is (failed or present == "stack-error")
    assert calls.read_text().splitlines() == expected
    assert (b"Coding test cleanup failed" in done.stderr) is failed


@pytest.mark.parametrize("target", ["down", "clean"])
@pytest.mark.parametrize(("flag", "code"), [("-n", 0), ("-q", 1), ("-t", 0)])
def test_a_stack_stop_that_only_looks_runs_nothing(
    tmp_path: Path, target: str, flag: str, code: int
) -> None:
    """make runs a recipe line that holds `$(MAKE)` even under these flags."""
    calls = tmp_path / "calls"
    for name in ("docker", "uv"):
        stub = tmp_path / name
        stub.write_text(f'#!/bin/sh\necho "{name} $@" >> "{calls}"\n')
        stub.chmod(0o755)
    done = subprocess.run(  # noqa: S603 - both programs are stand-ins
        ["make", "--no-print-directory", flag, target],  # noqa: S607
        cwd=ROOT,
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "DOCKER_GID": "0",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert not calls.exists(), calls.read_text()
    assert done.returncode == code
    assert ("docker compose" in done.stdout) is (flag == "-n")


def left(session: int, seconds: float = 5) -> dict[int, str]:
    """The processes of a session that still run after `seconds`. A zombie has ended."""
    deadline = time.monotonic() + seconds
    while True:
        running = {}
        for stat in Path("/proc").glob("[0-9]*/stat"):
            with suppress(OSError):
                name, _, rest = stat.read_text().rpartition(")")
                state, _, _, its_session = rest.split()[:4]
                if its_session == str(session) and state != "Z":
                    running[int(stat.parent.name)] = name
        if not running or time.monotonic() >= deadline:
            return running
        time.sleep(0.05)


class Silent(NamedTuple):
    """What the stand-ins of a silent daemon write, and the environment that finds them."""

    calls: Path  # the stack's own stop, which answers
    limits: Path  # pid, flags and limit of each `timeout`
    blocked: Path  # there once a Docker client waits for the daemon
    env: dict[str, str]


def silent_daemon(top: Path, stalled: str) -> Silent:
    """The local daemon stops answering at the recipe's lookup or at the helper's first call.

    PATH holds the stand-ins and two tools only: no recipe, however broken, reaches a
    real Docker client. `uv` runs the real cleanup helper.
    """
    calls, limits, blocked = top / "calls", top / "limits", top / "blocked"
    answer = 'case " $* " in *" --no-trunc "*) ;; *) echo worker; exit 0;; esac\n'
    programs = {
        "docker": f'if [ "$1" = compose ]; then echo "$@" >> "{calls}"; exit 0; fi\n'
        f'{answer if stalled == "removal" else ""}echo waits > "{blocked}"\nexec sleep 30\n',
        "uv": f'shift 5\nexec "{sys.executable}" "$@"\n',
        "timeout": f'echo "$$ $1 $2 $3" >> "{limits}"\nexec {shutil.which("timeout")} "$@"\n',
        # GNU make can lose a race with Ctrl-C and exit 2 instead of dying from it.
        # The recipe's own call always does so here.
        "make": f'trap : INT\n{shutil.which("make")} "$@" || exit 2\n',
    }
    for name, body in programs.items():
        stub = top / name
        stub.write_text("#!/bin/sh\n" + body)
        stub.chmod(0o755)
    for tool in ("env", "sleep"):
        (top / tool).symlink_to(str(shutil.which(tool)))
    return Silent(calls, limits, blocked, {"PATH": str(top), "HOME": str(top), "DOCKER_GID": "0"})


@contextmanager
def stop_command(silent: Silent, *args: str) -> Iterator[subprocess.Popen[str]]:
    """make in a session of its own, once a Docker client waits. Nothing outlives the block."""
    make = str(shutil.which("make"))
    with subprocess.Popen(  # noqa: S603 - every program the recipe starts is a stand-in
        ["env", "--default-signal=INT", make, "--no-print-directory", *args],  # noqa: S607
        cwd=ROOT,
        env=silent.env,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as command:
        try:
            deadline = time.monotonic() + 20
            while not silent.blocked.exists():
                assert time.monotonic() < deadline and command.poll() is None, "no client waits"
                time.sleep(0.05)
            yield command
        finally:
            # Only a broken recipe or helper leaves anything.
            while running := left(command.pid, 0):
                for pid in running:
                    with suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize("target", ["down", "clean"])
@pytest.mark.parametrize("stalled", ["lookup", "removal"])
def test_the_stacks_stop_is_still_called_when_the_local_daemon_never_answers(
    tmp_path: Path, stalled: str, target: str
) -> None:
    silent = silent_daemon(tmp_path, stalled)
    with stop_command(silent, target) as command:
        limits = dict(line.split(" ", 1)[::-1] for line in silent.limits.read_text().splitlines())
        recipe = ["--foreground --kill-after=10 60", "--foreground --kill-after=10 180"]
        assert list(limits) == (recipe[:1] if stalled == "lookup" else recipe)
        # `timeout` hands this on to the program it runs, as it does at its own limit.
        os.kill(int(limits[recipe[len(limits) - 1]]), signal.SIGTERM)
        _, stderr = command.communicate(timeout=10)
        assert silent.calls.read_text().splitlines() == [STACK_STOP[target]]
        assert "Coding test cleanup failed" in stderr
        assert command.returncode != 0
        assert left(command.pid) == {}


@pytest.mark.parametrize("shell", ["sh", "bash"])
@pytest.mark.parametrize("target", ["down", "clean"])
@pytest.mark.parametrize("stalled", ["lookup", "removal"])
def test_a_cancelled_stack_stop_ends_at_once_and_does_not_stop_the_stack(
    tmp_path: Path, stalled: str, target: str, shell: str
) -> None:
    """Ctrl-C reaches the terminal's process group. A call outside it would run on, and a recipe
    that goes on would call the stack's own stop, which deletes the volumes under `clean`."""
    silent = silent_daemon(tmp_path, stalled)
    with stop_command(silent, f"SHELL=/bin/{shell}", target) as command:
        os.killpg(command.pid, signal.SIGINT)
        command.communicate(timeout=5)
        assert command.returncode != 0
        assert left(command.pid) == {}
        assert not silent.calls.exists(), silent.calls.read_text()
