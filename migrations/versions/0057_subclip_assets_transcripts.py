"""Subclips : média enfant (fiche, proxy, vignette et métadonnées propres ; original partagé) ; transcriptions minutées

Revision ID: 0057
Revises: 0056
Create Date: 2026-12-24
"""
import sqlalchemy as sa
from alembic import op

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("assets", sa.Column("subclip_id", sa.Uuid()))
    op.create_foreign_key("fk_assets_subclip_id", "assets", "subclips", ["subclip_id"], ["id"], ondelete="CASCADE")
    op.create_unique_constraint("uq_assets_subclip_id", "assets", ["subclip_id"])
    op.create_table(
        "asset_transcripts",
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("language", sa.String(16)),
        sa.Column("segments", sa.JSON(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("file_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("asset_transcripts")
    # Les médias enfants n'ont pas de sens sans leur segment : retirés (l'original appartient au parent).
    op.execute("DELETE FROM assets WHERE subclip_id IS NOT NULL")
    op.drop_constraint("uq_assets_subclip_id", "assets", type_="unique")
    op.drop_constraint("fk_assets_subclip_id", "assets", type_="foreignkey")
    op.drop_column("assets", "subclip_id")
