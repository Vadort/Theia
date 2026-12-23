"""Travaux des workflows et envois : date du prochain essai (attente pendant la panne d'un service, mam.outage)

Revision ID: 0054
Revises: 0053
Create Date: 2026-12-23
"""
import sqlalchemy as sa
from alembic import op

revision = "0054"
down_revision = "0053"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("workflow_media_jobs", "send_jobs"):
        op.add_column(table, sa.Column("retry_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    for table in ("send_jobs", "workflow_media_jobs"):
        op.drop_column(table, "retry_at")
