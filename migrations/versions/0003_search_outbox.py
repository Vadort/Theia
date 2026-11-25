"""asset version and search_outbox

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-24
"""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("assets", sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
    op.create_table(
        "search_outbox",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_search_outbox_asset_id", "search_outbox", ["asset_id"])
    op.create_index("ix_search_outbox_available_at", "search_outbox", ["available_at"])
    # Les assets existants devront être indexés une première fois.
    op.execute("INSERT INTO search_outbox (asset_id) SELECT id FROM assets")


def downgrade() -> None:
    op.drop_table("search_outbox")
    op.drop_column("assets", "version")
