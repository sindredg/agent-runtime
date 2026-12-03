"""Job kinds: which runner a job needs. Pure logic, no database."""

from enum import StrEnum


class JobKind(StrEnum):
    # The runtime's own agent loop.
    AGENT = "agent"
    # A coding agent in a container of its own. No worker runs it yet.
    CLAUDE_CODE = "claude_code"


# The kinds a worker claims when its settings name none.
DEFAULT_KINDS: tuple[JobKind, ...] = (JobKind.AGENT,)
