"""Stockages déjà archivés : leurs médias arrivent dans Theia comme archivés (migrations)

Revision ID: 0064
Revises: 0063
Create Date: 2026-12-26
"""
import sqlalchemy as sa
from alembic import op

revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("storages", sa.Column("archived", sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade() -> None:
    op.drop_column("storages", "archived")
