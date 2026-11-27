"""stockages : surveillance (watch folder) et fichiers en attente de stabilité

Revision ID: 0018
Revises: 0017
Create Date: 2026-11-27
"""
import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Ajouts seulement : surveillance désactivée pour les stockages existants (comportement inchangé).
    op.add_column("storages", sa.Column("watch_enabled", sa.Boolean(), nullable=False, server_default="false"))
    op.add_column("storages", sa.Column("watch_interval_seconds", sa.Integer(), nullable=False, server_default="120"))
    op.add_column("storages", sa.Column("watch_since", sa.DateTime(timezone=True), nullable=True))
    op.add_column("storage_scans", sa.Column("pending", sa.Integer(), nullable=False, server_default="0"))
    op.create_table(
        "storage_pending_files",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("storage_id", sa.Uuid(), sa.ForeignKey("storages.id", ondelete="CASCADE"), nullable=False),
        sa.Column("path", sa.String(400), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("mtime", sa.Float(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.UniqueConstraint("storage_id", "path", name="uq_storage_pending_path"),
    )
    op.create_index("ix_storage_pending_files_storage_id", "storage_pending_files", ["storage_id"])


def downgrade() -> None:
    # Fichiers en attente : simple cache d'observations, reconstruit au prochain scan.
    op.drop_index("ix_storage_pending_files_storage_id", table_name="storage_pending_files")
    op.drop_table("storage_pending_files")
    op.drop_column("storage_scans", "pending")
    op.drop_column("storages", "watch_since")
    op.drop_column("storages", "watch_interval_seconds")
    op.drop_column("storages", "watch_enabled")
