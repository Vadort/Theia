"""assets.custom_metadata (métadonnées personnalisées clé/valeur)

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-25
"""
import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Ajout seul, nullable : aucune donnée existante modifiée.
    op.add_column("assets", sa.Column("custom_metadata", sa.JSON(), nullable=True))


def downgrade() -> None:
    # Attention : supprime les métadonnées personnalisées saisies (faire une sauvegarde avant).
    op.drop_column("assets", "custom_metadata")
