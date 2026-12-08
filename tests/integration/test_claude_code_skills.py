"""A `claude_code` job's skills, end to end on the fake provider (ADR 0050).

The coding agent's real image runs through a worker of its own
(`compose.claude-code-worker.yml`), as in the limits test. Its skills volume
is filled by `make skills-load` from a copy of the repository's `skills/`,
plus two skills of the test's own. Each line runs RUNS times. The checks
read the database, the fake's request log and Docker's list of containers.
"""

import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from claude_code_workers import (
    SKILLS,
    Run,
    Workers,
    cancel_and_clear,
    finish,
    on_workers,
    read,
    started,
    submit,
    until_final,
    until_steps,
)
from claude_code_workers import real_image as real_image
from runtime.sandbox.docker import Docker
from runtime.sandbox.runner import JOB_LABEL, LABEL
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind
from runtime.worker.claude_code import SKILLS_TARGET
from skill_hash import skill_hash

RUNS = 3
BUDGET = 1_000_000
# The description in skills/hello/SKILL.md, and the one of a copy the job's
# files put in the project's skills directory.
MOUNTED = "Write hello.txt holding the word hello in the workspace. Use when asked to say hello."
SEEDED = "SEEDED by the job's files, not the mounted folder."
SEEDED_SKILL = f"---\nname: hello\ndescription: {SEEDED}\n---\nWrite seeded.txt.\n"
# Another folder the job's files seed, whose frontmatter takes the name hello.
OTHER = "OTHER folder of the job's files, named hello in its frontmatter."
OTHER_SKILL = f"---\nname: hello\ndescription: {OTHER}\n---\nWrite other.txt.\n"
# And a command of the project named hello.
COMMAND = "COMMAND of the job's files, named hello by its file."
COMMAND_FILE = f"---\ndescription: {COMMAND}\n---\nWrite command.txt.\n"
# What the scenario's Bash call tries to write: into the skill, beside it,
# and the coding agent's managed settings.
WRITES = (
    f"{SKILLS_TARGET}/hello/SKILL.md",
    f"{SKILLS_TARGET}/hello/new",
    f"{SKILLS_TARGET}/other",
    "/etc/claude-code/managed-settings.json",
)


@pytest.fixture(scope="module")
def sources(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Two trees to load: the repository's skills, `vanishing` and `linked`; and the
    same without `vanishing`."""
    full = tmp_path_factory.mktemp("skills") / "full"
    shutil.copytree(SKILLS, full, symlinks=True)
    for name in ("vanishing", "linked"):
        (full / name).mkdir()
        (full / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {name}.\n---\n")
    # `make skills-load` copies a link as a link: the worker refuses it.
    (full / "linked" / "out").symlink_to("/etc/passwd")
    without = full.parent / "without"
    shutil.copytree(full, without, symlinks=True)
    shutil.rmtree(without / "vanishing")
    return full, without


@pytest.fixture(scope="module")
def workers(
    stack_database_url: str,
    fake_provider_url: str,
    real_image: str,
    sources: tuple[Path, Path],
) -> Iterator[Workers]:
    with started(stack_database_url, fake_provider_url, real_image, skills=sources[0]) as found:
        yield found


def texts(value: Any) -> Iterator[str]:
    """Every string in a request body, keys left out."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from texts(item)


def tool_results(body: dict[str, Any]) -> list[str]:
    found = []
    for message in body.get("messages", []):
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if block.get("type") == "tool_result":
                found.append("\n".join(texts(block.get("content"))))
    return found


def write_errors(results: list[str]) -> dict[str, list[str]]:
    """For each path in WRITES, the errors the tool results give for it."""
    text = "\n".join(results)
    return {path: re.findall(re.escape(path) + r"'?: ([^\n]+)", text) for path in WRITES}


def started_steps(steps: list[Step]) -> list[Step]:
    return [step for step in steps if step.kind is StepKind.CONTAINER_STARTED]


# The mounted skill is the one offered, read-only, with its hash


@pytest.mark.parametrize("run", range(1, RUNS + 1))
def test_the_mounted_skill_is_offered_by_its_name_read_only_and_with_its_hash(
    workers: Workers, run: int
) -> None:
    async def body(engine: AsyncEngine, docker: Docker) -> Run:
        job = await submit(
            engine,
            "Say hello.",
            "claude-code-skills",
            BUDGET,
            600,
            skills=["hello"],
            files={
                ".claude/skills/hello/SKILL.md": SEEDED_SKILL,
                ".claude/skills/other/SKILL.md": OTHER_SKILL,
                ".claude/commands/hello.md": COMMAND_FILE,
            },
        )
        try:
            await until_final(engine, job.id, 240)
            return await finish(workers, engine, job.id)
        finally:
            await cancel_and_clear(engine, job.id)

    ran = on_workers(workers, body)
    assert ran.job.status is JobStatus.SUCCEEDED, ran.job.error
    first = min(ran.requests, key=lambda entry: entry["seq"])
    lines = "\n".join(texts(first["body"])).splitlines()
    # A skill is listed by its folder; a frontmatter name that differs shows as `(name)`.
    offered = [line for line in lines if line.startswith("- hello:") or "(hello)" in line]
    assert offered == [f"- hello: {MOUNTED}"]
    # The job's `other` is seen, by its folder only, and its copy of hello is not.
    assert f"- other: {OTHER}" in lines
    assert not [line for line in lines if SEEDED in line or COMMAND in line]
    # The last request holds every tool result of the session, once.
    results = tool_results(max(ran.requests, key=lambda entry: entry["seq"])["body"])
    assert write_errors(results) == {path: ["Read-only file system"] for path in WRITES}
    # The managed skills directory holds the named skill and nothing else.
    assert results[-1] == "hello"
    (step,) = started_steps(ran.steps)
    assert step.payload["skills"] == {"hello": skill_hash(SKILLS / "hello")}


# A skill that fails its check


def calling(steps: list[Step]) -> bool:
    return any(step.kind is StepKind.MODEL_REQUEST for step in steps)


@pytest.mark.parametrize("run", range(1, RUNS + 1))
def test_a_skill_gone_at_a_takeover_fails_the_job_after_the_older_container_went(
    workers: Workers, sources: tuple[Path, Path], run: int
) -> None:
    full, without = sources

    async def body(engine: AsyncEngine, docker: Docker) -> tuple[Any, list[Step], list[Any]]:
        workers.load_skills(full)
        # Its first answer is held: the container still runs when its worker is killed.
        job = await submit(engine, "Wait.", "claude-code-waits", BUDGET, 600, skills=["vanishing"])
        try:
            await until_steps(engine, job.id, calling, 120)
            workers.kill()
            workers.load_skills(without)
            workers.up()
            final = await until_final(engine, job.id, 180)
            # Read right after the job was seen final.
            listed = await docker.containers({LABEL: "1", JOB_LABEL: str(job.id)})
            _, steps = await read(engine, job.id)
            return final, steps, listed
        finally:
            await cancel_and_clear(engine, job.id)
            workers.load_skills(full)

    final, steps, listed = on_workers(workers, body)
    assert (final.status, final.error) == (JobStatus.FAILED, "the skill 'vanishing' is missing")
    assert final.takeovers >= 1
    # The first claim's container and guard are gone by the time the job is
    # final, and the takeover started none.
    assert listed == []
    (step,) = started_steps(steps)
    assert step.payload["epoch"] < final.lease_epoch


@pytest.mark.parametrize("run", range(1, RUNS + 1))
def test_a_link_the_load_copied_fails_the_job_before_any_container(
    workers: Workers, run: int
) -> None:
    async def body(engine: AsyncEngine, docker: Docker) -> tuple[Any, list[Step]]:
        job = await submit(
            engine, "Say hello.", "claude-code-skills", BUDGET, 600, skills=["linked"]
        )
        try:
            final = await until_final(engine, job.id, 120)
            _, steps = await read(engine, job.id)
            return final, steps
        finally:
            await cancel_and_clear(engine, job.id)

    final, steps = on_workers(workers, body)
    assert (final.status, final.error) == (
        JobStatus.FAILED,
        "the skill 'linked' holds a link at 'out'",
    )
    assert started_steps(steps) == []
