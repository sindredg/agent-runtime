"""The JSON bodies the API accepts and returns."""

from datetime import datetime
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from runtime.spec import JobSpec
from runtime.store.kinds import JobKind
from runtime.store.status import JobStatus
from runtime.store.steps import StepKind

# One week. A longer job is a mistake more often than a plan.
MAX_TIMEOUT_SECONDS = 7 * 24 * 3600
# The largest `seq` the steps table can hold. A larger value in a request
# is refused up front; the database would refuse it with an error.
MAX_SEQ = 2**31 - 1

# Spec fields a kind does not use, and why. A submission that gives one is
# refused, so a job never looks as if a field took effect.
UNUSED_FIELDS: dict[JobKind, dict[str, str]] = {
    JobKind.CLAUDE_CODE: {
        "system": "the coding agent writes its own system prompt",
        "needs_approval": "the runtime does not gate the coding agent's built-in tools",
    },
}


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
        unused = UNUSED_FIELDS.get(JobKind(self.kind), {})
        given = [name for name in unused if getattr(self, name) is not None]
        if given:
            raise ValueError(
                "; ".join(
                    f"{name} is refused for kind {self.kind}: {unused[name]}" for name in given
                )
            )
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
