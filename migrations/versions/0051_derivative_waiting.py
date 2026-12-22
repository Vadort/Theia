"""Dérivé en attente d'une place FFmpeg (affichage de la page Jobs)

Revision ID: 0051
Revises: 0050
Create Date: 2026-12-22
"""
import sqlalchemy as sa
from alembic import op

revision = "0051"
down_revision = "0050"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("derivatives", sa.Column("waiting", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.drop_column("derivatives", "waiting")
