"""Déclencheur « Watch folder » des workflows : fichiers vus dans le dossier surveillé (stabilité, import, anti-doublon)

Revision ID: 0043
Revises: 0042
Create Date: 2026-12-21
"""
import sqlalchemy as sa
from alembic import op

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "workflow_watch_files",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("workflow_id", sa.Uuid(), sa.ForeignKey("workflows.id", ondelete="CASCADE"), nullable=False),
        sa.Column("storage_id", sa.Uuid(), nullable=False),
        sa.Column("path", sa.String(1024), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("mtime", sa.Float(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text()),
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("assets.id", ondelete="SET NULL")),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("workflow_runs.id", ondelete="SET NULL")),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workflow_id", "storage_id", "path", name="uq_workflow_watch_file"),
    )
    op.create_index("ix_workflow_watch_files_workflow_id", "workflow_watch_files", ["workflow_id"])


def downgrade() -> None:
    op.drop_index("ix_workflow_watch_files_workflow_id", table_name="workflow_watch_files")
    op.drop_table("workflow_watch_files")
