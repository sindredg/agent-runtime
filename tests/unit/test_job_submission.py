"""The body of `POST /jobs`: a job's kind, and the spec fields each kind takes."""

from typing import Any, get_args

import pytest
from pydantic import ValidationError

from runtime.api.models import UNUSED_FIELDS, JobSubmission
from runtime.store.kinds import JobKind

PROMPT = {"prompt": "go"}
# A value for each field a kind can refuse.
GIVEN: dict[str, Any] = {"system": "be brief", "needs_approval": ["run_shell"]}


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


@pytest.mark.parametrize("field", ["system", "needs_approval"])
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
    }


@pytest.mark.parametrize("kind", ["agent", "claude_code"])
def test_the_fields_both_kinds_use_are_taken_for_both(kind: str) -> None:
    body = {
        **PROMPT,
        "kind": kind,
        "model": "some-model",
        "files": {"a.txt": "a"},
        "scope": [{"host": "example.com", "ports": [443]}],
    }
    assert set(JobSubmission.model_validate(body).spec()) == {"prompt", "model", "files", "scope"}


def test_the_refused_fields_are_spec_fields() -> None:
    for fields in UNUSED_FIELDS.values():
        assert set(fields) <= set(JobSubmission.model_fields)
