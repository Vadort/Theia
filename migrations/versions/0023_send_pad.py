"""« Send to » au profil PAD CST-RT-040 : avancement global, mode (copie ou transcodage) et rapport de conformité

Revision ID: 0023
Revises: 0022
Create Date: 2026-11-28
"""
import sqlalchemy as sa
from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("send_jobs", sa.Column("progress", sa.Integer()))
    op.add_column("send_jobs", sa.Column("mode", sa.String(16)))
    op.add_column("send_jobs", sa.Column("qc", sa.JSON()))


def downgrade() -> None:
    op.drop_column("send_jobs", "qc")
    op.drop_column("send_jobs", "mode")
    op.drop_column("send_jobs", "progress")
