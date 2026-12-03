"""Stockages de playout autorisés pour « Send to », par utilisateur et par groupe

Ajout seulement : la règle d'avant (droit de dépôt sur le dossier du stockage) reste valable ; ces tables ajoutent
des destinations sans donner de droit sur le dossier. Retour arrière : tables supprimées.

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-03
"""
import sqlalchemy as sa
from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table, owner in (("user_send_targets", "users"), ("group_send_targets", "groups")):
        op.create_table(
            table,
            sa.Column(f"{owner[:-1]}_id", sa.Uuid(), sa.ForeignKey(f"{owner}.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("storage_id", sa.Uuid(), sa.ForeignKey("storages.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )


def downgrade() -> None:
    op.drop_table("group_send_targets")
    op.drop_table("user_send_targets")
