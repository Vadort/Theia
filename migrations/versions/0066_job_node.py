"""Page Jobs : worker qui a fait le job (dérivés, envois « Send to », travaux des workflows)

Revision ID: 0066
Revises: 0065
Create Date: 2026-12-29
"""
import sqlalchemy as sa
from alembic import op

revision = "0066"
down_revision = "0065"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("derivatives", "send_jobs", "workflow_media_jobs"):
        op.add_column(table, sa.Column("node", sa.String(128), nullable=True))


def downgrade() -> None:
    for table in ("workflow_media_jobs", "send_jobs", "derivatives"):
        op.drop_column(table, "node")
