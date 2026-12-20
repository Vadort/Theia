"""Travaux média des workflows (transcodage, QC, copies, dépôt) ; clé d'original partageable (copie virtuelle)

Revision ID: 0041
Revises: 0040
Create Date: 2026-12-20
"""
import sqlalchemy as sa
from alembic import op

revision = "0041"
down_revision = "0040"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "workflow_media_jobs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("workflow_runs.id", ondelete="SET NULL")),
        sa.Column("step_id", sa.Uuid(), sa.ForeignKey("workflow_steps.id", ondelete="SET NULL")),
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("assets.id", ondelete="SET NULL")),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("progress", sa.Integer()),
        sa.Column("detail", sa.Text()),
        sa.Column("result", sa.JSON()),
        sa.Column("error", sa.Text()),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cleaned", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_workflow_media_jobs_status", "workflow_media_jobs", ["status", "created_at"])
    op.create_index("ix_workflow_media_jobs_run_id", "workflow_media_jobs", ["run_id"])
    # Copie virtuelle : plusieurs assets peuvent désigner le même fichier original.
    op.drop_constraint("assets_storage_key_key", "assets", type_="unique")
    op.create_index("ix_assets_storage_key", "assets", ["storage_key"])


def downgrade() -> None:
    # Échoue tant que des copies virtuelles existent (même fichier pour deux assets) : les supprimer d'abord.
    op.drop_index("ix_assets_storage_key", table_name="assets")
    op.create_unique_constraint("assets_storage_key_key", "assets", ["storage_key"])
    op.drop_index("ix_workflow_media_jobs_run_id", table_name="workflow_media_jobs")
    op.drop_index("ix_workflow_media_jobs_status", table_name="workflow_media_jobs")
    op.drop_table("workflow_media_jobs")
