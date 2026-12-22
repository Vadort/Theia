"""Fichiers annexes écrits par Theia sur un stockage SMB/NFS (sous-titres, métadonnées, rapport…) : jamais indexés

Revision ID: 0045
Revises: 0044
Create Date: 2026-12-22
"""
import sqlalchemy as sa
from alembic import op

revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "storage_companion_files",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("storage_id", sa.Uuid(), sa.ForeignKey("storages.id", ondelete="CASCADE"), nullable=False),
        sa.Column("path", sa.String(1024), nullable=False),
        sa.Column("job_id", sa.Uuid()),
        sa.Column("written_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("storage_id", "path", name="uq_storage_companion_path"),
    )


def downgrade() -> None:
    op.drop_table("storage_companion_files")
