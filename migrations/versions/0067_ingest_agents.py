"""Postes d'ingest : agents connus, leur activité, et origine des envois par morceaux

Revision ID: 0067
Revises: 0066
Create Date: 2026-12-31
"""
import sqlalchemy as sa
from alembic import op

revision = "0067"
down_revision = "0066"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ingest_agents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_id", sa.Uuid(), sa.ForeignKey("api_tokens.id", ondelete="SET NULL"), nullable=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("platform", sa.String(100), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("ip", sa.String(64), nullable=True),
        sa.Column("offloads", sa.JSON(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("killed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_ingest_agents_user_id", "ingest_agents", ["user_id"])
    op.add_column("chunked_uploads", sa.Column("agent_id", sa.Uuid(), nullable=True))
    op.create_foreign_key("fk_chunked_uploads_agent_id", "chunked_uploads", "ingest_agents", ["agent_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    op.drop_constraint("fk_chunked_uploads_agent_id", "chunked_uploads", type_="foreignkey")
    op.drop_column("chunked_uploads", "agent_id")
    op.drop_table("ingest_agents")
