"""Original restauré (repère « Restauré ») ; index de la liste des médias et de l'historique d'un média

Revision ID: 0059
Revises: 0058
Create Date: 2026-12-24

Mesure sur 100 000 médias : première page 179 → 26 ms, page 40 : 287 → 30 ms, historique d'une fiche 62 → 14 ms.
"""
import sqlalchemy as sa
from alembic import op

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("assets", sa.Column("restored_at", sa.DateTime(timezone=True)))
    op.create_index("ix_assets_created_at", "assets", ["created_at", "id"])
    op.create_index("ix_audit_events_target", "audit_events", ["target_id", "created_at"],
                    postgresql_where=sa.text("target_type = 'asset'"), sqlite_where=sa.text("target_type = 'asset'"))


def downgrade() -> None:
    op.drop_index("ix_audit_events_target", table_name="audit_events")
    op.drop_index("ix_assets_created_at", table_name="assets")
    op.drop_column("assets", "restored_at")
