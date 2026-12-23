"""Stored text that a CI log prints never reads as a workflow command (issue 211).

Two layers. Each printer escapes the workflow-command markers: `json_safe`
for a JSON line, `text_safe` for plain text. Each workflow step that prints
stored text stops workflow commands while it prints, with a token made in
the step.
"""

import hashlib
import importlib
import importlib.util
import io
import json
import logging
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from claude_code_delivery import settings as delivery
from runtime.logs import JsonFormatter, json_safe, text_safe

ROOT = Path(__file__).resolve().parents[2]

HOSTILE = (
    "first line\n::error::one\r  ::warning::two\r\n\t::notice::three"
    " and ##[error]four\u2028::group::five"
)
# The markers whole and in parts, line breaks, and whitespace the runner trims.
PARTS = ["::", "##[", "#", "[", ":", "a", " ", "\t", "\n", "\r", "\v", "\x1c", "\x85", "\xa0"]
MARKED = st.one_of(
    st.lists(st.sampled_from([*PARTS, "\u2028", "\\"]), max_size=12).map("".join),
    st.text(),
)


def commands(output: str) -> list[str]:
    """The lines of `output` that hold a workflow-command marker.

    Lines end at CR, LF or CR LF. `##[` counts anywhere in a line, `::`
    after the leading whitespace. Python's whitespace includes every
    character .NET trims.
    """
    return [
        line
        for line in re.split(r"\r\n|\r|\n", output)
        if "##[" in line or line.lstrip().startswith("::")
    ]


def test_the_check_finds_every_marker_of_the_hostile_text() -> None:
    assert commands(HOSTILE) == [
        "::error::one",
        "  ::warning::two",
        "\t::notice::three and ##[error]four\u2028::group::five",
    ]


# The helpers


@example({HOSTILE: HOSTILE})
@given(st.dictionaries(MARKED, MARKED, max_size=4))
def test_a_json_line_keeps_its_value_and_holds_no_marker(value: dict[str, str]) -> None:
    line = json_safe(json.dumps(value))
    assert commands(line) == []
    assert json.loads(line) == value


@example(HOSTILE)
@given(MARKED)
def test_plain_text_holds_no_marker_and_keeps_its_line_breaks(text: str) -> None:
    escaped = text_safe(text)
    assert commands(escaped) == []
    assert re.findall(r"\r\n|\r|\n", escaped) == re.findall(r"\r\n|\r|\n", text)


def test_plain_text_without_a_marker_is_left_as_it_is() -> None:
    text = "ok: tests/kills/test_kill_runs.py::test_x: failed, expected failed on 'a :: b'"
    assert text_safe(text) == text
    assert text_safe("  ::x") == "  \\u003a:x"
    assert text_safe("a ##[b") == "a #\\u0023[b"


# The worker's JSON log


def test_a_log_line_holds_no_marker_and_decodes_to_the_same_text() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    log = logging.getLogger("test.workflow_commands")
    log.handlers[:] = [handler]
    log.propagate = False
    log.setLevel(logging.INFO)
    try:
        raise ValueError(HOSTILE)
    except ValueError:
        log.exception(HOSTILE, extra={"error": HOSTILE})

    output = stream.getvalue()
    assert commands(output) == []
    (line,) = output.splitlines()
    entry = json.loads(line)
    assert entry["message"] == entry["error"] == HOSTILE
    assert HOSTILE in entry["exception"]


# scripts/switched_off.py


def load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered before it runs: the dataclasses in it look their module up.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


switched_off = load("switched_off_printer", ROOT / "scripts" / "switched_off.py")
KEYED = "thinking-signature-changed"
HEAD = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize(
    ("rehearsal", "changes"),
    [
        # A run on the Claude API prints each failed job's error.
        (False, {"errors_of_failed_jobs": [HOSTILE]}),
        # A rehearsal prints why the record is void.
        (True, {"verdict": "void", "void": HOSTILE}),
    ],
)
def test_a_switched_off_run_prints_no_marker_of_its_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rehearsal: bool,
    changes: dict[str, Any],
) -> None:
    entry = switched_off.ENTRIES[KEYED]
    for edit in entry.edits:
        (tmp_path / edit.path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / edit.path).write_text((ROOT / edit.path).read_text())
    record = {
        "test": entry.record.test,
        "commit": HEAD[:7] + " (uncommitted changes)",
        "provider": "fake provider" if rehearsal else "Claude API",
        "model": "ci-triage-slow" if rehearsal else entry.model,
        "runs": entry.runs,
        **dict.fromkeys(switched_off.JUDGED, 0),
        "verdict": "failed",
        **changes,
    }

    def pytest_run(args: list[str], **more: Any) -> int:
        # The run's own record, left where the kill runs leave theirs.
        directory = tmp_path / ".kills" / "2026-11-24T000000Z"
        directory.mkdir(parents=True)
        (directory / "results.jsonl").write_text(json.dumps(record) + "\n")
        return 1

    monkeypatch.setattr(switched_off, "ROOT", tmp_path)
    monkeypatch.setattr(switched_off, "_git", lambda *args: "" if args[0] == "status" else HEAD)
    monkeypatch.setattr(switched_off, "_sh", lambda *args, env: None)
    monkeypatch.setattr(switched_off, "run_tests", pytest_run)
    monkeypatch.delenv("CLAUDE_API_KEY", raising=False)
    if rehearsal:
        monkeypatch.delenv("SWITCHED_OFF_PROVIDER", raising=False)
    else:
        monkeypatch.setenv("SWITCHED_OFF_PROVIDER", "claude")
        monkeypatch.setattr(switched_off, "unfinished_jobs", lambda env: 0)

    assert switched_off.run(KEYED, rehearsal=rehearsal) == 1
    out = capsys.readouterr().out
    assert commands(out) == []
    # The record's text is printed, escaped.
    assert "#\\u0023[error]four" in out


# The chaos and kill runs' results, and the lab demo


def test_a_chaos_result_line_holds_no_marker(
    chaos: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(chaos, "CHAOS_DIR", tmp_path)
    chaos._pending.append({"test": "a test", "error": HOSTILE})
    chaos._write_results("void", void=HOSTILE)
    file = (tmp_path / "results.jsonl").read_text()
    printed = capsys.readouterr().out
    assert commands(file) == commands(printed) == []
    assert json.loads(file)["error"] == json.loads(file)["void"] == HOSTILE
    assert printed.strip() == f"RESULT {file.strip()}"


def test_a_chaos_runs_problem_and_lease_lines_hold_no_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "tests"))
    conftest = importlib.import_module("chaos.conftest")
    random_kills = importlib.import_module("chaos.test_kills")
    run = conftest.Run({"status": "failed", "error": HOSTILE}, [], [], {}, note=HOSTILE)
    problems = random_kills.verdict(run, [])
    entry = {"job_id": "a job", "message": "lease lost", "time": HOSTILE, "exception": HOSTILE}
    lease = conftest.lease_trouble(json.dumps(entry), "a job")
    assert len(problems) == len(lease) == 1
    assert commands("\n".join(problems + lease)) == []
    assert "#\\u0023[error]four" in problems[0]


@pytest.fixture
def kills(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The kill runs' conftest, imported as pytest imports it. Nothing in it starts the stack."""
    monkeypatch.syspath_prepend(str(ROOT / "tests"))
    return importlib.import_module("kills.conftest")


def test_a_kill_run_result_line_holds_no_marker(
    kills: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kills._pending.append({"test": "a test", "errors_of_failed_jobs": [HOSTILE]})
    kills._write_results(tmp_path, "void", void=HOSTILE)
    file = (tmp_path / "results.jsonl").read_text()
    printed = capsys.readouterr().out
    assert commands(file) == commands(printed) == []
    assert json.loads(file)["errors_of_failed_jobs"] == [HOSTILE]
    assert printed.strip() == f"RESULT {file.strip()}"


def test_a_kill_runs_problem_lines_hold_no_marker(
    kills: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    rules = importlib.import_module("kills.rules")
    job = {
        "id": "a job",
        "status": "failed",
        "error": HOSTILE,
        "takeovers": 0,
        "lease_epoch": 1,
        "tokens_used": 10,
        "token_budget": rules.TOKEN_BUDGET,
    }
    run = rules.Run(job, [], {}, note=HOSTILE)
    found = rules.problems(run)
    assert commands("\n".join(found))
    kills.show(f"  0 FAIL {run.summary()}")
    kills.show("\n".join(found))
    out = capsys.readouterr().out
    assert commands(out) == []
    assert "#\\u0023[error]four" in out


def test_a_kill_runs_failure_message_and_list_hold_no_marker(kills: ModuleType) -> None:
    """pytest prints the message of `assert not failures` and the list itself."""
    rules = importlib.import_module("kills.rules")
    job = {
        "id": "a job",
        "status": "failed",
        "error": HOSTILE,
        "takeovers": 0,
        "lease_epoch": 1,
        "tokens_used": 10,
        "token_budget": rules.TOKEN_BUDGET,
    }
    run = rules.Run(job, [], {}, note=HOSTILE)
    failures = [kills.failure("run 0", p, run) for p in rules.problems(run)]
    assert failures
    assert commands("\n".join(failures)) == commands(repr(failures)) == []


@pytest.fixture
def long_job(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The long-job suite's conftest, imported as pytest imports it. It starts no stack."""
    monkeypatch.syspath_prepend(str(ROOT / "tests"))
    return importlib.import_module("long.conftest")


def test_a_long_job_result_line_and_failure_line_hold_no_marker(
    long_job: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reason of a question is stored text, and it is in a failure line."""
    stack = long_job.Stack(tmp_path)
    run = long_job.Running("a run", datetime.now(UTC), 0.0, 0.0)
    run.counts = {"jobs": 1, "status": HOSTILE}
    stack.write(run, "void", HOSTILE)
    stack.hang_up()
    file = (tmp_path / "results.jsonl").read_text()
    printed = capsys.readouterr().out
    assert commands(file) == commands(printed) == []
    assert (json.loads(file)["status"], json.loads(file)["void"]) == (HOSTILE, HOSTILE)
    assert printed.strip() == f"RESULT {file.strip()}"

    line = long_job.failure("the job asked a person a question", f"question 3: {HOSTILE}")
    # `show` gets stored text as it is, not a line that is escaped already.
    long_job.show(f"question 3: {HOSTILE}")
    out = capsys.readouterr().out
    assert "#\\u0023[error]four" in out
    # pytest prints the message of `assert not failures` and the list itself.
    assert commands(line) == commands(repr([line])) == commands(out) == []
    assert "#\\u0023[error]four" in line


def test_the_contract_report_holds_no_marker(tmp_path: Path) -> None:
    contract = load("contract_printer", ROOT / "tests" / "contract" / "test_messages_contract.py")
    usage = {"input_tokens": 1, "output_tokens": 1}
    fake = [
        {"content": [{"type": "text", "text": "ok"}], "usage": usage, "stop_reason": "end_turn"}
    ]
    real = [
        {
            "content": [{"type": "text", "text": HOSTILE}],
            "usage": usage,
            "stop_reason": HOSTILE,
        }
    ]
    contract.write_report(tmp_path / "report", fake, real)
    written = {path.name: path.read_text() for path in (tmp_path / "report").iterdir()}
    assert sorted(written) == ["api-only.txt", "api.json", "fake.json"]
    assert [name for name, text in written.items() if commands(text)] == []
    assert json.loads(written["api.json"]) == real
    assert json.loads(written["fake.json"]) == fake
    assert "#\\u0023[error]four" in written["api-only.txt"]


def test_the_lab_demo_prints_no_marker(capsys: pytest.CaptureFixture[str]) -> None:
    lab = load("lab_conftest_printer", ROOT / "tests" / "lab" / "conftest.py")
    lab.say(HOSTILE)
    lab.show(f"\nLab worker logs:\n{HOSTILE}")
    out = capsys.readouterr().out
    assert commands(out) == []
    assert out.count("#\\u0023[error]four") == 2


# The workflows

WORKFLOWS = sorted(
    path
    for pattern in ("*.yml", "*.yaml")
    for path in (ROOT / ".github" / "workflows").glob(pattern)
)
# The make targets that run tests, start the stack or print its logs. A
# test below keeps the list equal to the Makefile's.
TARGETS = (
    "all",
    "up",
    "up-claude",
    "logs",
    "test",
    "integration",
    "escape",
    "chaos",
    "chaos-cut",
    "notify-timing",
    "switched-off",
    "switched-off-rehearsal",
    "lab",
    "kills",
    "kills-claude",
    "long-up",
    "long",
    "long-job",
    "long-job-claude",
    "claude-code-check",
    "claude-code-check-claude",
    "claude-code-delivery",
    "claude-code-delivery-claude",
    "claude-code-alone",
    "claude-code-alone-claude",
    "claude-code-kills",
    "claude-code-cut",
)
# What runs tests or the stack, or prints stored text: pytest, one of the
# targets, a container's logs, or a record file.
PRINTS = re.compile(
    r"\bpytest\b"
    rf"|\bmake ({'|'.join(map(re.escape, TARGETS))})(?![\w-])"
    r"|\bdocker\b.*\blogs\b"
    r"|\.(chaos|kills|long|long-job|notify-timing|contract|claude-code-delivery|claude-code-alone)/"
)
# The steps with a `run` that print nothing from the stack or the tests:
# lint of the repository's own files, setup, checks of inputs, and stops.
# Each name maps to its parsed scripts. A final empty string pins the trailing LF.
# A changed script is no longer quiet: it is wrapped, or reviewed into this
# list again. The pin is by name, so a quiet script moved to a job that holds
# a secret stays quiet. It covers a step's `run` text only: the reader does
# not record `env:`, `shell:`, `working-directory:` or `if:`, and the guard
# does not read them. No step in the workflows sets `shell:` today.
QUIET: dict[str, tuple[tuple[str, ...], ...]] = {
    "Sync the environment": (("uv sync --locked",),),
    "ruff check": (("uv run --frozen ruff check .",),),
    "ruff format": (("uv run --frozen ruff format --check .",),),
    "mypy": (("uv run --frozen mypy",),),
    "yamllint": (("uv run --frozen yamllint --strict .",),),
    "JSON syntax": (
        ("git ls-files -z '*.json' | xargs -0 uv run --frozen python scripts/lint_json.py",),
    ),
    "SVG syntax": (
        ("git ls-files -z '*.svg' | xargs -0 uv run --frozen python scripts/lint_svg.py",),
    ),
    "Perl syntax": (
        ("git ls-files -z 'skills/*.pl' | xargs -0 uv run --frozen python scripts/lint_perl.py",),
    ),
    "Docs limits": (
        ("git ls-files -z '*.md' | xargs -0 uv run --frozen python scripts/lint_docs.py",),
    ),
    "actionlint": (
        (
            'archive="actionlint_${ACTIONLINT_VERSION}_linux_amd64.tar.gz"',
            'curl -fsSL -o "$RUNNER_TEMP/$archive" \\',
            (
                '  "https://github.com/rhysd/actionlint/releases/download/'
                'v${ACTIONLINT_VERSION}/$archive"'
            ),
            'echo "$ACTIONLINT_SHA256  $RUNNER_TEMP/$archive" | sha256sum --check --strict',
            'tar -xzf "$RUNNER_TEMP/$archive" -C "$RUNNER_TEMP" actionlint',
            '"$RUNNER_TEMP/actionlint" -color',
            "",
        ),
    ),
    "hadolint": (
        (
            'curl -fsSL -o "$RUNNER_TEMP/hadolint" \\',
            (
                '  "https://github.com/hadolint/hadolint/releases/download/'
                'v${HADOLINT_VERSION}/hadolint-linux-x86_64"'
            ),
            'echo "$HADOLINT_SHA256  $RUNNER_TEMP/hadolint" | sha256sum --check --strict',
            'chmod +x "$RUNNER_TEMP/hadolint"',
            (
                '"$RUNNER_TEMP/hadolint" Dockerfile images/sandbox/Dockerfile'
                " images/guard/Dockerfile \\"
            ),
            "  images/claude-code/Dockerfile tests/claude_stub/Dockerfile",
            "",
        ),
    ),
    "checkmake": (
        (
            'curl -fsSL -o "$RUNNER_TEMP/checkmake" \\',
            (
                '  "https://github.com/checkmake/checkmake/releases/download/'
                'v${CHECKMAKE_VERSION}/checkmake-v${CHECKMAKE_VERSION}.linux.amd64"'
            ),
            'echo "$CHECKMAKE_SHA256  $RUNNER_TEMP/checkmake" | sha256sum --check --strict',
            'chmod +x "$RUNNER_TEMP/checkmake"',
            '"$RUNNER_TEMP/checkmake" Makefile',
            "",
        ),
    ),
    "Measurement directory": (
        ('echo "CLAUDE_CODE_MEASURE_DIR=$RUNNER_TEMP/claude-code" >> "$GITHUB_ENV"',),
    ),
    "Docker socket group": (
        ('echo "DOCKER_GID=$(stat -c %g /var/run/docker.sock)" >> "$GITHUB_ENV"',),
    ),
    "Core dumps to a file": (("sudo sysctl -q -w kernel.core_pattern=core",),),
    "Paths outside the docs": (
        (
            'if [ "$EVENT" = pull_request ] && [ "$BASE" = main ]; then',
            "  git diff --name-only --no-renames HEAD^1 HEAD \\",
            '    | python3 -I scripts/ci_paths.py >> "$GITHUB_OUTPUT"',
            "else",
            '  echo "code=true" >> "$GITHUB_OUTPUT"',
            "fi",
            "",
        ),
    ),
    "Validate the compose files": (
        (
            "docker compose config --quiet",
            "CLAUDE_API_KEY=not-a-real-key docker compose \\",
            "  -f docker-compose.yml -f compose/docker-compose.claude.yml config --quiet",
            "docker compose -f docker-compose.yml"
            " -f compose/docker-compose.chaos.yml config --quiet",
            "docker compose -f docker-compose.yml -f compose/docker-compose.lab.yml config --quiet",
            "docker compose -f docker-compose.yml"
            " -f compose/docker-compose.kills.yml config --quiet",
            "docker compose -f docker-compose.yml"
            " -f compose/docker-compose.long.yml config --quiet",
            "CLAUDE_API_KEY=not-a-real-key docker compose \\",
            "  -f docker-compose.yml -f compose/docker-compose.kills.yml \\",
            "  -f compose/docker-compose.claude.yml config --quiet",
            "CLAUDE_API_KEY=not-a-real-key docker compose \\",
            "  -f docker-compose.yml -f compose/docker-compose.long.yml \\",
            "  -f compose/docker-compose.claude.yml config --quiet",
            "export CLAUDE_CODE_WORKER_DATABASE=check CLAUDE_CODE_WORKER_VOLUME=check",
            "export CLAUDE_CODE_TEST_IMAGE=check CLAUDE_CODE_SKILLS_VOLUME=check",
            "docker compose -f tests/integration/compose.claude-code-worker.yml config --quiet",
            "CLAUDE_API_KEY=not-a-real-key docker compose \\",
            "  -f tests/integration/compose.claude-code-worker.yml \\",
            "  -f tests/claude_code_keyed/compose.claude.yml config --quiet",
            "CLAUDE_API_KEY=check docker compose \\",
            "  -f tests/integration/compose.claude-code-worker.yml \\",
            "  -f tests/claude_code_delivery/compose.delivery.yml config --quiet",
            "export ALONE_PROVIDER_URL=check ALONE_MODEL=check ALONE_HOLD_TOOL='' ALONE_JOB=check",
            "export ALONE_LEFT_USD=check ALONE_RATES=check",
            "export DELIVERY_FORGE_URL=check DELIVERY_FORGE_REPO=check DELIVERY_FORGE_TOKEN=check",
            "CLAUDE_API_KEY=check ALONE_WORKSPACES=check ALONE_SCENARIOS='' docker compose \\",
            "  -f tests/claude_code_alone/compose.alone.yml config --quiet",
            "",
        ),
    ),
    "Call the API from the host": (
        ("curl --fail --silent --show-error --max-time 5 http://127.0.0.1:8000/healthz",),
    ),
    "Gitea is stopped after the demo": (
        (
            "running=$(docker compose -f docker-compose.yml -f compose/docker-compose.lab.yml \\",
            "  ps --status running --quiet gitea)",
            'test -z "$running"',
            "worker=$(docker compose ps --quiet worker)",
            'test "$(printf \'%s\' "$worker" | grep -c .)" -eq 1',
            "docker exec \"$worker\" printenv TRACKER_URL | grep -qx 'http://fake-tracker:8000'",
            'docker exec "$worker" printenv NOTIFY_URL \\',
            "  | grep -qx 'http://fake-receiver:8000/notifications'",
            "",
        ),
    ),
    "Stop the stack": (("make clean",),),
    "Refuse the contract test": (
        (
            (
                'echo "The contract test compares the fake with the Claude API:'
                ' pick provider claude." >&2'
            ),
            "exit 1",
            "",
        ),
    ),
    "Refuse a switched-off run off main": (
        ('echo "A switched-off run starts from main only." >&2', "exit 1", ""),
    ),
    "Refuse a long-job run off main": (
        ('echo "A long-job run on the Claude API starts from main only." >&2', "exit 1", ""),
    ),
    "Refuse a claude-code run off main": (
        ('echo "A claude-code run on the Claude API starts from main only." >&2', "exit 1", ""),
    ),
    "Check the model of the claude-code suite": (
        (
            'case "$MODEL" in',
            "  claude-haiku-5-5|claude-sonnet-5-5) ;;",
            '  *) echo "Not a model of the claude-code check." >&2; exit 1;;',
            "esac",
            "",
        ),
    ),
    "Check the delivery run": (
        (
            'case "$CLAUDE_CODE_DELIVERY_TASK $MODEL" in',
            '  "markdown-haiku claude-haiku-5-5") ;;',
            '  "markdown-haiku "*) echo "This task takes claude-haiku-5-5 only." >&2; exit 1;;',
            '  *" claude-sonnet-5-6") ;;',
            '  *) echo "This task takes claude-sonnet-5-6 only." >&2; exit 1;;',
            "esac",
            'case "$GITHUB_RUN_ATTEMPT" in',
            "  1) ;;",
            '  *) echo "A second attempt would submit again. Start a new run." >&2; exit 1;;',
            "esac",
            "",
        ),
    ),
    "Check the run without the runtime": (
        (
            '[ -n "$CLAUDE_CODE_ALONE_TWINS" ] || { echo "Name the twins." >&2; exit 1; }',
            "for twin in $CLAUDE_CODE_ALONE_TWINS; do",
            '  case "$twin $MODEL" in',
            '    "markdown-haiku claude-haiku-5-5") ;;',
            '    "markdown-haiku "*) echo "This twin takes claude-haiku-5-5 only." >&2; exit 1;;',
            '    *" claude-sonnet-5-6") ;;',
            '    *) echo "These twins take claude-sonnet-5-6 only." >&2; exit 1;;',
            "  esac",
            "done",
            'case "$GITHUB_RUN_ATTEMPT" in',
            "  1) ;;",
            '  *) echo "A second attempt would pay again. Start a new run." >&2; exit 1;;',
            "esac",
            "",
        ),
    ),
    "Check the model name": (
        (
            'case "$MODEL" in claude-?*) ;; *) echo "Not a model id." >&2; exit 1;; esac',
            'case "$MODEL" in *[!a-z0-9.-]*) echo "Not a model id." >&2; exit 1;; esac',
            "",
        ),
        (
            'case "$MODEL" in',
            "  claude-haiku-5-5|claude-sonnet-5-5) ;;",
            '  *) echo "Not a model of the harness." >&2; exit 1;;',
            "esac",
            "",
        ),
    ),
    "Check the numbers": (
        (
            'for value in "$LONG_JOB_TOKEN_BUDGET" "$LONG_JOB_JOBS"; do',
            '  case "$value" in *[!0-9]*) echo "Not digits." >&2; exit 1;; esac',
            "done",
            "",
        ),
    ),
    "Check the entry against the provider": (
        ('uv run --frozen python scripts/switched_off.py dispatch "$SWITCHED_OFF" fake',),
    ),
    "Check the entry against the provider and the model": (
        (
            (
                "uv run --frozen python scripts/switched_off.py dispatch"
                ' "$SWITCHED_OFF" claude "$MODEL"'
            ),
            "",
        ),
        (
            (
                "uv run --frozen python scripts/switched_off.py dispatch"
                " long-notices-dropped claude \\"
            ),
            '  "$MODEL" long-job',
            "",
        ),
    ),
    "Names": (
        (
            "names=$(uv run --frozen python scripts/switched_off.py names fake)",
            'echo "names=$names" >> "$GITHUB_OUTPUT"',
            "",
        ),
    ),
    "Commit": (("git rev-parse HEAD",),),
}
# The make targets a quiet step runs, each with its prerequisites and recipe
# as the Makefile has them. `QUIET` pins the step's own line; this pins what
# that line runs. A target whose rule changed in any way is no longer quiet:
# the step is wrapped, or the rule is reviewed into this list again.
QUIET_TARGETS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "clean": (
        (),
        (
            "docker compose -f docker-compose.yml"
            " -f compose/docker-compose.lab.yml"
            " down --volumes --remove-orphans",
        ),
    ),
}
STOP = ["exec 2>&1", "token=$(openssl rand -hex 16)", 'echo "::stop-commands::$token"']
RESUME = 'echo "::$token::"'


@dataclass
class Step:
    job: str
    name: str = ""
    uses: str = ""
    run: list[str] | None = None
    given: dict[str, str] = field(default_factory=dict)


def steps_of(text: str) -> list[Step]:
    """Read each step and account for every run and uses key in the YAML tree."""
    import yaml  # type: ignore[import-untyped]  # Installed with yamllint.

    counts: Counter[str] = Counter()

    def read(node: Any) -> Any:
        if isinstance(node, yaml.ScalarNode):
            return node.value
        if isinstance(node, yaml.SequenceNode):
            return [read(item) for item in node.value]
        assert isinstance(node, yaml.MappingNode), "expected a mapping"
        mapping: dict[str, Any] = {}
        for key, value in node.value:
            assert isinstance(key, yaml.ScalarNode), "expected a scalar key"
            name = key.value
            assert name != "<<", "unsupported YAML merge"
            assert name not in mapping, f"duplicate YAML key {name!r}"
            counts[name] += 1
            mapping[name] = read(value)
        return mapping

    unsupported = (yaml.AliasToken, yaml.AnchorToken, yaml.TagToken)
    assert not any(isinstance(token, unsupported) for token in yaml.scan(text)), (
        "unsupported YAML alias, anchor or tag"
    )
    workflow = read(yaml.compose(text, Loader=yaml.BaseLoader))
    assert isinstance(workflow, dict)
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict) and jobs, "expected workflow jobs"
    found = []
    for job, definition in jobs.items():
        assert isinstance(definition, dict)
        steps = definition.get("steps")
        assert isinstance(steps, list) and steps, f"expected steps for {job!r}"
        for item in steps:
            assert isinstance(item, dict) and (("run" in item) != ("uses" in item)), (
                "expected one run or uses per step"
            )
            name, uses, run = item.get("name", ""), item.get("uses", ""), item.get("run")
            assert isinstance(name, str) and isinstance(uses, str)
            if "run" in item:
                assert isinstance(run, str) and run.strip(), "expected a shell script"
            else:
                assert uses.strip(), "expected an action"
            given = item.get("with", {})
            assert isinstance(given, dict) and all(isinstance(v, str) for v in given.values())
            found.append(Step(job, name, uses, None if run is None else run.split("\n"), given))
    assert sum(step.run is not None for step in found) == counts["run"], "unaccounted run key"
    assert sum(bool(step.uses) for step in found) == counts["uses"], "unaccounted uses key"
    return found


def every_step() -> list[tuple[str, Step]]:
    found = [(path.name, step) for path in WORKFLOWS for step in steps_of(path.read_text())]
    assert len(found) > 100, "the workflows were not read"
    return found


def unwrapped(steps: list[tuple[str, Step]]) -> list[tuple[str, str, str]]:
    """The steps with a `run` that are neither quiet nor wrapped, and quiet ones that print."""
    wrong = []
    for file, step in steps:
        if step.run is None:
            continue
        if step.name in QUIET:
            pinned = tuple(step.run) in QUIET[step.name]
            ok = pinned and not any(PRINTS.search(line) for line in step.run)
        else:
            ok = (
                step.run[:3] == STOP
                and (step.run[-2:] == [RESUME, ""] or step.run[-1:] == [RESUME])
                and sum("token" in line for line in step.run) == 3
            )
        if not ok:
            wrong.append((file, step.job, step.name))
    return wrong


# A variable assignment, and a rule: its targets, then what follows the colon.
ASSIGNMENT = re.compile(r"^(?:(?:override|export|private)\s+)*[^\s:#=]+\s*(?:\?|:{1,3}|\+|!)?=")
RULE = re.compile(r"^([^\s:#=][^:#=]*?)\s*:(.*)$")
CONDITIONAL = re.compile(r"^\s*(ifdef|ifndef|ifeq|ifneq|else|endif)(\s|$)")


def makefile_rules(text: str) -> dict[str, list[tuple[tuple[str, ...], tuple[str, ...]]]]:
    """Each target's rules in the order they come: prerequisites, then recipe lines.

    A target named in two rules, alone or beside others, gets two entries. A
    second colon or a target-specific variable stays in the prerequisites. make
    goes on with a recipe past a conditional, so the conditional's lines are
    kept in it. A recipe line outside a rule is refused.
    """
    found: list[tuple[list[str], tuple[str, ...], list[str]]] = []
    recipe: list[str] | None = None
    for line in text.replace("\\\n", " ").splitlines():
        if line.startswith("\t"):
            assert recipe is not None, f"a recipe line outside a rule: {line!r}"
            recipe.append(line[1:])
        elif not line.strip() or line.lstrip().startswith("#"):
            continue
        elif CONDITIONAL.match(line):
            if recipe is not None:
                recipe.append(line.strip())
        elif (rule := RULE.match(line)) and not ASSIGNMENT.match(line):
            recipe = []
            found.append((rule[1].split(), tuple(rule[2].split()), recipe))
        else:
            recipe = None
    rules: dict[str, list[tuple[tuple[str, ...], tuple[str, ...]]]] = {}
    for targets, needs, lines in found:
        for target in targets:
            rules.setdefault(target, []).append((needs, tuple(lines)))
    return rules


def unpinned_targets(
    steps: list[tuple[str, Step]], makefile: str
) -> list[tuple[str, str, str, str]]:
    """The make calls of quiet steps that run a rule other than the pinned one.

    A call is `make TARGET` alone on its line. Anything else that names make,
    and any target whose rule or prerequisites differ from the pin, is listed.
    """
    rules = makefile_rules(makefile)
    wrong = []
    for file, step in steps:
        if step.run is None or step.name not in QUIET:
            continue
        for line in step.run:
            if not re.search(r"\bmake\b", line):
                continue
            call = re.fullmatch(r"make ([a-z][\w-]*)", line)
            todo, seen = [call[1] if call else line], set()
            while todo:
                target = todo.pop()
                seen.add(target)
                pin = QUIET_TARGETS.get(target)
                if pin is None or rules.get(target) != [pin]:
                    wrong.append((file, step.job, step.name, target))
                    continue
                todo += [needed for needed in pin[0] if needed not in seen]
    return wrong


def test_every_step_with_a_run_stops_workflow_commands_unless_it_prints_nothing_stored() -> None:
    steps = every_step()
    assert unwrapped(steps) == []
    assert unpinned_targets(steps, (ROOT / "Makefile").read_text()) == []
    # Every quiet name is a step's: the list holds nothing stale.
    named = {step.name for _, step in steps if step.run is not None}
    assert QUIET.keys() - named == set()
    wrapped = {
        (file, step.job, step.name) for file, step in steps if step.run and step.run[:3] == STOP
    }
    assert ("ci.yml", "integration", "Integration tests") in wrapped
    assert ("ci.yml", "integration-result", "Check both runners") in wrapped
    assert ("manual-runs.yml", "claude", "Contract test") in wrapped
    # It prints the run's refusals, so it is wrapped like any step that prints.
    assert ("manual-runs.yml", "long-job", "Check the run") in wrapped
    # It prints a registry's error text.
    assert ("image-pins.yml", "pins", "Compare the pins with their tags") in wrapped
    # It prints numbers a test wrote.
    assert ("ci.yml", "integration", "The coding agent's measured limits") in wrapped
    # It prints a package mirror's text.
    assert ("ci.yml", "integration", "Build the coding agent's image") in wrapped
    assert ("manual-runs.yml", "fake", "Build the coding agent's image") in wrapped
    assert ("manual-runs.yml", "claude", "Build the coding agent's image") in wrapped
    assert ("manual-runs.yml", "claude", "Check of a claude_code job on the Claude API") in wrapped
    assert ("ci.yml", "claude-code-kills", "Kill runs") in wrapped
    assert ("ci.yml", "claude-code-kills-result", "Check both kill runners") in wrapped
    assert ("ci.yml", "lab", "Pull the Gitea image") in wrapped
    for job in ("fake", "claude"):
        assert ("manual-runs.yml", job, "Delivery run on the fake provider") in wrapped
        assert ("manual-runs.yml", job, "Run without the runtime on the fake provider") in wrapped
    assert ("manual-runs.yml", "claude", "Delivery run on the Claude API") in wrapped
    assert ("manual-runs.yml", "claude", "Run without the runtime on the Claude API") in wrapped
    assert len(wrapped) == 61


def test_every_pinned_quiet_script_is_a_steps_script() -> None:
    """The list holds no script that no step of that name runs."""
    ran = {(step.name, tuple(step.run)) for _, step in every_step() if step.run is not None}
    pinned = {(name, script) for name, scripts in QUIET.items() for script in scripts}
    assert pinned - ran == set()


def one_step(file: str, job: str, name: str) -> Step:
    (step,) = [s for f, s in every_step() if (f, s.job, s.name) == (file, job, name)]
    return step


def test_a_quiet_step_with_a_call_to_a_job_route_added_is_no_longer_quiet() -> None:
    step = one_step("ci.yml", "stack", "Call the API from the host")
    assert step.run is not None
    added = Step(step.job, step.name, run=[*step.run, "curl --silent http://127.0.0.1:8000/jobs/x"])
    assert unwrapped([("ci.yml", step)]) == []
    assert unwrapped([("ci.yml", added)]) == [("ci.yml", "stack", "Call the API from the host")]


def test_a_quiet_step_whose_script_changed_by_one_character_is_no_longer_quiet() -> None:
    step = one_step("manual-runs.yml", "claude", "Commit")
    assert step.run == ["git rev-parse HEAD"]
    changed = Step(step.job, step.name, run=["git rev-parse HEAD~"])
    assert unwrapped([("manual-runs.yml", step)]) == []
    assert unwrapped([("manual-runs.yml", changed)]) == [("manual-runs.yml", "claude", "Commit")]


@pytest.mark.parametrize(
    "line", ["uv run --frozen pytest -v tests/x", "make chaos", "cat .claude-code-delivery/log"]
)
def test_a_pinned_quiet_script_that_runs_tests_is_still_not_quiet(
    monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    """A reviewed script still may not run pytest or a listed target."""
    step = one_step("manual-runs.yml", "claude", "Commit")
    assert step.run is not None
    tests = Step(step.job, step.name, run=[*step.run, line])
    assert tests.run is not None
    monkeypatch.setitem(QUIET, step.name, (*QUIET[step.name], tuple(tests.run)))
    assert unwrapped([("manual-runs.yml", tests)]) == [("manual-runs.yml", "claude", "Commit")]


CLEAN = (
    "clean:\n"
    "\tdocker compose -f docker-compose.yml -f compose/docker-compose.lab.yml"
    " down --volumes --remove-orphans\n"
)


def stops() -> list[tuple[str, Step]]:
    """Every `Stop the stack` step, keyed or not: each runs `make clean`."""
    found = [(file, step) for file, step in every_step() if step.name == "Stop the stack"]
    assert [step.run for _, step in found] == [["make clean"]] * len(found)
    # The two jobs that hold the key among them.
    assert {("manual-runs.yml", "claude"), ("manual-runs.yml", "long-job")} <= {
        (file, step.job) for file, step in found
    }
    return found


def unpinned_after(makefile: str) -> list[tuple[str, str, str, str]]:
    return unpinned_targets(stops(), makefile)


@pytest.mark.parametrize(
    "added",
    [
        "\tcat .kills/*/results.jsonl\n",
        "\tdocker compose exec -T postgres psql -c 'SELECT * FROM steps'\n",
        "\t@curl --silent http://127.0.0.1:8000/jobs/x\n",
        "\techo the stack is down\n",
    ],
    ids=["record", "database", "job-route", "anything"],
)
def test_a_quiet_steps_make_target_whose_recipe_gained_a_command_is_no_longer_quiet(
    added: str,
) -> None:
    makefile = (ROOT / "Makefile").read_text()
    assert makefile.count(CLEAN) == 1
    assert unpinned_after(makefile) == []
    wrong = unpinned_after(makefile.replace(CLEAN, CLEAN + added))
    assert wrong == [(file, step.job, "Stop the stack", "clean") for file, step in stops()]


@pytest.mark.parametrize(
    "changed",
    [
        # A prerequisite runs first.
        ("clean:\n", "clean: logs\n"),
        # A second rule for the target, alone or beside another.
        ("logs:\n", "clean:\n\techo x\n\nlogs:\n"),
        ("logs:\n", "logs clean:\n"),
        # A double-colon rule, and a variable set for the target.
        ("clean:\n", "clean::\n"),
        ("clean:\n", "clean: SHELL = /bin/x\nclean:\n"),
        # make goes on with the recipe inside a conditional, and CI sets CI.
        (CLEAN, CLEAN + "ifdef CI\n\tcat .kills/*/results.jsonl\nendif\n"),
    ],
    ids=[
        "prerequisite",
        "second-rule",
        "shared-rule",
        "double-colon",
        "target-variable",
        "conditional",
    ],
)
def test_a_quiet_steps_make_target_with_another_rule_is_no_longer_quiet(
    changed: tuple[str, str],
) -> None:
    makefile = (ROOT / "Makefile").read_text()
    assert makefile.count(changed[0]) == 1
    assert len(unpinned_after(makefile.replace(*changed))) == len(stops())


@pytest.mark.parametrize("line", ["make clean logs", "make -f other.mk clean", "make up"])
def test_a_quiet_step_that_calls_make_otherwise_is_no_longer_quiet(line: str) -> None:
    step = stops()[0][1]
    changed = Step(step.job, step.name, run=[line])
    makefile = (ROOT / "Makefile").read_text()
    assert unpinned_targets([("manual-runs.yml", changed)], makefile) != []


# Pin each script from the contract invocation to the end of the job. An action
# or an extra step here could also read the reports in the workspace.
CONTRACT_JOB = ("manual-runs.yml", "claude")
CONTRACT_SUFFIX = [
    Step(
        "claude",
        "Contract test",
        run=[
            *STOP,
            "make up",
            'CONTRACT_MODEL="$MODEL" uv run --frozen pytest -v --tb=short tests/contract',
            RESUME,
            "",
        ],
    ),
    Step(
        "claude",
        "Results",
        run=[
            *STOP,
            "cat .kills/*/results.jsonl 2>/dev/null || true",
            "for file in .contract/*/api-only.txt; do",
            '  if [ -f "$file" ]; then echo "== $file"; cat "$file"; fi',
            "done",
            RESUME,
            "",
        ],
    ),
    Step(
        "claude",
        "Service logs",
        run=[
            *STOP,
            "docker compose -f docker-compose.yml -f compose/docker-compose.kills.yml \\",
            "  logs --no-color worker",
            RESUME,
            "",
        ],
    ),
    Step("claude", "Stop the stack", run=["make clean"]),
]


def contract_steps_pinned(steps: list[tuple[str, Step]]) -> bool:
    # Inventory direct suite and module references across all workflows.
    mentions = [
        (file, step.job, step.name)
        for file, step in steps
        for line in step.run or []
        if "tests/contract" in line or "test_messages_contract" in line
    ]
    job = [step for file, step in steps if (file, step.job) == CONTRACT_JOB]
    starts = [i for i, step in enumerate(job) if step.name == "Contract test"]
    return (
        mentions == [(*CONTRACT_JOB, "Contract test")]
        and len(starts) == 1
        and job[starts[0] :] == CONTRACT_SUFFIX
    )


def test_every_step_from_the_contract_invocation_to_job_end_is_pinned() -> None:
    assert contract_steps_pinned(every_step())


@pytest.mark.parametrize(
    "line",
    [": .con*/*/sample.json", ': "${file%/*}/sample.json"', "find . -name sample.json -false"],
    ids=["glob", "expansion", "find"],
)
def test_an_extra_command_in_wrapped_results_is_refused(line: str) -> None:
    steps = every_step()
    results = next(s for f, s in steps if (f, s.job, s.name) == (*CONTRACT_JOB, "Results"))
    assert results.run is not None
    results.run.insert(-2, line)
    assert unwrapped(steps) == []
    assert not contract_steps_pinned(steps)


@pytest.mark.parametrize(
    "change", ["action", "shell", "delete", "reorder", "duplicate", "other-job"]
)
def test_changes_to_the_contract_step_inventory_are_refused(change: str) -> None:
    steps = every_step()
    start = next(
        i
        for i, (f, s) in enumerate(steps)
        if (f, s.job, s.name) == (*CONTRACT_JOB, "Contract test")
    )
    file, contract = steps[start]
    if change == "action":
        steps.insert(start + 1, (file, Step("claude", uses="actions/checkout@sample")))
    elif change == "shell":
        steps.insert(start + 4, (file, Step("claude", run=[*STOP, "true", RESUME, ""])))
    elif change == "delete":
        del steps[start + 1]
    elif change == "reorder":
        steps[start + 1], steps[start + 2] = steps[start + 2], steps[start + 1]
    else:
        job = "claude" if change == "duplicate" else "sample"
        steps.insert(start, (file, Step(job, "Earlier", run=contract.run)))
    assert not contract_steps_pinned(steps)


def test_no_workflow_step_prints_a_raw_exchange_of_the_contract_test() -> None:
    """The raw exchanges hold the API's whole answers. A step prints the API-only list only."""
    paths = [
        (file, step.job, step.name, path)
        for file, step in every_step()
        for line in step.run or []
        for path in re.findall(r"\.contract\b[^\s;|&)]*", line)
    ]
    assert [found for found in paths if found[3] != ".contract/*/api-only.txt"] == []
    assert ("manual-runs.yml", "claude", "Results", ".contract/*/api-only.txt") in paths


def test_the_reader_takes_any_indentation() -> None:
    text = (
        "on: push\n"
        "jobs:  # every job\n"
        "    build:\n"
        "        runs-on: x\n"
        "        steps:\n"
        "        -   uses: astral-sh/setup-uv@abc  # v1\n"
        "            with:\n"
        "                version: '1'\n"
        "        # a comment between steps\n"
        "        -   name: Worker logs\n"
        "            run: docker logs worker-1\n"
        "        -   name: Quiet\n"
        "            run: |\n"
        "              exec 2>&1\n"
        "\n"
        "              echo done\n"
        "\n"
        "            if: always()\n"
        "        env:\n"
        "            A: b\n"
        "    other:\n"
        "      steps:\n"
        "        - run: make up\n"
        "        - name: Stop the stack\n"
        "          run: make clean &&\n"
        "            make chaos\n"
    )
    steps = steps_of(text)
    assert [(s.job, s.name, s.uses, s.run, s.given) for s in steps] == [
        ("build", "", "astral-sh/setup-uv@abc", None, {"version": "1"}),
        ("build", "Worker logs", "", ["docker logs worker-1"], {}),
        ("build", "Quiet", "", ["exec 2>&1", "", "echo done", ""], {}),
        ("other", "", "", ["make up"], {}),
        ("other", "Stop the stack", "", ["make clean && make chaos"], {}),
    ]
    assert unwrapped([("x.yaml", step) for step in steps]) == [
        ("x.yaml", "build", "Worker logs"),
        ("x.yaml", "build", "Quiet"),
        ("x.yaml", "other", ""),
        ("x.yaml", "other", "Stop the stack"),
    ]


@pytest.mark.parametrize(
    "form",
    [
        "steps:\n      - name: Commit\n        ? run\n        : echo sample",
        """steps:\n      - name: Commit\n        'run': "echo sample"  # note""",
        "steps: [{name: Commit, run: echo sample}]",
        "steps:\n      - name: Commit\n        run: >-\n          echo\n          sample",
    ],
)
def test_yaml_step_forms_reach_the_script_guard(form: str) -> None:
    (step,) = steps_of(f"jobs:\n  build:\n    {form}\n")
    assert step.run == ["echo sample"]
    assert unwrapped([("sample.yml", step)]) == [("sample.yml", "build", "Commit")]


@pytest.mark.parametrize(
    "step",
    [
        "!!str run: x",
        "<<: {run: x}",
        "run: &script x",
        "run: *script",
        "run: x, 'run': y",
        "uses: x, run: y",
        "run: []",
        "run: ''",
        "uses: ''",
        "name: x",
    ],
)
def test_ambiguous_or_unreadable_step_is_refused(step: str) -> None:
    with pytest.raises(AssertionError):
        steps_of(f"jobs: {{build: {{steps: [{{{step}}}]}}}}")


@pytest.mark.parametrize(
    "text",
    [
        "jobs: []",
        "jobs: {build: {steps: []}}",
        "jobs: {build: {}, build: {steps: [{run: x}]}}",
        "jobs: {build: {steps: [{run: x}], extra: {'run': y}}}",
        "jobs: {build: {steps: [{run: x}], extra: {'uses': y}}}",
    ],
)
def test_missing_or_unaccounted_steps_are_refused(text: str) -> None:
    with pytest.raises(AssertionError):
        steps_of(text)


@pytest.mark.parametrize(
    ("style", "body", "quiet"),
    [
        ("|", "one\n          two", True),
        (">", "one\n          two", False),
        ("|", "one\n\n          two", False),
        ("|-", "one\n          two", False),
    ],
)
def test_quiet_script_pin_preserves_folding_and_blank_lines(
    monkeypatch: pytest.MonkeyPatch, style: str, body: str, quiet: bool
) -> None:
    monkeypatch.setitem(QUIET, "Sample", (("one", "two", ""),))
    text = (
        "jobs:\n  build:\n    steps:\n      - name: Sample\n"
        f"        run: {style}\n          {body}\n"
    )
    (step,) = steps_of(text)
    assert (unwrapped([("sample.yml", step)]) == []) is quiet


def test_the_workflows_use_only_actions_whose_problem_matchers_are_known() -> None:
    """checkout removes its own matcher in its step; setup-uv's is turned off below.

    A new action may add matchers that stop-commands does not stop: read its
    action before adding it here.
    """
    used = {step.uses.split("@")[0] for _, step in every_step() if step.uses}
    # upload-artifact v7.0.2 adds none: its bundle issues no `add-matcher`.
    assert used == {"actions/checkout", "actions/upload-artifact", "astral-sh/setup-uv"}


def test_setup_uv_runs_without_its_problem_matchers() -> None:
    setups = [
        (file, step.job, step.given.get("add-problem-matchers"))
        for file, step in every_step()
        if step.uses.startswith("astral-sh/setup-uv@")
    ]
    assert len(setups) == 15
    assert [setup for setup in setups if setup[2] != "false"] == []


def test_the_targets_are_every_make_target_that_runs_tests_or_the_stack() -> None:
    """A target that runs pytest, starts the stack, prints its logs, or needs one that does."""
    found: dict[str, tuple[list[str], list[str]]] = {}
    target = ""
    for line in (ROOT / "Makefile").read_text().splitlines():
        if match := re.match(r"([a-z][\w-]*):(?!=)(.*)", line):
            target = match[1]
            found[target] = (match[2].split(), [])
        elif line.startswith("\t") and target:
            found[target][1].append(line)
    runs_tests = {
        name
        for name, (_, recipe) in found.items()
        if any(re.search(r"\bpytest\b|compose .*\b(up|logs)\b|switched_off\.py", r) for r in recipe)
    }
    runs_tests |= {name for name, (needs, _) in found.items() if set(needs) & runs_tests}
    assert runs_tests == set(TARGETS)


def test_the_wrapper_stops_and_resumes_with_one_new_token_each_time() -> None:
    def tokens() -> tuple[str, str]:
        done = subprocess.run(  # noqa: S603 - the workflow's own lines
            ["bash", "-e", "-c", "\n".join([*STOP, "echo stored text", RESUME])],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        stop, printed, resume = done.stdout.splitlines()
        assert printed == "stored text"
        token = stop.removeprefix("::stop-commands::")
        assert re.fullmatch(r"[0-9a-f]{32}", token)
        return token, resume

    first, resume = tokens()
    assert resume == f"::{first}::"
    assert tokens()[0] != first


# The delivery task


def manual_runs() -> Any:
    import yaml  # Installed with yamllint.

    text = (ROOT / ".github" / "workflows" / "manual-runs.yml").read_text()
    return yaml.load(text, Loader=yaml.BaseLoader)  # noqa: S506 - the base loader makes text only


def test_the_workflow_and_make_know_the_harness_tasks_and_specification() -> None:
    task = manual_runs()["on"]["workflow_dispatch"]["inputs"]["delivery_task"]
    assert task["options"] == list(delivery.TASKS)
    assert task["default"] == delivery.DASHBOARD.name
    makefile = (ROOT / "Makefile").read_text()
    assert f"DELIVERY_SPEC = {delivery.SPEC_FILE.relative_to(ROOT)}\n" in makefile
    assert f"DELIVERY_SPEC_SHA256 = {delivery.SPEC_SHA256}\n" in makefile


@pytest.mark.parametrize("job", ["fake", "claude"])
def test_the_delivery_task_reaches_make_as_a_variable_only(job: str) -> None:
    definition = manual_runs()["jobs"][job]
    assert definition["env"]["CLAUDE_CODE_DELIVERY_TASK"] == "${{ inputs.delivery_task }}"
    assert not [s for s in definition["steps"] if "delivery_task" in s.get("run", "")]


def test_only_another_delivery_task_runs_beside_a_paid_run() -> None:
    jobs = manual_runs()["jobs"]
    assert jobs["claude"]["concurrency"] == {
        "group": "${{ inputs.suite == 'claude-code-delivery'"
        " && format('claude-api-{0}', inputs.delivery_task) || 'claude-api' }}",
        "cancel-in-progress": "false",
    }
    # Who approves the paid job sees which task it is.
    assert "format('claude-code-delivery {0}', inputs.delivery_task)" in jobs["claude"]["name"]
    assert jobs["long-job"]["concurrency"]["group"] == "claude-api"


def test_the_files_of_another_task_than_the_dashboard_carry_its_name() -> None:
    task = (
        "${{ inputs.delivery_task != 'dashboard' && format('-{0}', inputs.delivery_task) || '' }}"
    )
    names = [step.given["name"] for _, step in every_step() if "delivery" in str(step.given)]
    assert names == [
        "claude-code-delivery-${{ inputs.provider }}" + task,
        "claude-code-delivery-fake" + task,
        "claude-code-delivery-${{ inputs.provider }}" + task,
    ]


def fetch_spec(tmp_path: Path, task: str, sha256: str | None = None) -> tuple[int, list[str]]:
    """Run the fetch with a stub curl. Returns the exit code and each curl call."""
    stub = tmp_path / "bin"
    stub.mkdir(exist_ok=True)
    called = tmp_path / "called"
    (stub / "curl").write_text(
        "#!/bin/sh\n"
        'if [ -n "$CLAUDE_API_KEY$ANTHROPIC_API_KEY" ]; then key=yes; else key=no; fi\n'
        f'echo "$1 key=$key" >> {called}\n'
        f"printf spec > {tmp_path}/spec/spec.txt\n"
    )
    (stub / "curl").chmod(0o755)
    done = subprocess.run(  # noqa: S603 - fixed program, arguments from the tests
        [  # noqa: S607
            "make",
            "--no-print-directory",
            "claude-code-delivery-spec",
            f"CLAUDE_CODE_DELIVERY_TASK={task}",
            f"DELIVERY_SPEC={tmp_path}/spec/spec.txt",
            *([] if sha256 is None else [f"DELIVERY_SPEC_SHA256={sha256}"]),
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{stub}:{os.environ['PATH']}",
            "DOCKER_GID": "0",
            "CLAUDE_API_KEY": "not-a-real-key",
            "ANTHROPIC_API_KEY": "not-a-real-key",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    return done.returncode, called.read_text().splitlines() if called.exists() else []


@pytest.mark.parametrize("task", ["", "dashboard"])
def test_the_dashboard_fetches_nothing(tmp_path: Path, task: str) -> None:
    assert fetch_spec(tmp_path, task) == (0, [])


@pytest.mark.parametrize("task", ["markdown-x", "$(shell touch {tmp}/injected)"])
def test_an_unknown_task_is_refused_before_the_stack_starts(tmp_path: Path, task: str) -> None:
    code, calls = fetch_spec(tmp_path, task.format(tmp=tmp_path))
    assert code != 0 and not calls
    assert not (tmp_path / "injected").exists()
    ((needs, _),) = makefile_rules((ROOT / "Makefile").read_text())["claude-code-delivery"]
    assert needs == ("claude-code-delivery-spec", "up")


@pytest.mark.parametrize("task", [name for name in delivery.TASKS if name != "dashboard"])
def test_a_markdown_task_fetches_the_specification_once_without_the_key(
    tmp_path: Path, task: str
) -> None:
    sha256 = hashlib.sha256(b"spec").hexdigest()
    assert fetch_spec(tmp_path, task, sha256) == (0, ["--fail key=no"])
    assert fetch_spec(tmp_path, task, sha256) == (0, ["--fail key=no"])


def test_a_specification_with_another_hash_stops_the_run(tmp_path: Path) -> None:
    code, calls = fetch_spec(tmp_path, "markdown")
    assert code != 0
    assert calls == ["--fail key=no"]
