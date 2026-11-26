"""stockages : indexation en pause (plus de scan automatique, scan en cours arrêté)

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-26
"""
import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Ajout seulement (défaut : indexation active, comportement inchangé). Un scan peut désormais finir « cancelled ».
    op.add_column("storages", sa.Column("scan_paused", sa.Boolean(), nullable=False, server_default="false"))


def downgrade() -> None:
    op.execute("UPDATE storage_scans SET status = 'failed', error = 'indexation interrompue (mise en pause)' "
               "WHERE status = 'cancelled'")
    op.drop_column("storages", "scan_paused")
