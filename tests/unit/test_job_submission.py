"""The body of `POST /jobs`: a job's kind, and the spec fields each kind takes."""

from typing import Any, get_args

import pytest
from pydantic import ValidationError

from runtime.api.models import RESERVED_PATHS, UNUSED_FIELDS, JobSubmission
from runtime.store.kinds import JobKind

PROMPT = {"prompt": "go"}
# A value for each field a kind can refuse.
GIVEN: dict[str, Any] = {
    "system": "be brief",
    "needs_approval": ["run_shell"],
    "scope": [{"host": "example.com", "ports": [443]}],
}


def test_the_kinds_the_api_takes_are_the_kinds_the_store_knows() -> None:
    assert set(get_args(JobSubmission.model_fields["kind"].annotation)) == set(JobKind)


def test_a_submission_without_a_kind_is_an_agent_job() -> None:
    assert JobSubmission.model_validate(PROMPT).kind == "agent"


def test_the_kind_is_kept_out_of_the_stored_spec() -> None:
    submission = JobSubmission.model_validate({**PROMPT, "kind": "claude_code"})
    assert submission.kind == "claude_code"
    assert submission.spec() == {"prompt": "go", "files": {}}


@pytest.mark.parametrize("kind", ["robot", "Agent", "", 1, None])
def test_an_unknown_kind_is_refused(kind: object) -> None:
    with pytest.raises(ValidationError) as refused:
        JobSubmission.model_validate({**PROMPT, "kind": kind})
    assert [error["loc"] for error in refused.value.errors()] == [("kind",)]


@pytest.mark.parametrize("field", ["system", "needs_approval", "scope"])
def test_a_field_a_claude_code_job_does_not_use_is_refused_by_name(field: str) -> None:
    with pytest.raises(ValidationError) as refused:
        JobSubmission.model_validate({**PROMPT, "kind": "claude_code", field: GIVEN[field]})
    (error,) = refused.value.errors()
    assert f"{field} is refused for kind claude_code" in error["msg"]


def test_an_empty_list_of_gated_tools_is_refused_too() -> None:
    """Given at all is refused: the runtime gates none of the coding agent's tools."""
    with pytest.raises(ValidationError, match="needs_approval is refused for kind claude_code"):
        JobSubmission.model_validate({**PROMPT, "kind": "claude_code", "needs_approval": []})


def test_every_unused_field_is_named_when_several_are_given() -> None:
    with pytest.raises(ValidationError) as refused:
        JobSubmission.model_validate({**PROMPT, "kind": "claude_code", **GIVEN})
    message = refused.value.errors()[0]["msg"]
    assert all(f"{field} is refused" in message for field in GIVEN)


def test_an_agent_job_takes_every_field() -> None:
    submission = JobSubmission.model_validate({**PROMPT, "kind": "agent", **GIVEN})
    assert submission.spec() == {
        "prompt": "go",
        "system": "be brief",
        "files": {},
        "needs_approval": ("run_shell",),
        "scope": ({"host": "example.com", "ports": (443,)},),
    }


@pytest.mark.parametrize("kind", ["agent", "claude_code"])
def test_the_fields_both_kinds_use_are_taken_for_both(kind: str) -> None:
    body = {
        **PROMPT,
        "kind": kind,
        "model": "some-model",
        "files": {"a.txt": "a"},
    }
    assert set(JobSubmission.model_validate(body).spec()) == {"prompt", "model", "files"}


def test_the_refused_fields_are_spec_fields() -> None:
    for fields in UNUSED_FIELDS.values():
        assert set(fields) <= set(JobSubmission.model_fields)


# Paths a kind keeps for itself


@pytest.mark.parametrize("path", [".home", ".runtime", ".home/.claude/x.jsonl", ".runtime/prompt"])
def test_a_reserved_path_is_refused_for_a_claude_code_job(path: str) -> None:
    with pytest.raises(ValidationError) as refused:
        JobSubmission.model_validate({**PROMPT, "kind": "claude_code", "files": {path: "x"}})
    (error,) = refused.value.errors()
    name = path.split("/")[0]
    assert f"files may not hold {name} or a path under it for kind claude_code" in error["msg"]


@pytest.mark.parametrize("path", [".homework", ".runtime.txt", "a/.home", "a/.runtime/x", "home"])
def test_a_path_that_only_looks_reserved_is_taken(path: str) -> None:
    body = {**PROMPT, "kind": "claude_code", "files": {path: "x"}}
    assert JobSubmission.model_validate(body).spec()["files"] == {path: "x"}


def test_an_agent_job_may_write_the_reserved_paths() -> None:
    files = {".home/a": "x", ".runtime": "y"}
    assert JobSubmission.model_validate({**PROMPT, "files": files}).spec()["files"] == files


def test_every_problem_is_named_when_a_field_and_paths_are_given() -> None:
    body = {
        **PROMPT,
        "kind": "claude_code",
        "scope": GIVEN["scope"],
        "files": {".runtime/a": "x", ".home/b": "y", "ok": "z"},
    }
    with pytest.raises(ValidationError) as refused:
        JobSubmission.model_validate(body)
    message = refused.value.errors()[0]["msg"]
    assert "scope is refused" in message
    assert "files may not hold .home" in message
    assert "files may not hold .runtime" in message


@pytest.mark.parametrize("model", ["-p", "--dangerously-skip-permissions"])
def test_a_model_that_starts_with_a_dash_is_refused_for_a_claude_code_job(model: str) -> None:
    with pytest.raises(ValidationError) as refused:
        JobSubmission.model_validate({**PROMPT, "kind": "claude_code", "model": model})
    (error,) = refused.value.errors()
    assert "model may not start with '-' for kind claude_code" in error["msg"]


def test_a_dash_inside_a_model_is_taken_and_an_agent_job_may_start_with_one() -> None:
    body = {**PROMPT, "kind": "claude_code", "model": "claude-x-1"}
    assert JobSubmission.model_validate(body).spec()["model"] == "claude-x-1"
    assert JobSubmission.model_validate({**PROMPT, "model": "-x"}).spec()["model"] == "-x"


def test_the_reserved_paths_are_single_names() -> None:
    for names in RESERVED_PATHS.values():
        assert all("/" not in name and name not in (".", "..") for name in names)


# Skills


def claude_code_skills(skills: object) -> dict[str, Any]:
    return {**PROMPT, "kind": "claude_code", "skills": skills}


def test_a_claude_code_job_names_its_skills_and_keeps_the_prompt_as_its_input() -> None:
    body = claude_code_skills(["hello", "app-builder", "a1-b2", "x" * 64])
    assert JobSubmission.model_validate(body).spec() == {
        "prompt": "go",
        "files": {},
        "skills": ("hello", "app-builder", "a1-b2", "x" * 64),
    }


@pytest.mark.parametrize(
    "name",
    [
        "../x",
        "a/b",
        ".",
        "..",
        "A",
        "Hello",
        "a--b",
        "-a",
        "a-",
        "a_b",
        "a.b",
        "",
        "x" * 65,
        "hello\n",
        "é",
    ],
)
def test_a_skill_name_out_of_the_specifications_form_is_refused(name: str) -> None:
    with pytest.raises(ValidationError) as refused:
        JobSubmission.model_validate(claude_code_skills([name]))
    assert {error["loc"][0] for error in refused.value.errors()} == {"skills"}


@pytest.mark.parametrize("skills", [[], [f"s{n}" for n in range(17)], "hello", [1]])
def test_a_list_of_skills_out_of_bounds_or_not_names_is_refused(skills: object) -> None:
    with pytest.raises(ValidationError) as refused:
        JobSubmission.model_validate(claude_code_skills(skills))
    assert {error["loc"][0] for error in refused.value.errors()} == {"skills"}


def test_sixteen_skills_are_taken() -> None:
    names = [f"s{n}" for n in range(16)]
    assert JobSubmission.model_validate(claude_code_skills(names)).spec()["skills"] == tuple(names)


def test_a_skill_named_twice_is_refused() -> None:
    with pytest.raises(ValidationError, match="skills name a skill more than once"):
        JobSubmission.model_validate(claude_code_skills(["hello", "other", "hello"]))


@pytest.mark.parametrize("kind", [{}, {"kind": "agent"}])
def test_skills_are_refused_for_an_agent_job(kind: dict[str, str]) -> None:
    with pytest.raises(ValidationError) as refused:
        JobSubmission.model_validate({**PROMPT, **kind, "skills": ["hello"]})
    (error,) = refused.value.errors()
    assert "skills is refused for kind agent: a skill needs a general agent kind" in error["msg"]


def test_a_job_without_skills_stores_no_skills() -> None:
    for kind in ("agent", "claude_code"):
        assert "skills" not in JobSubmission.model_validate({**PROMPT, "kind": kind}).spec()
