"""dérivés : mode d'encodage du job (NVENC NVIDIA ou mode actuel sans GPU, bascule éventuelle)

Revision ID: 0017
Revises: 0016
Create Date: 2026-11-27
"""
import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Ajout seulement : colonne nullable (jobs existants : mode non enregistré).
    op.add_column("derivatives", sa.Column("encoder", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("derivatives", "encoder")
