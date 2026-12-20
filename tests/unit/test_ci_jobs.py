"""Which CI jobs a pull request runs, and how the long job is split over runners.

A pull request into main that changes only files under `docs/` skips the
jobs that build or start the stack. Any doubt runs them: no path, a path
outside `docs/`, a moved file, another base, a push, or a failed `changes`
job. The long job's tests are split over runners, each test on one, except
the test that judges the uninterrupted job: it runs on every runner that
compares with that job. The image pin check runs on a schedule, never on a
change.
"""

import ast
import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / ".github" / "workflows" / "ci.yml"
PINS = ROOT / ".github" / "workflows" / "image-pins.yml"
LONG_TESTS = ROOT / "tests" / "long" / "test_long_job.py"
GATE = [
    "    needs: changes",
    "    if: ${{ !cancelled() && needs.changes.outputs.code != 'false' }}",
]
# The jobs that build or start the stack, skipped when only docs change.
GATED = {
    "stack",
    "integration",
    "escape",
    "chaos",
    "lab",
    "kills",
    "claude-code-kills",
    "long",
    "long-job",
}
# What always runs: the decision, and lint and unit tests of the repository's files.
ALWAYS = {"changes", "python", "yaml"}
# The names the ruleset requires, which must stay as they are.
REQUIRED = {
    "Python lint, types and tests",
    "YAML and workflow lint",
    "Images and compose stack",
    "Integration tests",
    "Escape tests",
    "Chaos tests (short run)",
}


@pytest.fixture(scope="module")
def ci_paths() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ci_paths", ROOT / "scripts" / "ci_paths.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def jobs() -> dict[str, list[str]]:
    """Each job of ci.yml by its id, as its lines."""
    lines = CI.read_text().splitlines()
    start = lines.index("jobs:")
    found: dict[str, list[str]] = {}
    current = ""
    for line in lines[start + 1 :]:
        if match := re.fullmatch(r"  ([a-z][\w-]*):", line):
            current = match[1]
            found[current] = []
        elif current:
            found[current].append(line)
    return found


def step_run(job: list[str], name: str) -> str:
    """The `run` text of the step named `name`, without its indentation."""
    at = job.index(f"      - name: {name}")
    run = next(i for i in range(at, len(job)) if job[i] == "        run: |")
    body = []
    for line in job[run + 1 :]:
        if line and not line.startswith("          "):
            break
        body.append(line.removeprefix("          "))
    return "\n".join(body).strip() + "\n"


@pytest.mark.parametrize(("succeeds_on", "attempts", "status"), [(1, 1, 0), (3, 3, 0), (4, 3, 17)])
def test_lab_pulls_gitea_before_the_demo(
    tmp_path: Path, succeeds_on: int, attempts: int, status: int
) -> None:
    import yaml  # type: ignore[import-untyped]  # Installed with yamllint.

    steps = yaml.safe_load(CI.read_text())["jobs"]["lab"]["steps"]
    names = [step.get("name") for step in steps]
    at = names.index("Pull the Gitea image")
    assert names[at - 1 : at + 2] == ["Docker socket group", "Pull the Gitea image", "Lab demo"]
    assert set(steps[at]) == set(steps[at + 1]) == {"name", "run"}
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/sh\necho "$*" >> calls\n'
        'read -r attempt < count\nattempt=$((attempt + 1))\necho "$attempt" > count\n'
        '[ "$attempt" -eq "$SUCCEEDS_ON" ] || exit 17\n'
    )
    docker.chmod(0o755)
    openssl = tmp_path / "openssl"
    openssl.write_text("#!/bin/sh\necho synthetic\n")
    openssl.chmod(0o755)
    (tmp_path / "count").write_text("0\n")
    result = subprocess.run(  # noqa: S603 - run the workflow step with only stand-ins on PATH
        ["/bin/bash", "-e", "-c", steps[at]["run"]],
        cwd=tmp_path,
        env={"PATH": str(tmp_path), "SUCCEEDS_ON": str(succeeds_on)},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == status, result.stdout
    command = "compose -f docker-compose.yml -f compose/docker-compose.lab.yml pull gitea"
    assert (tmp_path / "calls").read_text().splitlines() == [command] * attempts
    assert result.stdout.splitlines() == [
        "::stop-commands::synthetic",
        *(f"Gitea pull attempt {i} of 3" for i in range(1, attempts + 1)),
        *(["::synthetic::"] if status == 0 else []),
    ]


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["docs/testing/README.md"], False),
        (["docs/testing/README.md", "docs/diagrams/a.svg", "docs/adr/0001-x.md"], False),
        ([], True),
        (["README.md"], True),
        (["docs/testing/README.md", "src/runtime/cli.py"], True),
        # A file moved into docs/ is listed by both paths with --no-renames.
        (["docs/x.py", "scripts/x.py"], True),
        # git quotes a name with an unusual character.
        (['"docs/a\\tb.md"'], True),
        (["docsx/a.md"], True),
        (["docs"], True),
        (["tests/unit/notes.md"], True),
        ([".github/workflows/ci.yml"], True),
    ],
)
def test_only_paths_under_docs_skip_the_stack_jobs(
    ci_paths: ModuleType, paths: list[str], expected: bool
) -> None:
    assert ci_paths.code(paths) is expected


@pytest.mark.parametrize(
    ("stdin", "printed"),
    [
        ("docs/a.md\ndocs/b.md\n", "code=false\n"),
        ("docs/a.md\n\nsrc/x.py\n", "code=true\n"),
        ("", "code=true\n"),
        ("\n\n", "code=true\n"),
    ],
)
def test_the_script_prints_the_output_line(stdin: str, printed: str) -> None:
    done = subprocess.run(  # noqa: S603 - the repository's own script
        ["python3", "-I", str(ROOT / "scripts" / "ci_paths.py")],  # noqa: S607
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert done.stdout == printed


def git(repo: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 - fixed arguments
        [  # noqa: S607
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        timeout=30,
    )


def run_step(repo: Path, event: str, base: str = "main") -> str:
    """Run the `changes` step's own text in `repo` and return what it wrote for the job."""
    output = repo / "output.txt"
    output.write_text("")
    script = step_run(jobs()["changes"], "Paths outside the docs")
    subprocess.run(  # noqa: S603 - the workflow's own step
        ["bash", "-e", "-c", script],  # noqa: S607
        cwd=repo,
        env={"PATH": "/usr/bin:/bin", "EVENT": event, "BASE": base, "GITHUB_OUTPUT": str(output)},
        check=True,
        capture_output=True,
        timeout=30,
    )
    return output.read_text()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A checkout with the script and one commit of a file outside docs/."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "docs").mkdir()
    shutil.copyfile(ROOT / "scripts" / "ci_paths.py", tmp_path / "scripts" / "ci_paths.py")
    (tmp_path / "docs" / "a.md").write_text("one\n")
    (tmp_path / "scripts" / "tool.py").write_text("print('a')\nprint('b')\nprint('c')\n")
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def test_a_docs_change_skips_and_a_moved_file_does_not(repo: Path) -> None:
    (repo / "docs" / "a.md").write_text("two\n")
    git(repo, "commit", "-q", "-am", "docs")
    assert run_step(repo, "pull_request") == "code=false\n"
    # Moved into docs/ unchanged: git's rename detection alone would list only docs/tool.py.
    git(repo, "mv", "scripts/tool.py", "docs/tool.py")
    git(repo, "commit", "-q", "-m", "move")
    assert run_step(repo, "pull_request") == "code=true\n"


def test_a_push_and_a_diff_that_fails_run_everything(repo: Path) -> None:
    # One commit: HEAD^1 does not exist, git fails, and the script reads nothing.
    assert run_step(repo, "pull_request") == "code=true\n"
    (repo / "docs" / "a.md").write_text("two\n")
    git(repo, "commit", "-q", "-am", "docs")
    assert run_step(repo, "push") == "code=true\n"
    # Into another branch: its base can change later without a new run.
    assert run_step(repo, "pull_request", base="feature") == "code=true\n"
    assert run_step(repo, "pull_request", base="") == "code=true\n"
    assert run_step(repo, "pull_request") == "code=false\n"


def test_the_stack_jobs_are_gated_and_skip_only_on_an_explicit_false() -> None:
    found = jobs()
    gated = {name for name, lines in found.items() if all(line in lines for line in GATE)}
    assert gated == GATED
    assert set(found) == GATED | ALWAYS | {"integration-result", "claude-code-kills-result"}
    # The jobs that always run have no condition and wait for no job.
    for name in ALWAYS:
        assert not any(line.startswith(("    needs:", "    if:")) for line in found[name]), name
    changes = "\n".join(found["changes"])
    assert "      code: ${{ steps.paths.outputs.code }}" in changes
    assert "        id: paths" in changes
    assert "fetch-depth: 2" in changes


def test_the_required_checks_keep_their_names() -> None:
    names = {
        line.removeprefix("    name: ")
        for lines in jobs().values()
        for line in lines
        if line.startswith("    name: ")
    }
    assert names >= REQUIRED


def test_the_integration_runners_cover_each_test_once(tmp_path: Path) -> None:
    job = jobs()["integration"]
    assert job[job.index("    strategy:") : job.index("    env:")] == [
        "    strategy:",
        "      fail-fast: false",
        "      matrix:",
        "        part: [limits-and-forge, remaining]",
    ]
    assert "          PART: ${{ matrix.part }}" in job
    measured = job.index("      - name: The coding agent's measured limits")
    assert job[measured + 1] == "        if: always() && matrix.part == 'remaining'"
    assert not any("continue-on-error" in line for line in job)

    # Give the workflow's own command a small suite, including a new test file.
    suite = tmp_path / "tests/integration"
    suite.mkdir(parents=True)
    separate = ["test_claude_code_limits.py", "test_forge_tools.py"]
    others = ["test_claude_code_image.py", "test_new.py"]
    for name in separate + others:
        (suite / name).write_text("def test_case(): pass\n")
    script = step_run(job, "Integration tests")
    for part, files in [("limits-and-forge", separate), ("remaining", others)]:
        # Collect with the same pytest arguments, without syncing an environment.
        collect = """
uv() {
    test "$1 $2 $3 $4" = "run --frozen pytest -v"
    shift 4
    "$PYTHON" -I -m pytest -q --collect-only "$@"
}
"""
        done = subprocess.run(  # noqa: S603 - the workflow's own step on synthetic tests
            ["bash", "-e", "-c", collect + script],  # noqa: S607
            cwd=tmp_path,
            env={"PATH": "/usr/bin:/bin", "PART": part, "PYTHON": sys.executable},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert done.returncode == 0, done.stdout
        nodes = [line for line in done.stdout.splitlines() if line.startswith("tests/")]
        assert sorted(nodes) == [f"tests/integration/{name}::test_case" for name in files]


@pytest.mark.parametrize("field", ["RESULT", "LIMITS", "REMAINING"])
@pytest.mark.parametrize("result", ["success", "failure", "skipped", "cancelled", ""])
def test_integration_requires_both_runners_unless_only_docs_changed(
    field: str, result: str
) -> None:
    found = jobs()
    runners = found["integration"]
    assert "    outputs:" in runners
    assert "      limits: ${{ matrix.part == 'limits-and-forge' && job.status || '' }}" in runners
    assert "      remaining: ${{ matrix.part == 'remaining' && job.status || '' }}" in runners
    job = found["integration-result"]
    assert "    name: Integration tests" in job
    assert "    needs: [changes, integration]" in job
    assert "    if: ${{ always() && needs.changes.outputs.code != 'false' }}" in job
    assert "          RESULT: ${{ needs.integration.result }}" in job
    assert "          LIMITS: ${{ needs.integration.outputs.limits }}" in job
    assert "          REMAINING: ${{ needs.integration.outputs.remaining }}" in job
    assert not any(line.startswith("        if:") for line in job)
    assert not any("continue-on-error" in line for line in job)
    # Reject even a successful matrix result if a partial rerun leaves a runner missing.
    statuses = {"RESULT": "success", "LIMITS": "success", "REMAINING": "success"}
    statuses[field] = result
    done = subprocess.run(  # noqa: S603 - the workflow's result check
        ["bash", "-e", "-c", step_run(job, "Check both runners")],  # noqa: S607
        env={"PATH": "/usr/bin:/bin", **statuses},
        capture_output=True,
        timeout=10,
    )
    assert (done.returncode == 0) is (result == "success")


def test_the_kill_runners_split_the_cases_and_keep_their_own_logs(tmp_path: Path) -> None:
    job = jobs()["claude-code-kills"]
    assert job[job.index("    strategy:") : job.index("    env:")] == [
        "    strategy:",
        "      fail-fast: false",
        "      matrix:",
        "        part: [random, remaining]",
    ]
    assert "          PART: ${{ matrix.part }}" in job
    assert "          name: claude-code-kills-logs-${{ matrix.part }}" in job
    for name in ["Service logs", "Logs of the failed runs"]:
        assert job[job.index(f"      - name: {name}") + 1] == "        if: failure() || cancelled()"
    stop = job.index("      - name: Stop the stack")
    assert job[stop + 1 : stop + 3] == ["        if: always()", "        run: make clean"]
    assert "    timeout-minutes: 50" in job
    assert not any("continue-on-error" in line for line in job)
    # Keep the actual make target and pytest flags, with only synthetic tests to collect.
    shutil.copyfile(ROOT / "Makefile", tmp_path / "Makefile")
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers = cut: database cut\n")
    suite = tmp_path / "tests/claude_code_kills"
    suite.mkdir(parents=True)
    random = "test_a_build_killed_at_a_random_time_ends_with_its_workspace"
    assert f"def {random}(" in (ROOT / "tests/claude_code_kills/test_kills.py").read_text()
    (suite / "test_kills.py").write_text(
        f"import pytest\ndef {random}(): pass\ndef test_point(): pass\n"
        "@pytest.mark.cut\ndef test_cut(): pass\n"
    )
    (suite / "test_new.py").write_text("def test_new(): pass\n")
    uv = tmp_path / "uv"
    uv.write_text(
        '#!/bin/sh\nset -e\ntest "$1 $2 $3 $4 $5" = "run --frozen pytest -v -s"\n'
        'shift 5\nexec "$PYTHON" -I -m pytest -q --collect-only "$@"\n'
    )
    uv.chmod(0o700)
    for part, names in [("random", [random]), ("remaining", ["test_new", "test_point"])]:
        done = subprocess.run(  # noqa: S603 - collect the workflow's selection in isolation
            ["bash", "-e", "-c", step_run(job, "Kill runs")],  # noqa: S607
            cwd=tmp_path,
            env={
                "PATH": f"{tmp_path}:/usr/bin:/bin",
                "PART": part,
                "PYTHON": sys.executable,
                "DOCKER_GID": "0",
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert done.returncode == 0, done.stdout
        nodes = [
            line.split("::")[-1] for line in done.stdout.splitlines() if line.startswith("tests/")
        ]
        assert sorted(nodes) == names


@pytest.mark.parametrize("field", ["RESULT", "RANDOM_KILLS", "REMAINING"])
@pytest.mark.parametrize("result", ["success", "failure", "skipped", "cancelled", ""])
def test_kill_runs_require_both_runners(field: str, result: str) -> None:
    found = jobs()
    runners = found["claude-code-kills"]
    assert "    outputs:" in runners
    assert "      random: ${{ matrix.part == 'random' && job.status || '' }}" in runners
    assert "      remaining: ${{ matrix.part == 'remaining' && job.status || '' }}" in runners
    job = found["claude-code-kills-result"]
    assert "    name: Kill runs of claude_code jobs (fake provider)" in job
    assert "    needs: [changes, claude-code-kills]" in job
    assert "    if: ${{ always() && needs.changes.outputs.code != 'false' }}" in job
    assert "          RESULT: ${{ needs.claude-code-kills.result }}" in job
    assert "          RANDOM_KILLS: ${{ needs.claude-code-kills.outputs.random }}" in job
    assert "          REMAINING: ${{ needs.claude-code-kills.outputs.remaining }}" in job
    assert not any(line.startswith("        if:") or "continue-on-error" in line for line in job)
    statuses = {"RESULT": "success", "RANDOM_KILLS": "success", "REMAINING": "success"}
    statuses[field] = result
    done = subprocess.run(  # noqa: S603 - the workflow's result check
        ["bash", "-e", "-c", step_run(job, "Check both kill runners")],  # noqa: S607
        env={"PATH": "/usr/bin:/bin", **statuses},
        capture_output=True,
        timeout=10,
    )
    assert (done.returncode == 0) is (result == "success")


def test_the_pin_check_runs_every_week_and_by_hand_never_on_a_change() -> None:
    """A tag that moved is not the change's fault, so it must not block a merge."""
    lines = PINS.read_text().splitlines()
    triggers = lines[lines.index("on:") + 1 : lines.index("permissions:")]
    assert [line for line in triggers if line.strip() and not line.lstrip().startswith("#")] == [
        "  schedule:",
        '    - cron: "17 6 * * 1"',
        "  workflow_dispatch:",
    ]
    assert "          python3 -I scripts/image_pins.py" in lines


def test_the_pin_check_reads_the_repository_only_and_cannot_pass_a_failure() -> None:
    """One read-only `permissions` block, no stored token, a pinned action, no failure let by."""
    text = PINS.read_text()
    assert "\npermissions:\n  contents: read\n\njobs:\n" in text
    assert text.count("permissions:") == 1
    lines = text.splitlines()
    # The one action, the checkout, at a full commit, and its token not stored.
    [at] = [i for i, line in enumerate(lines) if re.match(r"\s*(- )?uses:", line)]
    assert re.fullmatch(r"      - uses: actions/checkout@[0-9a-f]{40}  # v[\d.]+", lines[at])
    assert [line.strip() for line in lines[at + 1 : at + 3]] == [
        "with:",
        "persist-credentials: false",
    ]
    assert "continue-on-error" not in text


def long_split() -> list[list[str]]:
    """The test names of each runner of the long job, as its matrix lists them."""
    lines = jobs()["long"]
    parts: list[list[str]] = []
    for i, line in enumerate(lines):
        if line == "            tests: >-":
            names = []
            for name in lines[i + 1 :]:
                if not name.startswith("              "):
                    break
                names.append(name.strip())
            parts.append(names)
    return parts


# The test that judges the uninterrupted job the others are compared with.
JUDGE = "test_a_job_longer_than_the_window_finishes_through_three_summaries"


def test_every_long_test_runs_once_and_each_runner_judges_its_reference() -> None:
    # One file: `make long` names tests of this file only.
    assert sorted(path.name for path in LONG_TESTS.parent.glob("test_*.py")) == [LONG_TESTS.name]
    tree = ast.parse(LONG_TESTS.read_text())
    functions = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
    ]
    tests = [node.name for node in functions]
    compared = {node.name for node in functions if "baseline" in {a.arg for a in node.args.args}}
    parts = long_split()
    listed = [name for part in parts for name in part]
    assert len(parts) == 3
    assert all(parts)
    assert len(tests) == 8
    assert set(listed) == set(tests)
    # Each runner builds its own reference, so each runner that compares with one judges it.
    assert JUDGE in compared
    for part in parts:
        assert len(part) == len(set(part))
        if set(part) & compared:
            assert JUDGE in part, part
    others = [name for name in listed if name != JUDGE]
    assert len(others) == len(set(others))
    assert "          LONG_TESTS: ${{ matrix.tests }}" in jobs()["long"]


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ({}, "tests/long"),
        (
            {"LONG_TESTS": "test_a test_b"},
            "tests/long/test_long_job.py::test_a tests/long/test_long_job.py::test_b",
        ),
    ],
)
def test_make_long_runs_the_whole_suite_unless_given_names(
    given: dict[str, str], expected: str
) -> None:
    done = subprocess.run(
        ["make", "-n", "--no-print-directory", "long"],  # noqa: S607
        cwd=ROOT,
        env={"PATH": "/usr/bin:/bin", "DOCKER_GID": "0", **given},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    pytest_lines = [line for line in done.stdout.splitlines() if "pytest" in line]
    assert pytest_lines == [f"uv run --frozen pytest -v -s {expected}"]
