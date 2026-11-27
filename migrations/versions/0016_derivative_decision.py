"""dérivés : décision prise avant le traitement (format pivot conforme ou conversion nécessaire, critères)

Revision ID: 0016
Revises: 0015
Create Date: 2026-11-27
"""
import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Ajout seulement : colonne nullable (les jobs existants n'ont pas de décision enregistrée).
    op.add_column("derivatives", sa.Column("decision", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("derivatives", "decision")
