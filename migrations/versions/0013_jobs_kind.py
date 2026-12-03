"""Give every job a kind: which runner it needs.

Revision: 0013
Revises: 0012

A job without one is `agent`, the runtime's own agent loop. A worker claims
only the kinds it runs. The app role may insert the column and not update
it: nothing changes a job's kind once it is stored.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | None = None
depends_on: str | None = None

APP_ROLE = "runtime_app"
CONDITION = "kind IN ('agent', 'claude_code')"


def upgrade() -> None:
    # A constant default: Postgres adds the column without rewriting the
    # table, and every existing row reads `agent`.
    op.add_column("jobs", sa.Column("kind", sa.Text(), nullable=False, server_default="agent"))
    op.create_check_constraint("jobs_kind_valid", "jobs", CONDITION)
    op.execute(f"GRANT INSERT (kind) ON jobs TO {APP_ROLE}")


def downgrade() -> None:
    # Without the column, an older worker would run such a job as `agent`.
    # Said here by name, before the drop would lose it silently. The lock is
    # the one the drop takes, taken before the count: no job can be stored
    # between the two.
    op.execute("LOCK TABLE jobs IN ACCESS EXCLUSIVE MODE")
    others = op.get_bind().scalar(sa.text("SELECT count(*) FROM jobs WHERE kind <> 'agent'"))
    if others:
        raise RuntimeError(
            f"cannot downgrade below 0013: {others} jobs are of a kind other than agent,"
            " which an older schema cannot hold"
        )
    # Dropping the column also drops its check and its grant.
    op.drop_column("jobs", "kind")
