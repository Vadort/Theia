"""proxy en cours de création (ingest en direct) : état et segments HLS publiés

Revision ID: 0013
Revises: 0012
Create Date: 2026-11-26
"""
import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Ajouts seulement : colonnes nullables ou avec défaut (aucune donnée existante modifiée).
    op.add_column("ingest_recordings", sa.Column("live_status", sa.String(16), nullable=True))
    op.add_column("ingest_recordings", sa.Column("live_error", sa.Text(), nullable=True))
    op.add_column("ingest_recordings", sa.Column("live_segments", sa.JSON(), nullable=False, server_default="[]"))


def downgrade() -> None:
    op.drop_column("ingest_recordings", "live_segments")
    op.drop_column("ingest_recordings", "live_error")
    op.drop_column("ingest_recordings", "live_status")
