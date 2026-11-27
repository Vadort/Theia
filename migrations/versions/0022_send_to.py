"""« Send to » : étiquettes des stockages (ply = playout) et envois vers un stockage de playout

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-28
"""
import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("storages", sa.Column("tags", sa.JSON(), nullable=False, server_default="[]"))
    op.create_table(
        "send_jobs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("storage_id", sa.Uuid(), sa.ForeignKey("storages.id", ondelete="CASCADE"), nullable=False),
        sa.Column("storage_subdir", sa.String(200)),
        sa.Column("filename", sa.String(200), nullable=False),
        sa.Column("overwrite", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("detail", sa.Text()),
        sa.Column("source", sa.String(16)),
        sa.Column("source_label", sa.String(200)),
        sa.Column("bytes_total", sa.BigInteger()),
        sa.Column("bytes_done", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text()),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True)),
        sa.Column("created_by", sa.Uuid()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_send_jobs_asset_id", "send_jobs", ["asset_id"])
    op.create_index("ix_send_jobs_storage_id", "send_jobs", ["storage_id"])
    op.create_index("ix_send_jobs_status", "send_jobs", ["status"])
    op.create_index("ix_send_jobs_created_at", "send_jobs", ["created_at"])


def downgrade() -> None:
    op.drop_table("send_jobs")
    op.drop_column("storages", "tags")
