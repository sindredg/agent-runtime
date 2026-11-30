"""Sandboxed tools: the command built from the model's input, and the result it gets back."""

import asyncio
import dataclasses
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from runtime.sandbox.docker import SandboxError
from runtime.sandbox.runner import NotStarted, Run, SandboxSettings
from runtime.scope import Resolved
from runtime.store.payload import check_json
from runtime.tools import default_tools
from runtime.tools.base import ToolCall, ToolResult
from runtime.tools.list_dir import list_dir_tool
from runtime.tools.run_shell import run_shell_tool
from runtime.tools.sandboxed import SandboxTool, describe
from runtime.tools.trackers import FakeTracker
from runtime.worker.approval import gate_reason

LIMIT = 64 * 1024
JOB = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947906")
EPOCH = 3


DONE = Run(b"done\n", 5, 0)


class FakeSandbox:
    """Records the commands it is asked to run and answers with a fixed run."""

    def __init__(self, answer: Run | Exception = DONE) -> None:
        self.settings = SandboxSettings(image="sandbox:test", volume="workspaces", timeout=30)
        self.answer = answer
        self.calls: list[tuple[uuid.UUID, int, list[str]]] = []
        self.scopes: list[Resolved | None] = []
        self.began: list[float | None] = []

    async def run(
        self,
        job_id: uuid.UUID,
        lease_epoch: int,
        argv: Sequence[str],
        scope: Resolved | None = None,
        *,
        began: float | None = None,
    ) -> Run:
        self.calls.append((job_id, lease_epoch, list(argv)))
        self.scopes.append(scope)
        self.began.append(began)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    async def remove_older(self, job_id: uuid.UUID, lease_epoch: int) -> int:
        raise AssertionError("a tool call never removes containers")


def call(tool: SandboxTool, tool_input: dict[str, Any]) -> ToolResult:
    workspace = Path("/workspaces") / str(JOB)
    return asyncio.run(tool.run(ToolCall(workspace, tool_input, f"{JOB}:toolu_1", EPOCH)))


# The command built from the input


def test_run_shell_runs_the_command_with_sh_in_the_jobs_workspace() -> None:
    sandbox = FakeSandbox()
    result = call(run_shell_tool(sandbox), {"command": "ls | wc -l"})

    assert sandbox.calls == [(JOB, EPOCH, ["/bin/sh", "-c", "ls | wc -l"])]
    assert result == ToolResult("done\n[exit status 0]")


@pytest.mark.parametrize(
    "tool_input", [{}, {"command": ""}, {"command": "   "}, {"command": 3}, {"command": "a\x00b"}]
)
def test_run_shell_refuses_input_without_a_command_and_starts_nothing(
    tool_input: dict[str, Any],
) -> None:
    sandbox = FakeSandbox()
    result = call(run_shell_tool(sandbox), tool_input)

    assert result.is_error
    assert sandbox.calls == []


@pytest.mark.parametrize(
    ("tool_input", "argv"),
    [
        ({}, ["ls", "-la", "--", "."]),
        ({"path": "."}, ["ls", "-la", "--", "."]),
        ({"path": "notes/old"}, ["ls", "-la", "--", "notes/old"]),
        # After `--` a name that starts with a dash is a name, not an option.
        ({"path": "-R"}, ["ls", "-la", "--", "-R"]),
    ],
)
def test_list_dir_lists_one_path_of_the_workspace(
    tool_input: dict[str, Any], argv: list[str]
) -> None:
    sandbox = FakeSandbox()
    call(list_dir_tool(sandbox), tool_input)

    assert sandbox.calls == [(JOB, EPOCH, argv)]


@pytest.mark.parametrize("path", ["/etc", "../other-job", "a/../../b", "", 7, "a\x00"])
def test_list_dir_refuses_a_path_that_is_not_plain_and_relative(path: object) -> None:
    sandbox = FakeSandbox()
    result = call(list_dir_tool(sandbox), {"path": path})

    assert result.is_error
    assert sandbox.calls == []


def test_the_sandbox_counts_its_bounds_from_before_the_intent() -> None:
    """A takeover waits from the intent: the call's start bound counts from there too."""
    sandbox = FakeSandbox()
    workspace = Path("/workspaces") / str(JOB)
    started = ToolCall(workspace, {"command": "true"}, f"{JOB}:toolu_1", EPOCH, started=12.5)

    asyncio.run(run_shell_tool(sandbox).run(started))
    before = time.monotonic()
    call(run_shell_tool(sandbox), {"command": "true"})

    # Outside a worker there is no intent: the bounds count from the tool's own start.
    assert sandbox.began[0] == 12.5
    assert sandbox.began[1] is not None and before <= sandbox.began[1] <= time.monotonic()


def test_only_list_dir_is_idempotent() -> None:
    assert list_dir_tool(FakeSandbox()).idempotent
    assert not run_shell_tool(FakeSandbox()).idempotent


def test_a_sandbox_that_fails_after_the_start_says_the_command_may_have_run() -> None:
    sandbox = FakeSandbox(SandboxError("Docker could not be reached"))
    result = call(run_shell_tool(sandbox), {"command": "true"})

    assert result.is_error
    assert result.content == (
        "the sandbox failed: Docker could not be reached. The command may have run."
    )


def test_a_sandbox_that_fails_before_the_start_says_the_command_did_not_run() -> None:
    sandbox = FakeSandbox(NotStarted("Docker answered 404: No such image: x"))
    result = call(run_shell_tool(sandbox), {"command": "true"})

    assert result.is_error
    assert result.content == (
        "the sandbox could not start the command: Docker answered 404: No such image: x"
    )


# The result the model gets


def test_a_non_zero_exit_is_an_error_result_with_the_status() -> None:
    result = describe(Run(b"no such file\n", 13, 2), timeout=30, limit=LIMIT)

    assert result == ToolResult("no such file\n[exit status 2]", is_error=True)


def test_a_timeout_is_an_error_result_that_says_so() -> None:
    result = describe(Run(b"started\n", 8, None), timeout=30, limit=LIMIT)

    assert result.is_error
    assert result.content == "started\n[stopped after 30 s: the command did not finish]"


def test_cut_output_is_flagged_and_says_how_much_there_was() -> None:
    result = describe(Run(b"a" * LIMIT, 100_000_000, 0), timeout=30, limit=LIMIT)

    assert result.truncated
    assert not result.is_error
    assert result.content.endswith(
        "[output cut to fit 65536 bytes; the command wrote 100000000]\n[exit status 0]"
    )
    assert len(result.content.encode()) <= LIMIT


def test_invalid_utf8_and_nul_bytes_are_replaced_so_the_result_can_be_stored() -> None:
    result = describe(Run(b"ok \xff\xfe \x00 end", 11, 0), timeout=30, limit=LIMIT)

    assert result.content == "ok �� � end\n[exit status 0]"
    check_json(result.content)


@st.composite
def outputs_and_limits(draw: st.DrawFn) -> tuple[bytes, int]:
    """A limit, and an output whose size is drawn from it, often near or past it.

    A drawn binary alone is seldom long enough for the notes to push the
    result past the limit, and the cut would seldom run.
    """
    limit = draw(st.integers(min_value=200, max_value=2000))
    chunk = draw(st.binary(min_size=1, max_size=64))
    size = draw(st.one_of(st.integers(0, limit), st.integers(limit - 150, limit + 150)))
    return (chunk * (size // len(chunk) + 1))[:size], limit


@given(
    output_and_limit=outputs_and_limits(),
    extra=st.integers(min_value=0, max_value=10**9),
    exit_code=st.one_of(st.none(), st.integers(min_value=0, max_value=255)),
)
# Cut in every run, whatever is drawn.
@example(output_and_limit=(b"a" * 300, 200), extra=0, exit_code=0)
def test_the_result_never_passes_the_limit_and_can_always_be_stored(
    output_and_limit: tuple[bytes, int], extra: int, exit_code: int | None
) -> None:
    output, limit = output_and_limit
    kept = output[:limit]
    result = describe(Run(kept, len(output) + extra, exit_code), timeout=30, limit=limit)

    assert len(result.content.encode()) <= limit
    check_json(result.content)
    # Output that does not reach the model whole is flagged.
    if not result.truncated:
        assert len(output) + extra == len(kept)
        assert result.content.startswith(kept.decode("utf-8", "replace").replace("\x00", "�"))


# Approval before a call runs (ADR 0011)


def test_a_sandboxed_tool_can_need_approval_like_any_other() -> None:
    plain = run_shell_tool(FakeSandbox())
    flagged = dataclasses.replace(plain, needs_approval=True)
    assert gate_reason(flagged, flagged.name, ()) is not None
    # The model is not told: the definition it gets is the same.
    assert flagged.definition() == plain.definition()


def test_no_tool_a_worker_offers_needs_approval_unless_a_job_asks(tmp_path: Path) -> None:
    """The gate is there for a tool that sets the flag, and for a job that names a tool.

    Pinned here so that a tool which starts to ask on every call does so on purpose.
    """
    tools = default_tools(
        tracker=FakeTracker("http://tracker.invalid"), chaos_log_dir=tmp_path, sandbox=FakeSandbox()
    )
    names = [definition["name"] for definition in tools.definitions()]
    assert sorted(names) == ["crash_worker", "create_issue", "list_dir", "read_file", "run_shell"]
    for name in names:
        tool = tools.get(name)
        assert tool is not None
        assert tool.needs_approval is False
        assert gate_reason(tool, name, ()) is None
