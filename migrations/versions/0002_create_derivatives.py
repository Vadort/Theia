"""create derivatives table

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-24
"""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "derivatives",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.Enum("thumbnail", "proxy", name="derivative_kind"), nullable=False),
        sa.Column("status", sa.Enum("pending", "processing", "ready", "failed", name="derivative_status"),
                  nullable=False, server_default="pending"),
        sa.Column("format", sa.String(32), nullable=False),
        sa.Column("storage_key", sa.String(512), nullable=False, unique=True),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("asset_id", "kind", name="uq_derivatives_asset_kind"),
    )
    op.create_index("ix_derivatives_asset_id", "derivatives", ["asset_id"])
    op.create_index("ix_derivatives_status", "derivatives", ["status"])


def downgrade() -> None:
    op.drop_table("derivatives")
    sa.Enum(name="derivative_status").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="derivative_kind").drop(op.get_bind(), checkfirst=True)
