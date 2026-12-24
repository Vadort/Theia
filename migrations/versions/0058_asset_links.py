"""Assets liés : projets de montage (Premiere Pro, After Effects, DaVinci Resolve…) reliés à leurs médias

Revision ID: 0058
Revises: 0057
Create Date: 2026-12-24
"""
import sqlalchemy as sa
from alembic import op

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "asset_links",
        sa.Column("document_id", sa.Uuid(), sa.ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("media_id", sa.Uuid(), sa.ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("auto", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("path", sa.String(1024)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_asset_links_media_id", "asset_links", ["media_id"])


def downgrade() -> None:
    op.drop_table("asset_links")
