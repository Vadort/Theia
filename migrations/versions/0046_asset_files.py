"""Fichiers liés à un média : fichiers annexes rattachés au média, fichiers de travail à supprimer avec lui

Revision ID: 0046
Revises: 0045
Create Date: 2026-12-22
"""
import sqlalchemy as sa
from alembic import op

revision = "0046"
down_revision = "0045"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("storage_companion_files") as t:
        t.add_column(sa.Column("asset_id", sa.Uuid(), nullable=True))
        t.add_column(sa.Column("size", sa.BigInteger(), nullable=True))
        t.add_column(sa.Column("mtime", sa.Float(), nullable=True))
        t.create_foreign_key("fk_storage_companion_asset", "assets", ["asset_id"], ["id"], ondelete="SET NULL")
    op.create_index("ix_storage_companion_files_asset_id", "storage_companion_files", ["asset_id"])
    op.add_column("workflow_media_jobs", sa.Column("discard", sa.Boolean(), nullable=False, server_default=sa.false()))
    # Fiche du média et suppression : travaux d'un média retrouvés sans parcourir toute la table.
    op.create_index("ix_workflow_media_jobs_asset_id", "workflow_media_jobs", ["asset_id"])


def downgrade() -> None:
    op.drop_index("ix_workflow_media_jobs_asset_id", table_name="workflow_media_jobs")
    op.drop_column("workflow_media_jobs", "discard")
    op.drop_index("ix_storage_companion_files_asset_id", table_name="storage_companion_files")
    with op.batch_alter_table("storage_companion_files") as t:
        t.drop_constraint("fk_storage_companion_asset", type_="foreignkey")
        t.drop_column("mtime")
        t.drop_column("size")
        t.drop_column("asset_id")
