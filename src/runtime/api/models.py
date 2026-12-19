"""The JSON bodies the API accepts and returns."""

from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from runtime.spec import JobSpec
from runtime.store.kinds import JobKind
from runtime.store.status import JobStatus
from runtime.store.steps import StepKind
from runtime.unknown_keys import refuse_unknown_keys

# One week. A longer job is a mistake more often than a plan.
MAX_TIMEOUT_SECONDS = 7 * 24 * 3600
# The largest `seq` the steps table can hold. A larger value in a request
# is refused up front; the database would refuse it with an error.
MAX_SEQ = 2**31 - 1

# Spec fields a kind does not use, and why. A submission that gives one is
# refused, so a job never looks as if a field took effect.
UNUSED_FIELDS: dict[JobKind, dict[str, str]] = {
    JobKind.AGENT: {
        "skills": "a skill needs a general agent kind, such as claude_code (ADR 0046)",
    },
    JobKind.CLAUDE_CODE: {
        "system": "the coding agent writes its own system prompt",
        "needs_approval": "the runtime does not gate the coding agent's built-in tools or its"
        " runtime tools",
        "scope": "the coding agent's container reaches only its worker's model port: a scope has"
        " nothing to open",
    },
}
# The start of a stored job's error when a worker finds a field its kind
# refuses.
SPEC_REFUSED = "the job's spec does not fit its kind: "
# Top-level names in the workspace a kind keeps for itself. A `files` path
# that is one of them, or under one, is refused for that kind.
RESERVED_PATHS: dict[JobKind, dict[str, str]] = {
    JobKind.CLAUDE_CODE: {
        ".home": "the coding agent's home directory",
        ".runtime": "the files the runtime hands the coding agent",
    },
}


def refused_model(kind: JobKind, model: str | None) -> list[str]:
    """A model name the kind cannot pass on as it is.

    The coding agent's command line would read a name that starts with `-`
    as a flag.
    """
    if kind is JobKind.CLAUDE_CODE and model is not None and model.startswith("-"):
        return [
            f"model may not start with '-' for kind {kind}: the coding agent reads it as a flag"
        ]
    return []


def refused_fields(kind: JobKind, spec: JobSpec) -> list[str]:
    """What the spec holds that the kind refuses, each with why. Empty when it fits.

    The API refuses a submission with one. A worker refuses a stored job with
    one: it reached the table another way.
    """
    unused = UNUSED_FIELDS.get(kind, {})
    problems = [
        f"{name} is refused for kind {kind}: {reason}"
        for name, reason in unused.items()
        if getattr(spec, name) is not None
    ]
    reserved = RESERVED_PATHS.get(kind, {})
    # Each path is already in its plain form: its first part is the name
    # at the top of the workspace.
    taken = sorted({PurePosixPath(path).parts[0] for path in spec.files} & set(reserved))
    problems += [
        f"files may not hold {name} or a path under it for kind {kind}: {reserved[name]}"
        for name in taken
    ]
    problems += refused_model(kind, spec.model)
    return problems


class JobSubmission(JobSpec):
    """The body of `POST /jobs`: the job spec plus its kind and limits.

    The kind and the limits are stored with the job, not in its spec.
    """

    # Which runner the job needs.
    kind: Literal["agent", "claude_code"] = "agent"

    # Left out, the API's configured default is used.
    # strict: JSON `true` or "500" is not a number here. The upper bound is
    # the largest value the column holds.
    token_budget: int | None = Field(default=None, ge=1, le=2**63 - 1, strict=True)
    # The job's deadline is this many seconds after submission.
    timeout_seconds: int | None = Field(default=None, ge=1, le=MAX_TIMEOUT_SECONDS, strict=True)

    @model_validator(mode="after")
    def _only_fields_the_kind_uses(self) -> Self:
        if problems := refused_fields(JobKind(self.kind), self):
            raise ValueError("; ".join(problems))
        return self

    def spec(self) -> dict[str, Any]:
        """The part that is stored as the job's spec."""
        return self.model_dump(
            exclude={"kind", "token_budget", "timeout_seconds"}, exclude_none=True
        )


class Answer(BaseModel):
    """The body of `POST /jobs/{id}/approve` and `/deny` (ADR 0012)."""

    model_config = ConfigDict(extra="forbid")

    # The `seq` of the `approval_requested` step that asked the question. An
    # answer counts only for that question. strict: "5" or 5.0 is not one.
    question: int = Field(ge=1, le=MAX_SEQ, strict=True)

    @model_validator(mode="before")
    @classmethod
    def _unknown_keys_as_one_error(cls, data: Any) -> Any:
        return refuse_unknown_keys(cls, data)


class JobView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    status: JobStatus
    kind: JobKind
    spec: dict[str, Any]
    token_budget: int
    tokens_used: int
    deadline: datetime
    not_before: datetime | None
    lease_owner: str | None
    lease_expires_at: datetime | None
    lease_epoch: int
    takeovers: int
    cancel_requested: bool
    error: str | None
    created_at: datetime


class StepView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    seq: int
    kind: StepKind
    payload: dict[str, Any]
    lease_epoch: int
    created_at: datetime


class StepList(BaseModel):
    steps: list[StepView]


class QuestionView(BaseModel):
    """What a job in `needs_approval` waits on. The call's input is in the job's steps."""

    model_config = ConfigDict(from_attributes=True)

    # The number an answer names (ADR 0012).
    seq: int
    tool: str | None
    reason: str | None


class JobSummaryView(BaseModel):
    """A job in the list: no spec and no lease, which `GET /jobs/{id}` returns."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    status: JobStatus
    kind: JobKind
    token_budget: int
    tokens_used: int
    deadline: datetime
    error: str | None
    created_at: datetime
    # Set only while the job waits in `needs_approval`.
    question: QuestionView | None


class JobList(BaseModel):
    jobs: list[JobSummaryView]


class ValidationProblem(BaseModel):
    """One reason a request was refused, and where in it."""

    # Path to the refused part: `body`, `query`, `path` or `header`, then names and indexes.
    loc: list[str | int]
    msg: str
    type: str


class ValidationAnswer(BaseModel):
    """The 422 for a refused body or parameter.

    `detail` lists the first errors, each text cut; `errors` counts them all.
    """

    detail: list[ValidationProblem]
    errors: int
