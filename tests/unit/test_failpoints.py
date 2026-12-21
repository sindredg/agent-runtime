"""Failpoints: named places where a worker stops dead, for tests only."""

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from runtime.config import ConfigError, WorkerConfig
from runtime.failpoints import NAMES, Failpoints
from runtime.tools import default_tools
from runtime.tools.base import ToolCall
from runtime.tools.crash_worker import crash_worker_tool
from runtime.tools.trackers import FakeTracker
from runtime.worker.__main__ import failpoints_of, failure_settings, warn_of_failure_settings

WORKER_ENV = {"ANTHROPIC_API_KEY": "k", "MODEL": "m", "DATABASE_URL": "postgresql://u:p@h/db"}
TESTS = Path(__file__).resolve().parents[1]


class Crashed(BaseException):
    """Stands in for the process ending."""


def crash() -> None:
    raise Crashed


def test_the_seven_failpoints_are_named() -> None:
    assert NAMES == (
        "after_claim",
        "after_model_request",
        "mid_stream",
        "after_tool_intent",
        "after_tool_ran",
        "after_tool_result",
        "after_summary",
    )


@pytest.mark.parametrize("path", ["chaos/test_kills.py", "integration/test_failpoints.py"])
def test_the_tests_of_a_job_without_a_summary_name_every_other_failpoint(path: str) -> None:
    """Those tests list their failpoints by name. A new failpoint has to join a list.

    The list is read from the file's text: importing the file needs its stack.
    """
    listed = [
        ast.literal_eval(node.value)
        for node in ast.parse((TESTS / path).read_text()).body
        if isinstance(node, ast.Assign)
        and [getattr(target, "id", None) for target in node.targets] == ["WITHOUT_A_SUMMARY"]
    ]
    assert listed == [NAMES[:-1]]
    assert NAMES[-1] == "after_summary"


# `summaries=1` below is the count at which `after_summary` fires: the job's
# first summary is stored. The other failpoints do not read it.


@pytest.mark.parametrize("name", NAMES)
def test_a_failpoint_is_inert_unless_it_is_the_one_switched_on(name: str) -> None:
    Failpoints(crash=crash).hit(name, takeovers=0, summaries=1)
    other = next(n for n in NAMES if n != name)
    Failpoints(other, crash=crash).hit(name, takeovers=0, summaries=1)


@pytest.mark.parametrize("name", NAMES)
def test_the_failpoint_that_is_switched_on_fires(name: str) -> None:
    with pytest.raises(Crashed):
        Failpoints(name, crash=crash).hit(name, takeovers=0, summaries=1)


@pytest.mark.parametrize("takeovers", [1, 2, 5])
def test_a_failpoint_fires_only_on_a_job_that_was_never_taken_over(takeovers: int) -> None:
    """Otherwise the worker that takes the job over would stop at the same place, every time."""
    Failpoints("after_claim", crash=crash).hit("after_claim", takeovers=takeovers)


def test_the_summary_failpoint_fires_on_a_job_taken_over_before_its_first_summary() -> None:
    """A lease lost before the first summary does not cancel the stop.

    The log holds one summary only once, so the takeover rule is not needed.
    """
    with pytest.raises(Crashed):
        Failpoints("after_summary", crash=crash).hit("after_summary", takeovers=1, summaries=1)


@pytest.mark.parametrize("summaries", [0, 2, 5])
def test_the_summary_failpoint_fires_at_the_first_summary_only(summaries: int) -> None:
    """The worker that takes the job over stores the second summary and has to get past it."""
    points = Failpoints("after_summary", crash=crash)
    points.hit("after_summary", takeovers=0, summaries=summaries)
    points.hit("after_summary", takeovers=1, summaries=summaries)


def test_the_request_failpoint_can_be_limited_to_a_summary_request() -> None:
    """Limited, it lets every ordinary request through and stops at a summary request."""
    points = Failpoints("after_model_request", summary=True, crash=crash)
    points.hit("after_model_request", takeovers=0, summary=False)
    with pytest.raises(Crashed):
        points.hit("after_model_request", takeovers=0, summary=True)
    # The worker that takes the job over sends the summary request again.
    points.hit("after_model_request", takeovers=1, summary=True)
    # Without the limit it fires at the first request, whichever kind it is.
    for summary in (False, True):
        with pytest.raises(Crashed):
            Failpoints("after_model_request", crash=crash).hit(
                "after_model_request", takeovers=0, summary=summary
            )


def test_a_tool_failpoint_can_be_limited_to_one_tool() -> None:
    points = Failpoints("after_tool_ran", tool="create_issue", crash=crash)
    points.hit("after_tool_ran", takeovers=0, tool="read_file")
    with pytest.raises(Crashed):
        points.hit("after_tool_ran", takeovers=0, tool="create_issue")
    # Without a limit it fires at the first tool.
    with pytest.raises(Crashed):
        Failpoints("after_tool_ran", crash=crash).hit(
            "after_tool_ran", takeovers=0, tool="read_file"
        )


def test_an_unknown_failpoint_name_is_refused() -> None:
    with pytest.raises(ValueError, match="after_lunch"):
        Failpoints("after_lunch")


def test_the_real_failpoint_ends_the_process_like_a_kill() -> None:
    """No cleanup, no exit handlers: exit status 137, as after SIGKILL."""
    code = (
        "import atexit, sys\n"
        "from runtime.failpoints import Failpoints\n"
        "atexit.register(lambda: print('cleanup ran'))\n"
        "Failpoints('after_claim').hit('after_claim', takeovers=0)\n"
        "print('still alive')\n"
    )
    done = subprocess.run(  # noqa: S603 - fixed command
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=30, check=False
    )
    assert done.returncode == 137
    assert done.stdout == ""
    assert "failpoint" in done.stderr


# Settings


def test_no_failpoint_and_no_chaos_tools_by_default() -> None:
    config = WorkerConfig.from_env(WORKER_ENV)
    assert (config.failpoint, config.failpoint_tool, config.chaos_log_dir) == (None, None, None)


def test_failpoint_settings_are_read() -> None:
    config = WorkerConfig.from_env(
        {
            **WORKER_ENV,
            "FAILPOINT": "after_tool_ran",
            "FAILPOINT_TOOL": "create_issue",
            "CHAOS_TOOLS": "1",
            "CHAOS_LOG_DIR": "/chaos",
        }
    )
    assert (config.failpoint, config.failpoint_tool) == ("after_tool_ran", "create_issue")
    assert config.chaos_log_dir == Path("/chaos")


def test_the_worker_builds_its_failpoints_from_every_failpoint_setting() -> None:
    config = WorkerConfig.from_env(
        {
            **WORKER_ENV,
            "FAILPOINT": "after_model_request",
            "FAILPOINT_TOOL": "create_issue",
            "FAILPOINT_SUMMARY": "1",
        }
    )
    points = failpoints_of(config)
    assert (points.name, points.tool, points.summary) == (
        "after_model_request",
        "create_issue",
        True,
    )
    plain = failpoints_of(WorkerConfig.from_env(WORKER_ENV))
    assert (plain.name, plain.tool, plain.summary) == (None, None, False)


def test_an_unknown_failpoint_in_the_environment_is_a_config_error() -> None:
    with pytest.raises(ConfigError, match="FAILPOINT"):
        WorkerConfig.from_env({**WORKER_ENV, "FAILPOINT": "after_lunch"})


@pytest.mark.parametrize("flag", ["", "0", "true", "yes"])
def test_chaos_tools_are_on_only_for_the_value_1(flag: str) -> None:
    config = WorkerConfig.from_env({**WORKER_ENV, "CHAOS_TOOLS": flag, "CHAOS_LOG_DIR": "/chaos"})
    assert config.chaos_log_dir is None


@pytest.mark.parametrize("flag", ["", "0", "true", "yes"])
def test_the_request_failpoint_is_limited_to_a_summary_request_only_for_the_value_1(
    flag: str,
) -> None:
    config = WorkerConfig.from_env({**WORKER_ENV, "FAILPOINT_SUMMARY": flag})
    assert config.failpoint_summary is False


def test_the_limit_to_a_summary_request_is_off_by_default_and_on_for_the_value_1() -> None:
    assert WorkerConfig.from_env(WORKER_ENV).failpoint_summary is False
    config = WorkerConfig.from_env({**WORKER_ENV, "FAILPOINT_SUMMARY": "1"})
    assert config.failpoint_summary is True


def test_chaos_tools_need_a_log_directory() -> None:
    with pytest.raises(ConfigError, match="CHAOS_LOG_DIR"):
        WorkerConfig.from_env({**WORKER_ENV, "CHAOS_TOOLS": "1"})


# The tool that takes its worker down


def test_the_crash_tool_is_absent_unless_chaos_tools_are_on(tmp_path: Path) -> None:
    assert default_tools().get("crash_worker") is None
    assert default_tools(tracker=FakeTracker("http://t")).get("crash_worker") is None
    assert default_tools(chaos_log_dir=tmp_path).get("crash_worker") is not None


def test_the_crash_tool_logs_its_run_then_takes_the_worker_down(tmp_path: Path) -> None:
    tool = crash_worker_tool(tmp_path, crash=crash)
    # Idempotent on purpose: a job that keeps killing its worker must be run
    # again without a person, or it would never reach the takeover limit.
    assert tool.idempotent is True
    for _ in range(2):
        with pytest.raises(Crashed):
            tool.run(ToolCall(tmp_path, {}, "job-1:toolu_1", 1))
    lines = (tmp_path / "crash_worker.log").read_text().splitlines()
    assert [json.loads(line)["operation_id"] for line in lines] == ["job-1:toolu_1"] * 2


# The keep setting of `claude_code` workers

CLAUDE_CODE_ENV = {**WORKER_ENV, "CLAUDE_CODE_IMAGE": "claude-code:test"}
ROOT = TESTS.parent


@pytest.mark.parametrize("flag", ["", "0", "true", "yes"])
def test_older_containers_are_kept_only_for_the_value_1(flag: str) -> None:
    config = WorkerConfig.from_env({**CLAUDE_CODE_ENV, "KEEP_OLDER_CONTAINERS": flag})
    assert config.claude_code is not None
    assert config.claude_code.keep_older is False
    kept = WorkerConfig.from_env({**CLAUDE_CODE_ENV, "KEEP_OLDER_CONTAINERS": "1"})
    assert kept.claude_code is not None
    assert kept.claude_code.keep_older is True


def test_the_start_warns_for_each_failure_setting_and_only_then() -> None:
    assert failure_settings(WorkerConfig.from_env(CLAUDE_CODE_ENV)) is None
    kept = WorkerConfig.from_env({**CLAUDE_CODE_ENV, "KEEP_OLDER_CONTAINERS": "1"})
    assert failure_settings(kept) == {
        "failpoint": None,
        "chaos_tools": False,
        "keep_older_containers": True,
    }
    stopped = WorkerConfig.from_env({**WORKER_ENV, "FAILPOINT": "after_claim"})
    assert failure_settings(stopped) == {
        "failpoint": "after_claim",
        "chaos_tools": False,
        "keep_older_containers": False,
    }


def test_the_start_logs_its_warning_line_exactly_when_a_failure_setting_is_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    warning = "chaos settings are on; this worker is for failure tests"
    with caplog.at_level("WARNING", logger="runtime.worker"):
        warn_of_failure_settings(WorkerConfig.from_env(CLAUDE_CODE_ENV))
        assert [r.getMessage() for r in caplog.records] == []
        kept = WorkerConfig.from_env({**CLAUDE_CODE_ENV, "KEEP_OLDER_CONTAINERS": "1"})
        warn_of_failure_settings(kept)
    (record,) = caplog.records
    assert (record.levelname, record.getMessage()) == ("WARNING", warning)
    assert record.__dict__["keep_older_containers"] is True


# A value given to the switch: `NAME=`, `NAME:`, `"NAME":` or `["NAME"] =`.
# The one line that reads it, `env.get("KEEP_OLDER_CONTAINERS") == "1"`, is not one.
# A bare list entry passes the host's value to the service.
SETS_KEEP_OLDER = re.compile(
    r"KEEP_OLDER_CONTAINERS[\"'\]]*\s*[=:]|^\s*-\s+[\"']?KEEP_OLDER_CONTAINERS[\"']?\s*(?:#.*)?$",
    re.MULTILINE,
)


@pytest.mark.parametrize(
    "line",
    [
        "KEEP_OLDER_CONTAINERS=1",
        '    "KEEP_OLDER_CONTAINERS": 1',
        "    - KEEP_OLDER_CONTAINERS",
        "    - 'KEEP_OLDER_CONTAINERS'  # from the shell",
    ],
)
def test_the_switch_guard_finds_values_and_inheritance(line: str) -> None:
    assert SETS_KEEP_OLDER.search(line)


def test_no_file_outside_the_tests_keeps_older_containers() -> None:
    """Only a test overlay sets it: no tracked file outside tests/ gives it a value.

    Markdown pages describe it and are not read.
    """
    tracked = subprocess.run(
        ["git", "ls-files", "-z"],  # noqa: S607 - git from PATH, as in the other checks
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout.decode()
    paths = [Path(name) for name in tracked.split("\0") if name]
    assert Path("docker-compose.yml") in paths
    found = [
        path
        for path in paths
        if path.parts[0] != "tests"
        and path.suffix != ".md"
        and SETS_KEEP_OLDER.search((ROOT / path).read_bytes().decode(errors="replace"))
    ]
    assert found == []
    # The one overlay that sets it is a test's.
    overlays = [
        path.relative_to(ROOT)
        for path in TESTS.rglob("*.yml")
        if "KEEP_OLDER_CONTAINERS" in path.read_text()
    ]
    assert overlays == [Path("tests/claude_code_kills/compose.keep-older.yml")]
