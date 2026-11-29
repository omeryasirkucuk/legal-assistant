"""Official instrument titles and resumable enumeration checkpoints."""

import sqlalchemy as sa
from alembic import op

revision = "d8cf49ba6a42"
down_revision = "b9d4f2a6c8e1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(r"""
        CREATE FUNCTION instrument_title_key(value text) RETURNS text
        LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
            SELECT btrim(regexp_replace(regexp_replace(regexp_replace(
                translate(lower(translate(value, 'Iİ', 'ıi')), 'ıâîû', 'iaiu'),
                '[^[:alnum:]]+', ' ', 'g'), '\mkanun[[:alnum:]]*', ' ', 'g'), ' +', ' ', 'g'))
        $$
    """)
    op.create_table(
        "instrument_registry",
        sa.Column("statute_id", sa.Text(), primary_key=True),
        sa.Column("number", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("gazette_date", sa.Date()),
        sa.Column("gazette_no", sa.Text()),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("registered_at", sa.DateTime()),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.create_index(
        "ix_instrument_registry_title",
        "instrument_registry", [sa.text("instrument_title_key(title) gin_trgm_ops")],
        postgresql_using="gin", postgresql_with={"fastupdate": "off"},
    )
    op.create_table(
        "instrument_registry_sync",
        sa.Column("kind", sa.Text(), primary_key=True),
        sa.Column("next_page", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("complete", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("synced_at", sa.DateTime(timezone=True)),
        sa.Column("published_through", sa.Date()),
    )


def downgrade() -> None:
    op.drop_table("instrument_registry_sync")
    op.drop_table("instrument_registry")
    op.execute("DROP FUNCTION instrument_title_key(text)")
