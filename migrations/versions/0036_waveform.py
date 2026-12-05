"""forme d'onde : dérivé « waveform » (crêtes audio du lecteur)

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-05
"""
from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Ajout seulement : nouvelle valeur d'énumération (PostgreSQL ; ailleurs le type est une chaîne).
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TYPE derivative_kind ADD VALUE IF NOT EXISTS 'waveform'")


def downgrade() -> None:
    # PostgreSQL ne retire pas une valeur d'énumération : on supprime seulement les dérivés « waveform »
    # (recalculables depuis le proxy) ; la valeur reste déclarée, sans effet.
    op.execute("DELETE FROM derivatives WHERE kind = 'waveform'")
