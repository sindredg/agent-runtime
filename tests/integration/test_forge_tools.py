"""push and open_pull_request for `claude_code` jobs, end to end on the fake forge (ADR 0052).

The coding agent's real image runs through workers of the test's own, with
the failpoint overlay, as in `test_runtime_tools.py`. The job names the
skills `app-builder` and `runtime-tools`. The scripted model writes an app
into the workspace and lists every file outside `.home` and `.runtime`
with its SHA-256, then pushes it with the skill's CLI, sends the same push
again, opens a pull request and sends that again.

What happened outside is read from the fake forge: its branches and pull
requests, and every create request it received, with the operation id of
the marker each carried.

Each test runs once per invocation of the module; its runs are counted by
invoking it again.
"""

import base64
import hashlib
from collections.abc import Iterator
from typing import Any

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
    started,
    submit,
    until_final,
)
from claude_code_workers import real_image as real_image
from integration.test_runtime_tools import OVERLAY, POINTS, checks, of, results
from runtime.sandbox.docker import Docker
from runtime.store.status import JobStatus
from runtime.store.steps import StepKind
from runtime.tools.trackers import marks
from runtime.worker.runtime_tools import operation_id

BUDGET = 1_000_000
MODEL = "claude-code-forge-tools"
SKILLS = ["app-builder", "runtime-tools"]
BRANCH = "app/hello"
TITLE = "Add the hello app"
# The inputs of the scenario's calls, as the CLI posts them.
PUSH = {"branch": BRANCH, "message": TITLE}
PULL = {
    "head": BRANCH,
    "base": "main",
    "title": TITLE,
    "body": "Builds app/src/hello.py. Tested: app/tests/test_hello.py passes.",
}
# The ids the fake gives the scenario's calls.
FILES, FIRST_PUSH, REPEAT_PUSH, FIRST_PULL, REPEAT_PULL = (
    f"toolu_fake_{MODEL}_{turn:02d}_00" for turn in range(5)
)
TOOLS = ("push", "open_pull_request")
# The fake forge's main, before any push.
MAIN = {"LICENSE": b"Apache-2.0\n", "README.md": b"# app\n"}


@pytest.fixture(scope="module")
def workers(stack_database_url: str, fake_provider_url: str, real_image: str) -> Iterator[Workers]:
    files = (COMPOSE_FILE, OVERLAY)
    with started(stack_database_url, fake_provider_url, real_image, files=files) as found:
        yield found


def forge(fake_forge_url: str, path: str) -> Any:
    return httpx2.get(f"{fake_forge_url}/_fake/{path}", timeout=30).raise_for_status().json()


def one_job(workers: Workers, fake_forge_url: str, seconds: float = 300) -> Run:
    httpx2.post(f"{fake_forge_url}/_fake/clear", timeout=30).raise_for_status()

    async def body(engine: AsyncEngine, docker: Docker) -> Run:
        job = await submit(engine, "Build the hello app.", MODEL, BUDGET, 900, skills=SKILLS)
        try:
            await until_final(engine, job.id, seconds)
            return await finish(workers, engine, job.id)
        finally:
            await cancel_and_clear(engine, job.id)

    return on_workers(workers, body)


def manifest(text: str) -> dict[str, str]:
    """`sha256sum`'s lines for the files under `.`: path -> hex digest."""
    found = {}
    for line in text.splitlines():
        digest, _, path = line.partition("  ./")
        if len(digest) == 64 and path:
            found[path] = digest
    return found


def outcome(
    ran: Run, fake_forge_url: str
) -> tuple[dict[str, bytes], dict[str, Any], list[dict[str, Any]], dict[str, str]]:
    """The pushed branch's files, the branch, the forge's pull requests, the workspace's list."""
    branches = forge(fake_forge_url, "branches")
    assert set(branches) == {"main", BRANCH}
    branch = branches[BRANCH]
    files = {path: base64.b64decode(content) for path, content in branch["files"].items()}
    listed = manifest(results(ran)[FILES])
    assert listed, "the scenario listed no file"
    return files, branch, forge(fake_forge_url, "pulls"), listed


def creates(fake_forge_url: str) -> list[tuple[str, str | None]]:
    listed = httpx2.get(f"{fake_forge_url}/_fake/requests", timeout=30).raise_for_status()
    # A request past the fake's bound is answered 507 and counted, not kept.
    assert listed.headers["X-Fake-Dropped"] == "0"
    return [(each["route"], each["operation_id"]) for each in listed.json()]


def expected(ran: Run, branch: dict[str, Any], pulls: list[dict[str, Any]], listed: Any) -> Any:
    """The result of each tool's call, from what the forge holds."""
    (pull,) = pulls
    return {
        "push": f"pushed {len(listed)} files to {BRANCH} as {branch['head'][:10]}",
        "open_pull_request": f"opened pull request {pull['number']}: {TITLE}",
    }


def test_a_job_pushes_its_workspace_and_opens_a_pull_request_through_the_cli(
    workers: Workers, fake_forge_url: str
) -> None:
    ran = one_job(workers, fake_forge_url)

    assert ran.job.status is JobStatus.SUCCEEDED, ran.job.error
    files, branch, pulls, listed = outcome(ran, fake_forge_url)
    # Every workspace file with its bytes; the base's other files stay.
    for path, digest in listed.items():
        assert hashlib.sha256(files[path]).hexdigest() == digest, path
    assert set(files) == set(listed) | set(MAIN)
    for path in set(MAIN) - set(listed):
        assert files[path] == MAIN[path]
    assert not [path for path in files if path.split("/")[0] in (".home", ".runtime")]
    assert branch["commits"] == 2
    pushing = operation_id(ran.job.id, "push", PUSH)
    pulling = operation_id(ran.job.id, "open_pull_request", PULL)
    assert marks(branch["message"], pushing)
    (pull,) = pulls
    assert marks(pull["body"], pulling)
    assert (pull["head"]["ref"], pull["base"]["ref"]) == (BRANCH, "main")
    # One create request per call; the repeats were answered from the log.
    assert creates(fake_forge_url) == [("contents", pushing), ("pulls", pulling)]
    for operation in (pushing, pulling):
        assert len(of(ran.steps, StepKind.TOOL_INTENT, operation)) == 1
        assert len(of(ran.steps, StepKind.TOOL_RESULT, operation)) == 1
    seen = results(ran)
    wanted = expected(ran, branch, pulls, listed)
    assert f"{wanted['push']}\nexit=0" in seen[FIRST_PUSH]
    assert f"{wanted['push']}\nexit=0" in seen[REPEAT_PUSH]
    assert f"{wanted['open_pull_request']}\nexit=0" in seen[FIRST_PULL]
    assert f"{wanted['open_pull_request']}\nexit=0" in seen[REPEAT_PULL]
    assert checks(workers, ran.job.id) == []


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("point", POINTS)
def test_a_worker_stopped_in_a_forge_call_leaves_one_create_request_and_the_repeat_gets_it(
    workers: Workers, fake_forge_url: str, point: str, tool: str
) -> None:
    workers.env.update(FAILPOINT=point, FAILPOINT_TOOL=tool)
    try:
        # Two workers: the one that claims first stops, the other takes over.
        workers.up(2)
        ran = one_job(workers, fake_forge_url, seconds=600)
        checked = checks(workers, ran.job.id)
    finally:
        workers.env.update(FAILPOINT="", FAILPOINT_TOOL="")
        workers.up(1)

    assert ran.job.status is JobStatus.SUCCEEDED, ran.job.error
    assert ran.job.takeovers >= 1
    _, branch, pulls, listed = outcome(ran, fake_forge_url)
    operations = {
        "push": operation_id(ran.job.id, "push", PUSH),
        "open_pull_request": operation_id(ran.job.id, "open_pull_request", PULL),
    }
    # Exactly one create request per operation id, refused ones counted too.
    assert creates(fake_forge_url) == [
        ("contents", operations["push"]),
        ("pulls", operations["open_pull_request"]),
    ]
    # The repeat of the stopped call is answered with the first call's result.
    wanted = expected(ran, branch, pulls, listed)[tool]
    repeat = REPEAT_PUSH if tool == "push" else REPEAT_PULL
    assert f"{wanted}\nexit=0" in results(ran)[repeat]
    operation = operations[tool]
    intents = of(ran.steps, StepKind.TOOL_INTENT, operation)
    answers = of(ran.steps, StepKind.TOOL_RESULT, operation)
    decisions = [line["decision"] for line in checked if line.get("operation_id") == operation]
    if point == "after_tool_result":
        # Answered from the log: the check was not asked.
        assert (len(intents), len(answers), decisions) == (1, 1, [])
    elif point == "after_tool_ran":
        # The forge held the call's change: the check's result, and no second run.
        assert (len(intents), len(answers)) == (1, 1)
        assert answers[0].payload.get("recovered") is True
        assert decisions == ["recovered"]
    else:
        # Nothing was sent before the stop: the check said not done, and the call ran once.
        assert (len(intents), len(answers)) == (2, 1)
        assert decisions == ["rerun"]
