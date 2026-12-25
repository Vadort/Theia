"""Statistiques d'activité (ingéré, livré, stocké) et journal de diffusion du playout

Revision ID: 0062
Revises: 0061
Create Date: 2026-12-25
"""
import sqlalchemy as sa
from alembic import op

revision = "0062"
down_revision = "0061"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("activity_events", sa.Column("kind", sa.String(16), primary_key=True), sa.Column("ref_id", sa.Uuid(), primary_key=True),
                    sa.Column("month", sa.String(7), nullable=False), sa.Column("at", sa.DateTime(timezone=True), nullable=False),
                    sa.Column("folder_id", sa.Uuid()), sa.Column("folder", sa.String(255), nullable=False),
                    sa.Column("seconds", sa.Float(), nullable=False), sa.Column("bytes", sa.BigInteger(), nullable=False))
    op.create_index("ix_activity_events_month", "activity_events", ["month"])
    op.create_table("storage_days", sa.Column("day", sa.Date(), primary_key=True), sa.Column("folder", sa.String(255), primary_key=True),
                    sa.Column("assets", sa.Integer(), nullable=False), sa.Column("seconds", sa.Float(), nullable=False),
                    sa.Column("bytes", sa.BigInteger(), nullable=False))
    op.create_table("air_events", sa.Column("id", sa.Uuid(), primary_key=True), sa.Column("key", sa.String(64), nullable=False, unique=True),
                    sa.Column("channel", sa.String(100), nullable=False), sa.Column("house_id", sa.String(255)), sa.Column("title", sa.String(255)),
                    sa.Column("started_at", sa.DateTime(timezone=True), nullable=False), sa.Column("duration", sa.Float()),
                    sa.Column("status", sa.String(16), nullable=False), sa.Column("source", sa.String(400)),
                    sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("assets.id", ondelete="SET NULL")),
                    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))
    op.create_index("ix_air_events_started_at", "air_events", ["started_at"])
    op.create_index("ix_air_events_asset", "air_events", ["asset_id", "started_at"])


def downgrade() -> None:
    op.drop_table("air_events")
    op.drop_table("storage_days")
    op.drop_table("activity_events")
