"""Marqueurs du lecteur (brique « Marqueurs »), pièces jointes des médias (rapport de workflow), workflows sur un subclip

Revision ID: 0042
Revises: 0041
Create Date: 2026-12-21
"""
import sqlalchemy as sa
from alembic import op

revision = "0042"
down_revision = "0041"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "asset_markers",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("tc", sa.Float(), nullable=False),
        sa.Column("duration", sa.Float()),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("label", sa.String(255), nullable=False),
        sa.Column("source", sa.String(255)),
        sa.Column("workflow_id", sa.Uuid(), sa.ForeignKey("workflows.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_asset_markers_asset_id", "asset_markers", ["asset_id"])
    op.create_table(
        "asset_attachments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("storage_key", sa.String(512), nullable=False),
        sa.Column("mime_type", sa.String(100), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("source", sa.String(255)),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("workflow_runs.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_asset_attachments_asset_id", "asset_attachments", ["asset_id"])
    # Exécution d'un workflow sur un subclip (segment copié au lancement).
    op.add_column("workflow_runs", sa.Column("subclip_id", sa.Uuid(), sa.ForeignKey("subclips.id", ondelete="SET NULL")))
    op.add_column("workflow_runs", sa.Column("subclip_title", sa.String(255)))
    op.add_column("workflow_runs", sa.Column("clip_in", sa.Float()))
    op.add_column("workflow_runs", sa.Column("clip_out", sa.Float()))


def downgrade() -> None:
    for col in ("clip_out", "clip_in", "subclip_title", "subclip_id"):
        op.drop_column("workflow_runs", col)
    op.drop_index("ix_asset_attachments_asset_id", table_name="asset_attachments")
    op.drop_table("asset_attachments")
    op.drop_index("ix_asset_markers_asset_id", table_name="asset_markers")
    op.drop_table("asset_markers")
