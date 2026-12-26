"""Double authentification (TOTP) et connexion d'entreprise (OpenID Connect)

Revision ID: 0065
Revises: 0064
Create Date: 2026-12-26
"""
import sqlalchemy as sa
from alembic import op

revision = "0065"
down_revision = "0064"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("totp_secret", sa.Text(), nullable=True))
    op.add_column("users", sa.Column("totp_enabled_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("totp_last_step", sa.BigInteger(), nullable=True))
    op.add_column("users", sa.Column("totp_recovery", sa.JSON(), nullable=True))
    op.add_column("users", sa.Column("oidc_subject", sa.String(64), nullable=True))
    op.create_unique_constraint("uq_users_oidc_subject", "users", ["oidc_subject"])
    op.add_column("sessions", sa.Column("mfa_pending", sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade() -> None:
    op.drop_column("sessions", "mfa_pending")
    op.drop_constraint("uq_users_oidc_subject", "users", type_="unique")
    for name in ("oidc_subject", "totp_recovery", "totp_last_step", "totp_enabled_at", "totp_secret"):
        op.drop_column("users", name)
