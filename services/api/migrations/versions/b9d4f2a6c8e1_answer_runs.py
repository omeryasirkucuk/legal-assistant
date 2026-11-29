"""Answer runs: persistent progress for answers that outlive the HTTP connection.

Revision ID: b9d4f2a6c8e1
Revises: c4e7a2b9d1f5
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b9d4f2a6c8e1"
down_revision = "c4e7a2b9d1f5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "answer_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("chat_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("chats.id", ondelete="CASCADE"), nullable=False),
        sa.Column("message_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("phase", sa.String(length=40), nullable=True),
        sa.Column("power", sa.String(length=16), nullable=True),
        sa.Column("text_so_far", sa.Text(), nullable=False, server_default=""),
        sa.Column("steps", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("events", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("owner", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.create_index("ix_answer_runs_chat_id", "answer_runs", ["chat_id"])
    op.create_index("ix_answer_runs_status", "answer_runs", ["status"])


def downgrade() -> None:
    op.drop_index("ix_answer_runs_status", table_name="answer_runs")
    op.drop_index("ix_answer_runs_chat_id", table_name="answer_runs")
    op.drop_table("answer_runs")
