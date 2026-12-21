"""Briques « Archiver » / « Restaurer » : emplacement de l'original archivé (destination distante ou stockage SMB/NFS)

Revision ID: 0044
Revises: 0043
Create Date: 2026-12-22
"""
import sqlalchemy as sa
from alembic import op

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("assets", sa.Column("archive", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("assets", "archive")
