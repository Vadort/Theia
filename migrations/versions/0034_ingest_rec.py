"""REC / STOP des sources SRT : l'écoute reste active, l'enregistrement n'a lieu qu'à la demande

Ajout seulement : ingest_sources.rec_requested (REC armé), rec_requested_at, rec_requested_by. Valeur par défaut :
non armé. Changement de comportement voulu : une source SRT n'enregistre plus dès qu'un émetteur se connecte, mais
seulement entre REC et STOP (et, plus tard, pendant un créneau planifié).
Retour arrière : colonnes supprimées (aucun média ni enregistrement perdu).

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-05
"""
import sqlalchemy as sa
from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ingest_sources", sa.Column("rec_requested", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("ingest_sources", sa.Column("rec_requested_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("ingest_sources", sa.Column("rec_requested_by", sa.Uuid(), nullable=True))


def downgrade() -> None:
    op.drop_column("ingest_sources", "rec_requested_by")
    op.drop_column("ingest_sources", "rec_requested_at")
    op.drop_column("ingest_sources", "rec_requested")
