"""Research cache: the research layer's result for independently asked questions.

Revision ID: c4e7a2b9d1f5
Revises: a3282fd12b90
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c4e7a2b9d1f5"
down_revision = "a3282fd12b90"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "research_cache",
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("statute_refs", postgresql.JSONB(), nullable=False),
        sa.Column("embedded", postgresql.JSONB(), nullable=False),
        sa.Column("trace", postgresql.JSONB(), nullable=False),
        sa.Column("hits", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.create_index("ix_research_cache_created_at", "research_cache", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_research_cache_created_at", table_name="research_cache")
    op.drop_table("research_cache")
