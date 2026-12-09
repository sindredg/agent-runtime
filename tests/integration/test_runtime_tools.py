"""The runtime tools of `claude_code` jobs, end to end on the fake provider (ADR 0051).

The coding agent's real image runs through workers of the test's own
(`compose.claude-code-worker.yml`), with an overlay that can switch a tool
failpoint on (`compose.claude-code-failpoint.yml`). The job names the skill
`runtime-tools`; the scripted model runs its CLI from the Bash tool to open
an issue in the stack's fake tracker, then sends the same call again. The
checks read the database, the fake tracker, the fake's request log and the
workers' logs.

Each test runs once per invocation of the module; its runs are counted by
invoking it again.
"""

import json
import subprocess
from collections.abc import Iterator
from typing import Any
from uuid import UUID

import httpx2
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from claude_code_workers import (
    COMPOSE_FILE,
    Run,
    Workers,
    cancel_and_clear,
    finish,
    on_workers,
    read,
    started,
    submit,
    until_final,
)
from claude_code_workers import real_image as real_image
from integration.conftest import REPO_ROOT
from runtime.sandbox.docker import Docker
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind
from runtime.worker.runtime_tools import CHECKED_LINE, operation_id

OVERLAY = REPO_ROOT / "tests" / "integration" / "compose.claude-code-failpoint.yml"
BUDGET = 1_000_000
MODEL = "claude-code-runtime-tools"
PRINTS_TOKEN = "claude-code-token"  # noqa: S105 - a scenario name
SKILL = "runtime-tools"
# The input of the scenario's call: its stdin, as the CLI posts it.
TITLE = "Build fails on main"
INPUT = {"title": TITLE, "body": "make exits 2"}
# The ids the fake gives the scenario's two calls: the first, and the same call again.
FIRST = f"toolu_fake_{MODEL}_00_00"
REPEAT = f"toolu_fake_{MODEL}_01_00"
POINTS = ("after_tool_intent", "after_tool_ran", "after_tool_result")


@pytest.fixture(scope="module")
def workers(stack_database_url: str, fake_provider_url: str, real_image: str) -> Iterator[Workers]:
    files = (COMPOSE_FILE, OVERLAY)
    with started(stack_database_url, fake_provider_url, real_image, files=files) as found:
        yield found


def issues(fake_tracker_url: str, operation: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = httpx2.get(
        f"{fake_tracker_url}/issues", params={"operation_id": operation}, timeout=30
    ).json()
    return found


def texts(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(texts(item) for item in value)
    if isinstance(value, dict):
        return texts(value.get("text", ""))
    return ""


def results(run: Run) -> dict[str, str]:
    """The text of each tool result the agent sent, by its call's id, from its last request."""
    last = max(run.requests, key=lambda entry: entry["seq"])
    found: dict[str, str] = {}
    for message in last["body"]["messages"]:
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                found[block["tool_use_id"]] = texts(block.get("content"))
    return found


def of(steps: list[Step], kind: StepKind, operation: str) -> list[Step]:
    return [s for s in steps if s.kind is kind and s.payload.get("operation_id") == operation]


def checks(workers: Workers, job_id: UUID) -> list[dict[str, Any]]:
    return [
        line
        for line in workers.log()
        if line.get("message") == CHECKED_LINE and line.get("job_id") == str(job_id)
    ]


def one_job(workers: Workers, model: str, seconds: float = 300) -> Run:
    async def body(engine: AsyncEngine, docker: Docker) -> Run:
        job = await submit(engine, "Open the issue.", model, BUDGET, 900, skills=[SKILL])
        try:
            await until_final(engine, job.id, seconds)
            return await finish(workers, engine, job.id)
        finally:
            await cancel_and_clear(engine, job.id)

    return on_workers(workers, body)


# T1: one call through the CLI


def test_a_job_opens_one_issue_through_the_cli_and_its_repeat_gets_the_same_result(
    workers: Workers, fake_tracker_url: str
) -> None:
    ran = one_job(workers, MODEL)

    assert ran.job.status is JobStatus.SUCCEEDED, ran.job.error
    operation = operation_id(ran.job.id, "create_issue", INPUT)
    (issue,) = issues(fake_tracker_url, operation)
    assert len(of(ran.steps, StepKind.TOOL_INTENT, operation)) == 1
    assert len(of(ran.steps, StepKind.TOOL_RESULT, operation)) == 1
    seen = results(ran)
    created = f"created issue {issue['id']}: {TITLE}"
    assert created in seen[FIRST]
    assert created in seen[REPEAT]
    assert "exit=0" in seen[FIRST]
    assert checks(workers, ran.job.id) == []


# T2: a worker stopped at each tool failpoint


@pytest.mark.parametrize("point", POINTS)
def test_a_worker_stopped_at_a_tool_failpoint_leaves_one_issue_and_the_repeat_gets_it(
    workers: Workers, fake_tracker_url: str, point: str
) -> None:
    workers.env.update(FAILPOINT=point, FAILPOINT_TOOL="create_issue")
    try:
        # Two workers: the one that claims first stops, the other takes over.
        workers.up(2)
        ran = one_job(workers, MODEL, seconds=420)
        checked = checks(workers, ran.job.id)
    finally:
        workers.env.update(FAILPOINT="", FAILPOINT_TOOL="")
        workers.up(1)

    assert ran.job.status is JobStatus.SUCCEEDED, ran.job.error
    assert ran.job.takeovers >= 1
    operation = operation_id(ran.job.id, "create_issue", INPUT)
    (issue,) = issues(fake_tracker_url, operation)
    assert f"created issue {issue['id']}: {TITLE}" in results(ran)[REPEAT]
    intents = of(ran.steps, StepKind.TOOL_INTENT, operation)
    answers = of(ran.steps, StepKind.TOOL_RESULT, operation)
    if point == "after_tool_result":
        # Answered from the log: the check was not asked.
        assert (len(intents), len(answers), checked) == (1, 1, [])
    elif point == "after_tool_ran":
        # The issue was there: the check's result, and no second run.
        assert (len(intents), len(answers)) == (1, 1)
        assert answers[0].payload.get("recovered") is True
        assert [line["decision"] for line in checked] == ["recovered"]
    else:
        # The tool never ran: the check said not done, and the call ran once.
        assert (len(intents), len(answers)) == (2, 1)
        assert [line["decision"] for line in checked] == ["rerun"]


# T3: the token of a claim that is over


def worker_path(workers: Workers) -> tuple[str, str, int]:
    """A running worker's container, and its address and port for the coding agent."""
    (name,) = workers.names()
    lines = [line for line in workers.log() if line.get("message") == "claude_code path set"]
    return name, lines[-1]["address"], lines[-1]["port"]


CALL = """
import json, os, urllib.error, urllib.request
request = urllib.request.Request(
    os.environ["URL"],
    data=json.dumps(json.loads(os.environ["INPUT"])).encode(),
    headers={"Authorization": "Bearer " + os.environ["TOKEN"]},
    method="POST",
)
try:
    answer = urllib.request.urlopen(request, timeout=30)
except urllib.error.HTTPError as error:
    answer = error
print(answer.status, json.loads(answer.read())["error"]["message"])
"""


def test_a_call_with_the_token_of_an_ended_claim_gets_401_and_nothing_is_written(
    workers: Workers, fake_tracker_url: str
) -> None:
    ran = one_job(workers, PRINTS_TOKEN)
    assert ran.job.status is JobStatus.SUCCEEDED, ran.job.error
    token = results(ran)[f"toolu_fake_{PRINTS_TOKEN}_00_00"].strip()
    assert token
    name, address, port = worker_path(workers)

    # From inside the worker's container, which reaches its own address.
    called = subprocess.run(  # noqa: S603 - a fixed command, values from the test
        [  # noqa: S607 - the docker CLI from PATH
            "docker",
            "exec",
            "--env",
            f"URL=http://{address}:{port}/v1/runtime/tools/create_issue",
            "--env",
            f"TOKEN={token}",
            "--env",
            f"INPUT={json.dumps(INPUT)}",
            name,
            "python",
            "-c",
            CALL,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )

    # The 401 of a token no claim holds: not the one of a claim that is ending.
    assert called.stdout.strip() == "401 unknown key"

    async def after(engine: AsyncEngine, docker: Docker) -> list[Step]:
        _, steps = await read(engine, ran.job.id)
        return steps

    assert on_workers(workers, after) == ran.steps
    assert issues(fake_tracker_url, operation_id(ran.job.id, "create_issue", INPUT)) == []
