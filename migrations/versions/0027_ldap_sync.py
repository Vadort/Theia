"""Synchronisation des utilisateurs depuis Active Directory / LDAP

Comptes synchronisés (origine, identifiant stable de l'annuaire, DN, absence), appartenances aux groupes créées
par la synchronisation (source), historique des exécutions. Les comptes existants restent « local ».

Revision ID: 0027
Revises: 0026
Create Date: 2026-11-30
"""
import sqlalchemy as sa
from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("users") as b:
        b.add_column(sa.Column("auth_source", sa.String(16), nullable=False, server_default="local"))
        b.add_column(sa.Column("external_id", sa.String(128), nullable=True))
        b.add_column(sa.Column("ldap_dn", sa.Text(), nullable=True))
        b.add_column(sa.Column("ldap_synced_at", sa.DateTime(timezone=True), nullable=True))
        b.add_column(sa.Column("ldap_missing_since", sa.DateTime(timezone=True), nullable=True))
        b.add_column(sa.Column("ldap_disabled", sa.Boolean(), nullable=False, server_default=sa.false()))
        b.create_unique_constraint("users_external_id_key", ["external_id"])
    with op.batch_alter_table("group_members") as b:
        b.add_column(sa.Column("source", sa.String(16), nullable=False, server_default="manual"))
    op.create_table(
        "ldap_sync_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("trigger", sa.String(16), nullable=False),
        sa.Column("requested_by", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        *[sa.Column(c, sa.Integer(), nullable=False, server_default="0")
          for c in ("found", "created", "updated", "unchanged", "missing", "disabled", "reactivated", "memberships")],
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("errors", sa.JSON(), nullable=True),
    )
    op.create_index("ix_ldap_sync_runs_started_at", "ldap_sync_runs", ["started_at"])


def downgrade() -> None:
    # Retour arrière : les comptes synchronisés restent (sans mot de passe utilisable : à réinitialiser par un
    # administrateur, ou à supprimer) ; l'historique des synchronisations est perdu.
    op.drop_index("ix_ldap_sync_runs_started_at", "ldap_sync_runs")
    op.drop_table("ldap_sync_runs")
    with op.batch_alter_table("group_members") as b:
        b.drop_column("source")
    with op.batch_alter_table("users") as b:
        b.drop_constraint("users_external_id_key", type_="unique")
        for c in ("ldap_disabled", "ldap_missing_since", "ldap_synced_at", "ldap_dn", "external_id", "auth_source"):
            b.drop_column(c)
