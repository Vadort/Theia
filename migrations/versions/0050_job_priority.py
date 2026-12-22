"""Priorité des jobs : workflows, traitements des médias et envois

Revision ID: 0050
Revises: 0049
Create Date: 2026-12-22
"""
import sqlalchemy as sa
from alembic import op

revision = "0050"
down_revision = "0049"
branch_labels = None
depends_on = None

TABLES = ("workflow_runs", "derivatives", "send_jobs")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("priority", sa.SmallInteger(), nullable=False, server_default="0"))


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_column(table, "priority")
