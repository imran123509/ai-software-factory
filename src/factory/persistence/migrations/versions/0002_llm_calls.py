"""llm calls

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


CLASSES = (
    "transient",
    "infrastructure",
    "gate",
    "merge_conflict",
    "spec_conflict",
    "refusal",
    "budget",
)


def _failure_class_check(values: tuple[str, ...]) -> str:
    return "failure_class IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    op.create_table(
        "llm_call",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("attempt_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("input_messages", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("response_message", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("stop_reason", sa.String(length=32), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=False),
        sa.Column("cache_write_tokens", sa.Integer(), nullable=False),
        sa.Column("cost_usd", sa.Numeric(precision=12, scale=6), nullable=False),
        sa.Column("cost_estimated", sa.Boolean(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("provider_request_id", sa.String(length=100), nullable=True),
        sa.Column("input_transformations", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id"], ["attempt.id"], name=op.f("fk_llm_call_attempt_id_attempt")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_llm_call")),
        sa.UniqueConstraint("attempt_id", "seq", name=op.f("uq_llm_call_attempt_id_seq")),
    )
    op.create_index(op.f("ix_llm_call_attempt_id"), "llm_call", ["attempt_id"], unique=False)
    # A transcript that can be rewritten cannot be trusted for replay.
    op.execute(
        "CREATE TRIGGER llm_call_append_only BEFORE UPDATE OR DELETE ON llm_call "
        "FOR EACH ROW EXECUTE FUNCTION reject_change()"
    )
    op.drop_constraint(op.f("ck_attempt_failure_class"), "attempt", type_="check")
    op.create_check_constraint(
        op.f("ck_attempt_failure_class"),
        "attempt",
        _failure_class_check((*CLASSES, "configuration")),
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_attempt_failure_class"), "attempt", type_="check")
    op.create_check_constraint(
        op.f("ck_attempt_failure_class"), "attempt", _failure_class_check(CLASSES)
    )
    op.execute("DROP TRIGGER llm_call_append_only ON llm_call")
    op.drop_index(op.f("ix_llm_call_attempt_id"), table_name="llm_call")
    op.drop_table("llm_call")
