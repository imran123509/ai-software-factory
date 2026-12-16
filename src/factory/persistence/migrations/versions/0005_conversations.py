"""Several agent conversations per attempt.

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("llm_call", sa.Column("agent", sa.String(length=64), nullable=True))
    # Each existing attempt held one conversation: its task's role (the verifier's is the
    # compliance reviewer's). The table is append-only, so the trigger is lifted for this one
    # backfill; the whole migration is one transaction.
    op.execute("ALTER TABLE llm_call DISABLE TRIGGER llm_call_append_only")
    op.execute(
        "UPDATE llm_call SET agent = CASE task.role WHEN 'verifier' THEN 'compliance' "
        "ELSE task.role END FROM attempt, task "
        "WHERE attempt.id = llm_call.attempt_id AND task.id = attempt.task_id"
    )
    op.execute("ALTER TABLE llm_call ENABLE TRIGGER llm_call_append_only")
    op.alter_column("llm_call", "agent", nullable=False)
    op.drop_constraint(op.f("uq_llm_call_attempt_id_seq"), "llm_call", type_="unique")
    op.create_unique_constraint(
        op.f("uq_llm_call_attempt_id_agent_seq"), "llm_call", ["attempt_id", "agent", "seq"]
    )


def downgrade() -> None:
    # The old schema holds one conversation per attempt. Model calls are records of money
    # spent and are never deleted to make them fit; the constraint fails instead, and the
    # whole downgrade rolls back.
    op.drop_constraint(op.f("uq_llm_call_attempt_id_agent_seq"), "llm_call", type_="unique")
    op.create_unique_constraint(
        op.f("uq_llm_call_attempt_id_seq"), "llm_call", ["attempt_id", "seq"]
    )
    op.drop_column("llm_call", "agent")
