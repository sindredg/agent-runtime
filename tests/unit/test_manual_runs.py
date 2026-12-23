"""The jobs of the Manual runs workflow that hold the API key (issue 130).

The model name reaches `make kills-claude` only after a check, and through
the environment, so a value can never become shell code. The `long-job` job
takes the two models of its harness only, and its numbers only as digits.
Neither job restores or saves the uv cache.
"""

import hashlib
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from claude_code_alone import twin
from claude_code_delivery import settings as delivery
from runtime.api.models import JobSubmission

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
    assert steps.index("- name: Check the delivery run") < checkout
    refuse = step_text(claude_job(), "Refuse a claude-code run off main")
    assert "startsWith(inputs.suite, 'claude-code') && github.ref != 'refs/heads/main'" in refuse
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
    job = claude_job()
    assert "if: inputs.suite == 'claude-code'\n" in step_text(
        job, "Check the model of the claude-code suite"
    )
    script = check_step(job, "Check the model of the claude-code suite")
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
    assert "if: inputs.suite == 'claude-code'\n" in step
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


FREE_DELIVERY = "Delivery run on the fake provider"
PAID_DELIVERY = "Delivery run on the Claude API"
FOLDER = delivery.RECORDS.relative_to(ROOT).as_posix()
DELIVERY_IF = "inputs.suite == 'claude-code-delivery'"
BOTH_SUITES = "if: startsWith(inputs.suite, 'claude-code')"


@pytest.mark.parametrize("task", delivery.TASKS.values(), ids=lambda task: task.name)
def test_delivery_accepts_only_the_tasks_model_on_the_first_attempt(task: delivery.Task) -> None:
    job = claude_job()
    assert f"if: {DELIVERY_IF}\n" in step_text(job, "Check the delivery run")
    script = check_step(job, "Check the delivery run")
    environ = {"CLAUDE_CODE_DELIVERY_TASK": task.name, "GITHUB_RUN_ATTEMPT": "1"}
    models = ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-sonnet-5-6", "claude-opus-5-5")
    assert [m for m in models if run_check(script, {**environ, "MODEL": m})] == [task.model]
    assert not run_check(script, {**environ, "MODEL": task.model, "GITHUB_RUN_ATTEMPT": "2"})


@pytest.mark.parametrize("provider", delivery.PROVIDERS)
def test_delivery_runs_for_free_first_and_uploads_only_checked_files(provider: str) -> None:
    job = workflow_job(provider)
    image = "Build the coding agent's image"
    assert BOTH_SUITES in step_text(job, image)
    assert job.index(image) < job.index(FREE_DELIVERY) < job.index("Delivered files")
    free = step_text(job, FREE_DELIVERY)
    assert f"if: {DELIVERY_IF}\n" in free
    assert "make claude-code-delivery\n" in free
    assert "secrets." not in free
    upload = step_text(job, "Delivered files")
    # Without a free run that passed there is no paid one, whose files would be missing here.
    ran = DELIVERY_IF if provider == "fake" else "steps.free_delivery.outcome == 'success'"
    assert f"if: always() && {ran}\n" in upload
    assert "uses: actions/upload-artifact@" in upload
    assert f"path: {FOLDER}/${{{{ inputs.provider }}}}/checked/\n" in upload
    assert "include-hidden-files: true" in upload
    assert "if-no-files-found: error" in upload
    assert "retention-days: 7" in upload


def test_a_free_run_that_failed_or_was_cut_leaves_its_files() -> None:
    job = claude_job()
    assert "id: free_delivery\n" in step_text(job, FREE_DELIVERY)
    upload = step_text(job, "Files of a free delivery run that failed or was cut")
    ended = [f"steps.free_delivery.outcome == '{end}'" for end in ("failure", "cancelled")]
    assert f"if: >- always() && ({' || '.join(ended)}) uses:" in " ".join(upload.split())
    assert "uses: actions/upload-artifact@" in upload
    assert "claude-code-delivery-fake${{ inputs.delivery_task" in upload
    assert f"path: {FOLDER}/fake/checked/\n" in upload
    assert "include-hidden-files: true" in upload
    assert "if-no-files-found: ignore" in upload
    assert "retention-days: 7" in upload


@pytest.mark.parametrize("path", ["fake/work/raw/steps.json", "claude/checked/record.json"])
def test_the_files_of_a_delivery_run_are_ignored_by_git(path: str) -> None:
    done = subprocess.run(  # noqa: S603 - fixed program, paths from the test
        ["git", "check-ignore", "-q", str(delivery.RECORDS / path)],  # noqa: S607 - git from PATH
        cwd=ROOT,
        check=False,
        timeout=30,
    )
    assert done.returncode == 0


def test_delivery_has_one_keyed_step_after_the_free_run() -> None:
    job = claude_job()
    start = "Start the stack for the claude-code check"
    assert BOTH_SUITES in step_text(job, start)
    assert job.index(start) < job.index("Build the coding agent's image")
    assert job.index(FREE_DELIVERY) < job.index(PAID_DELIVERY) < job.index("Delivered files")
    assert job.index("Delivered files") < job.index("- name: Contract test")
    step = step_text(job, PAID_DELIVERY)
    assert f"if: {DELIVERY_IF}\n" in step
    assert "CLAUDE_API_KEY: ${{ secrets.CLAUDE_API_KEY }}" in step
    assert 'make claude-code-delivery-claude CLAUDE_CODE_CHECK_MODEL="$MODEL"\n' in step
    assert WORKFLOW.read_text().count("claude-code-delivery-claude") == 1
    # A failed free run stops the job before the key's step.
    assert "continue-on-error" not in job
    assert "build" not in step and "make up" not in step


def minutes(text: str) -> int:
    return int(text.split("timeout-minutes: ")[1].splitlines()[0])


def test_delivery_job_and_wait_end_before_the_step_and_workflow_job() -> None:
    submission = JobSubmission.model_validate_json(delivery.JOB_FILE.read_bytes())
    assert submission.kind == "claude_code"
    assert submission.model == delivery.MODEL
    # The run's cost caps.
    assert submission.token_budget == 10_000_000
    assert (delivery.COST_STOP_USD, delivery.COST_STOP_TOTAL_USD) == (8.5, 25.0)
    assert submission.timeout_seconds is not None
    job = claude_job()
    paid = minutes(step_text(job, PAID_DELIVERY))
    wait, set_up = delivery.WAIT_SECONDS["claude"], delivery.SUBMIT_WITHIN_SECONDS
    # 15 minutes are left to read the repository and to write the evidence. A job that
    # succeeds leaves 20.
    assert submission.timeout_seconds < wait <= (paid - 15) * 60 - set_up
    assert submission.timeout_seconds <= (paid - 20) * 60 - set_up
    free = minutes(step_text(job, FREE_DELIVERY))
    assert (free, paid) == (28, 85)
    # The set-up, the wait, all reads and the export at their longest. The rest of each step is
    # for what `make` does before the test, and for the clean-up. A free step that is cut, also
    # in its clean-up, costs the paid run: the paid step then does not start.
    ends = {
        name: set_up + longest + delivery.EVIDENCE_SECONDS + delivery.EXPORT_SECONDS
        for name, longest in delivery.WAIT_SECONDS.items()
    }
    assert ends == {"fake": 21 * 60, "claude": 78 * 60}
    assert ends["fake"] <= (free - 7) * 60 and ends["claude"] <= (paid - 7) * 60
    whole = (
        "    timeout-minutes: >-\n"
        "      ${{ inputs.suite == 'claude-code-alone' && 330\n"
        "      || inputs.suite == 'claude-code-delivery' && 162 || 120 }}\n"
    )
    assert whole in job.split("    steps:")[0]
    # A slow set-up or free run cannot take the paid step's time.
    start = minutes(step_text(job, "Start the stack for the claude-code check"))
    build = minutes(step_text(job, "Build the coding agent's image"))
    assert (start, build) == (12, 12)
    steps = start + build + free + paid
    assert steps <= 162 - 25
    assert f"steps alone may take {steps} minutes" in job


FREE_ALONE = "Run without the runtime on the fake provider"
PAID_ALONE = "Run without the runtime on the Claude API"
ALONE_FILES = "Files of the run without the runtime"
ALONE_IF = "if: inputs.suite == 'claude-code-alone'\n"


@pytest.mark.parametrize(
    ("twins", "models"),
    [
        (twin.TWINS, ["claude-sonnet-5-6"]),
        ("markdown-haiku markdown-haiku", ["claude-haiku-5-5"]),
        ("dashboard markdown-haiku", []),
        # The harness would take its own list, and who approves the job would not see it.
        ("", []),
    ],
)
def test_without_the_runtime_every_twin_takes_the_model_on_the_first_attempt(
    twins: str, models: list[str]
) -> None:
    job = claude_job()
    name = "Check the run without the runtime"
    assert ALONE_IF in step_text(job, name)
    script = check_step(job, name)
    environ = {"CLAUDE_CODE_ALONE_TWINS": twins, "GITHUB_RUN_ATTEMPT": "1"}
    every = ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-sonnet-5-6", "claude-opus-5-5")
    assert [m for m in every if run_check(script, {**environ, "MODEL": m})] == models
    for model in every:
        assert not run_check(script, {**environ, "MODEL": model, "GITHUB_RUN_ATTEMPT": "2"})


def test_without_the_runtime_the_free_run_comes_first_and_one_step_has_the_key() -> None:
    job = claude_job()
    for each in (job, workflow_job("fake")):
        free, upload = step_text(each, FREE_ALONE), step_text(each, ALONE_FILES)
        assert ALONE_IF in free and "make claude-code-alone\n" in free and "secrets." not in free
        assert each.index("Build the coding agent's image") < each.index(FREE_ALONE)
        assert "CLAUDE_CODE_ALONE_TWINS: ${{ inputs.alone_twins }}\n" in each
        # Only what passed the scan. The raw files are in `work`, beside it.
        assert f"path: {twin.RECORDS.relative_to(ROOT)}/*/*/checked/\n" in upload
        assert "if: always() && inputs.suite == 'claude-code-alone'\n" in upload
        assert "include-hidden-files: true" in upload and "if-no-files-found: error" in upload
    assert job.index("Refuse a claude-code run off main") < job.index(FREE_ALONE)
    assert job.index(FREE_ALONE) < job.index(PAID_ALONE) < job.index(ALONE_FILES)
    paid = step_text(job, PAID_ALONE)
    assert ALONE_IF in paid and "CLAUDE_API_KEY: ${{ secrets.CLAUDE_API_KEY }}" in paid
    assert 'make claude-code-alone-claude CLAUDE_CODE_CHECK_MODEL="$MODEL"\n' in paid
    assert WORKFLOW.read_text().count("claude-code-alone-claude") == 1
    # Who approves the paid job sees the twins.
    assert "format('claude-code-alone {0}', inputs.alone_twins)" in job.split("    steps:")[0]
    done = subprocess.run(  # noqa: S603 - fixed program and path
        ["git", "check-ignore", "-q", str(twin.RECORDS / "fake/1-dashboard/work/raw")],  # noqa: S607
        cwd=ROOT,
        check=False,
        timeout=30,
    )
    assert done.returncode == 0


def test_without_the_runtime_the_time_for_all_twins_ends_before_the_step_and_the_job() -> None:
    job = claude_job()
    free, paid = (minutes(step_text(job, name)) for name in (FREE_ALONE, PAID_ALONE))
    # What is left of a step is for the last evidence, `make` and the clean-up.
    assert {"fake": (free - 10) * 60, "claude": (paid - 15) * 60} == twin.SERIES_SECONDS
    # On the Claude API one twin at its longest wait leaves time for others.
    longest = delivery.WAIT_SECONDS["claude"] + twin.CACHE_SECONDS
    assert 3 * longest < twin.SERIES_SECONDS["claude"]
    steps = 12 + 12 + free + paid
    assert f"those without the runtime {steps}.\n" in job
    assert "${{ inputs.suite == 'claude-code-alone' && 330\n" in job and steps <= 330 - 25


CHECK = "claude-code-check-claude"
DELIVERY = "claude-code-delivery-claude"
ALONE = "claude-code-alone-claude"


def coding_recipe(
    tmp_path: Path,
    model: str | None,
    *,
    target: str = CHECK,
    guard_exit: int = 0,
    test_exit: str = "0",
    cleanup_exit: int = 0,
) -> tuple[int, list[str], bool]:
    """Run the coding recipe with a stub uv and a stub docker. Skip any stack start.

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
        'if [ -n "$CLAUDE_API_KEY$ANTHROPIC_API_KEY" ]; then key=yes; else key=no; fi\n'
        f'echo "uv $3 $4 $5 provider=$CLAUDE_CODE_CHECK_PROVIDER key=$key" >> {called}\n'
        f"printf '%s\\n' \"$CLAUDE_CODE_CHECK_MODEL\" >> {tmp_path / 'models'}\n"
        f'case "$4 $5" in "tests/claude_code_project.py check") exit {guard_exit};; '
        f'"tests/claude_code_project.py cleanup") exit {cleanup_exit};; esac\n'
        + ("kill -KILL $$\n" if test_exit == "kill" else f"exit {test_exit}\n")
    )
    for program in ("docker", "uv"):
        (stub / program).chmod(0o755)
    # A specification that is there, so nothing is fetched.
    spec = tmp_path / "spec.txt"
    spec.write_text("spec")
    done = subprocess.run(  # noqa: S603 - fixed program, the model is the input under test
        [  # noqa: S607
            "make",
            "--no-print-directory",
            "--old-file=up",
            target,
            f"DELIVERY_SPEC={spec}",
            f"DELIVERY_SPEC_SHA256={hashlib.sha256(b'spec').hexdigest()}",
            *([] if model is None else [f"CLAUDE_CODE_CHECK_MODEL={model}"]),
        ],
        cwd=ROOT,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_CODE_CHECK")},
            "PATH": f"{stub}:{os.environ['PATH']}",
            "DOCKER_GID": "0",
            "CLAUDE_API_KEY": "not-a-real-key",
            "ANTHROPIC_API_KEY": "not-a-real-key",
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
@pytest.mark.parametrize("target", [CHECK, DELIVERY, ALONE])
def test_keyed_coding_recipe_refuses_another_or_no_model_before_the_test(
    tmp_path: Path, model: str | None, target: str
) -> None:
    given = None if model is None else model.format(tmp=tmp_path)
    code, called, injected = coding_recipe(tmp_path, given, target=target)
    assert code != 0
    # Only the count ran, without the key.
    assert called == [GUARD]
    assert not injected


@pytest.mark.parametrize("target", [DELIVERY, ALONE])
def test_delivery_recipe_refuses_a_model_of_no_task(tmp_path: Path, target: str) -> None:
    code, called, _ = coding_recipe(tmp_path, "claude-sonnet-5-5", target=target)
    assert code != 0
    assert called == [GUARD]


@pytest.mark.parametrize(
    ("target", "model"),
    [
        (CHECK, "claude-haiku-5-5"),
        (DELIVERY, delivery.MODEL),
        ("claude-code-delivery", None),
        (ALONE, delivery.MODEL),
        ("claude-code-alone", None),
    ],
)
def test_coding_recipe_stops_when_the_count_refuses(
    tmp_path: Path, target: str, model: str | None
) -> None:
    # Each gets a model it takes: its own model check would stop another one too.
    code, called, _ = coding_recipe(tmp_path, model, target=target, guard_exit=1)
    assert code != 0
    assert called == [GUARD]


@pytest.mark.parametrize(
    ("target", "model", "suite"),
    [
        (CHECK, "claude-haiku-5-5", "keyed"),
        (CHECK, "claude-sonnet-5-5", "keyed"),
        (DELIVERY, delivery.MODEL, "delivery"),
        (ALONE, delivery.MODEL, "alone"),
    ],
)
def test_keyed_coding_recipe_runs_the_count_then_the_test_and_builds_nothing(
    tmp_path: Path, target: str, model: str, suite: str
) -> None:
    code, called, _ = coding_recipe(tmp_path, model, target=target)
    recipe = (ROOT / "Makefile").read_text().split(f"\n{target}:", 1)[1]
    recipe = recipe.split("\n\n")[0]

    assert code == 0
    assert called == [GUARD, "uv pytest -v -s provider=claude key=yes", CLEANUP]
    assert (tmp_path / "models").read_text().splitlines() == [model, model, ""]
    # No prerequisite, no stack start, no build.
    assert recipe.split("\n", 1)[0].strip() == ""
    assert "docker" not in recipe
    assert f"--tb=short --show-capture=no tests/claude_code_{suite}" in recipe
    assert 'env -i PATH="$$PATH" HOME="$$HOME" uv run --frozen --no-env-file --offline' in recipe


@pytest.mark.parametrize(
    ("suite", "needs"), [("delivery", "claude-code-delivery-spec up"), ("alone", "up")]
)
def test_the_free_run_needs_the_stack_and_runs_the_count_test_and_cleanup(
    tmp_path: Path, suite: str, needs: str
) -> None:
    makefile = (ROOT / "Makefile").read_text()
    target = f"claude-code-{suite}"
    assert f".PHONY: {target} {target}-claude\n" in makefile
    recipe = makefile.split(f"\n{target}: {needs}\n")[1].split("\n\n")[0]
    assert f"--tb=short --show-capture=no tests/claude_code_{suite}" in recipe
    assert 'env -i PATH="$$PATH" HOME="$$HOME" uv run --frozen --no-env-file --offline' in recipe
    code, called, _ = coding_recipe(tmp_path, None, target=target)
    assert code == 0
    assert called == [GUARD, "uv pytest -v -s provider=fake key=no", CLEANUP]


@pytest.mark.parametrize(("test_exit", "cleanup_exit"), [("7", 0), ("kill", 0), ("0", 4), ("7", 4)])
@pytest.mark.parametrize(
    ("target", "model"),
    [(CHECK, "claude-haiku-5-5"), (DELIVERY, delivery.MODEL), (ALONE, delivery.MODEL)],
)
def test_the_keyed_recipe_also_cleans_up_after_failure(
    tmp_path: Path, target: str, model: str, test_exit: str, cleanup_exit: int
) -> None:
    code, called, _ = coding_recipe(
        tmp_path, model, target=target, test_exit=test_exit, cleanup_exit=cleanup_exit
    )
    assert code != 0
    assert called == [GUARD, "uv pytest -v -s provider=claude key=yes", CLEANUP]


@pytest.mark.parametrize("target", ["claude-code-delivery", "claude-code-alone"])
@pytest.mark.parametrize(("test_exit", "cleanup_exit"), [("7", 0), ("kill", 0), ("0", 4), ("7", 4)])
def test_the_free_recipe_also_cleans_up_after_failure(
    tmp_path: Path, test_exit: str, cleanup_exit: int, target: str
) -> None:
    # The step with the key follows this one, so a failed free run has to fail.
    code, called, _ = coding_recipe(
        tmp_path,
        None,
        target=target,
        test_exit=test_exit,
        cleanup_exit=cleanup_exit,
    )
    assert code != 0
    assert called == [GUARD, "uv pytest -v -s provider=fake key=no", CLEANUP]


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
