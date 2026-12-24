"""Médias ouverts par chacun (« Reprendre », sur l'accueil)

Revision ID: 0060
Revises: 0059
Create Date: 2026-12-24
"""
import sqlalchemy as sa
from alembic import op

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "asset_views",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("position_seconds", sa.Float()),
        sa.Column("viewed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    op.create_index("ix_asset_views_asset_id", "asset_views", ["asset_id"])
    # Traitements terminés aujourd'hui, compté à chaque actualisation de l'accueil.
    op.create_index("ix_derivatives_ready_updated", "derivatives", ["updated_at"],
                    postgresql_where=sa.text("status = 'ready'"), sqlite_where=sa.text("status = 'ready'"))


def downgrade() -> None:
    op.drop_index("ix_derivatives_ready_updated", table_name="derivatives")
    op.drop_table("asset_views")
