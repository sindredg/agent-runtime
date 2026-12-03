"""Allow the step kinds `container_started` and `container_ended`.

Revision: 0014
Revises: 0013

A `claude_code` job runs in one container for the whole job. Its worker
logs each start and end of that container as a step. A worker built before
these kinds cannot read such a log.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | None = None
depends_on: str | None = None

KINDS_BEFORE = (
    "kind IN ('model_request', 'model_response', 'tool_intent', 'tool_result',"
    " 'error', 'approval_requested', 'approval_given', 'approval_denied', 'status_changed',"
    " 'notification_sent', 'summary')"
)
KINDS_AFTER = (
    "kind IN ('model_request', 'model_response', 'tool_intent', 'tool_result',"
    " 'error', 'approval_requested', 'approval_given', 'approval_denied', 'status_changed',"
    " 'notification_sent', 'summary', 'container_started', 'container_ended')"
)


def _replace_kind_check(condition: str) -> None:
    # As in 0012: both statements run in one transaction, so the table is
    # never without the check.
    op.drop_constraint("steps_kind_valid", "steps", type_="check")
    op.create_check_constraint("steps_kind_valid", "steps", condition)


def upgrade() -> None:
    _replace_kind_check(KINDS_AFTER)


def downgrade() -> None:
    # The log is append-only and is never rewritten to fit an older schema.
    # Said here by name, before the check would refuse it less clearly. The
    # lock is the one the check's drop takes, taken before the count: no
    # step can be stored between the two.
    op.execute("LOCK TABLE steps IN ACCESS EXCLUSIVE MODE")
    held = op.get_bind().scalar(
        sa.text("SELECT count(*) FROM steps WHERE kind IN ('container_started', 'container_ended')")
    )
    if held:
        raise RuntimeError(
            f"cannot downgrade below 0014: the step log holds {held} container steps,"
            " which an older schema cannot hold"
        )
    _replace_kind_check(KINDS_BEFORE)
