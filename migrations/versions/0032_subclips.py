"""Subclips virtuels (extrait IN/OUT d'un asset) et segment des envois « Send to »

Ajout seulement : table subclips ; colonnes facultatives de send_jobs (subclip_id, clip_in, clip_out, clip_title),
NULL pour les envois existants (média entier). Retour arrière : colonnes et table supprimées (les subclips créés
sont alors perdus ; les fichiers déjà livrés restent sur les stockages de playout).

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-04
"""
import sqlalchemy as sa
from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "subclips",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("tc_in", sa.Float(), nullable=False),
        sa.Column("tc_out", sa.Float(), nullable=False),
        sa.Column("created_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("asset_id", "tc_in", "tc_out", name="uq_subclips_asset_range"),
    )
    op.create_index("ix_subclips_asset_id", "subclips", ["asset_id"])
    with op.batch_alter_table("send_jobs") as b:
        b.add_column(sa.Column("subclip_id", sa.Uuid(), nullable=True))
        b.add_column(sa.Column("clip_in", sa.Float(), nullable=True))
        b.add_column(sa.Column("clip_out", sa.Float(), nullable=True))
        b.add_column(sa.Column("clip_title", sa.String(255), nullable=True))
        b.create_foreign_key("fk_send_jobs_subclip_id", "subclips", ["subclip_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    with op.batch_alter_table("send_jobs") as b:
        b.drop_constraint("fk_send_jobs_subclip_id", type_="foreignkey")
        for c in ("clip_title", "clip_out", "clip_in", "subclip_id"):
            b.drop_column(c)
    op.drop_index("ix_subclips_asset_id", table_name="subclips")
    op.drop_table("subclips")
