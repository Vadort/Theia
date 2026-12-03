"""Droits sur les outils et les actions (mam.capabilities), par utilisateur et par groupe

Reprise de l'existant : chaque compte non administrateur reçoit les droits équivalents à son accès d'avant (vue Ingest
et Activité, actions sur les médias toujours soumises aux droits du dossier) ; rien ne change pour lui le jour de la
mise à jour. Les administrateurs ont tous les droits sans ligne dans ces tables.

Retour arrière : les deux tables sont supprimées ; l'application d'avant ne les utilise pas.

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-03
"""
import sqlalchemy as sa
from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None

# Copie figée de mam.capabilities.DEFAULT_CAPABILITIES au moment de la migration (le code peut évoluer).
DEFAULTS = ("activity.view", "assets.delete", "assets.download", "assets.send", "ingest.view", "jobs.remove", "jobs.retry")


def upgrade() -> None:
    op.create_table(
        "user_capabilities",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("capability", sa.String(64), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_table(
        "group_capabilities",
        sa.Column("group_id", sa.Uuid(), sa.ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("capability", sa.String(64), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    bind = op.get_bind()
    users = sa.table("users", sa.column("id", sa.Uuid()), sa.column("is_admin", sa.Boolean()))
    caps = sa.table("user_capabilities", sa.column("user_id", sa.Uuid()), sa.column("capability", sa.String()))
    rows = [{"user_id": uid, "capability": c}
            for (uid,) in bind.execute(sa.select(users.c.id).where(users.c.is_admin.is_(False))) for c in DEFAULTS]
    if rows:
        op.bulk_insert(caps, rows)


def downgrade() -> None:
    op.drop_table("group_capabilities")
    op.drop_table("user_capabilities")
