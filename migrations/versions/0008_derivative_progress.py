"""derivatives.progress

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-25
"""
import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Ajout seul, nullable : aucune donnée existante modifiée.
    op.add_column("derivatives", sa.Column("progress", sa.SmallInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("derivatives", "progress")
