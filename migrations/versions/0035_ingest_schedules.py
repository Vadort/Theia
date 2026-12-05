"""Planification des enregistrements SRT

Ajout seulement : table ingest_schedules (créneaux, répétitions, marges, titre, dossier, métadonnées) ; colonnes
ingest_recordings.schedule_id, occurrence_start, title, custom_metadata (lien entre un enregistrement et son créneau,
titre et métadonnées du média créé).
Retour arrière : table et colonnes supprimées (les planifications sont perdues ; médias et enregistrements conservés).

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-05
"""
import sqlalchemy as sa
from alembic import op

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ingest_schedules",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), sa.ForeignKey("ingest_sources.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("timezone", sa.String(64), server_default="UTC", nullable=False),
        sa.Column("repeat", sa.String(16), server_default="none", nullable=False),
        sa.Column("repeat_days", sa.JSON(), nullable=True),
        sa.Column("repeat_until", sa.Date(), nullable=True),
        sa.Column("pre_roll_seconds", sa.Integer(), server_default="0", nullable=False),
        sa.Column("post_roll_seconds", sa.Integer(), server_default="0", nullable=False),
        sa.Column("folder_id", sa.Uuid(), sa.ForeignKey("folders.id", ondelete="SET NULL"), nullable=True),
        sa.Column("custom_metadata", sa.JSON(), nullable=True),
        sa.Column("skipped", sa.JSON(), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_ingest_schedules_source_id", "ingest_schedules", ["source_id"])
    op.create_index("ix_ingest_schedules_starts_at", "ingest_schedules", ["starts_at"])
    op.add_column("ingest_recordings", sa.Column("schedule_id", sa.Uuid(), nullable=True))
    op.add_column("ingest_recordings", sa.Column("occurrence_start", sa.DateTime(timezone=True), nullable=True))
    op.add_column("ingest_recordings", sa.Column("title", sa.String(200), nullable=True))
    op.add_column("ingest_recordings", sa.Column("custom_metadata", sa.JSON(), nullable=True))
    op.create_index("ix_ingest_recordings_schedule_id", "ingest_recordings", ["schedule_id"])


def downgrade() -> None:
    op.drop_index("ix_ingest_recordings_schedule_id", "ingest_recordings")
    for col in ("custom_metadata", "title", "occurrence_start", "schedule_id"):
        op.drop_column("ingest_recordings", col)
    op.drop_index("ix_ingest_schedules_starts_at", "ingest_schedules")
    op.drop_index("ix_ingest_schedules_source_id", "ingest_schedules")
    op.drop_table("ingest_schedules")
