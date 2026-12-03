"""Job kinds: which runner a job needs. Pure logic, no database."""

from enum import StrEnum


class JobKind(StrEnum):
    # The runtime's own agent loop.
    AGENT = "agent"
    # A coding agent in one container for the whole job (ADR 0042).
    CLAUDE_CODE = "claude_code"


# The kinds a worker claims when its settings name none.
DEFAULT_KINDS: tuple[JobKind, ...] = (JobKind.AGENT,)
