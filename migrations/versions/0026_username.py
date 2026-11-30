"""Identifiant de connexion distinct de l'adresse e-mail

Les comptes existants prennent leur e-mail actuel comme identifiant (connexion inchangée) ; l'e-mail devient
facultatif (contact), toujours unique s'il est renseigné.

Revision ID: 0026
Revises: 0025
Create Date: 2026-11-30
"""
import sqlalchemy as sa
from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("username", sa.String(254), nullable=True))
    op.execute("UPDATE users SET username = lower(email)")
    with op.batch_alter_table("users") as b:
        b.alter_column("username", existing_type=sa.String(254), nullable=False)
        b.create_unique_constraint("users_username_key", ["username"])
        b.alter_column("email", existing_type=sa.String(254), nullable=True)


def downgrade() -> None:
    # Retour arrière : un compte sans e-mail reprend son identifiant comme e-mail (la connexion reste possible).
    op.execute("UPDATE users SET email = username WHERE email IS NULL")
    with op.batch_alter_table("users") as b:
        b.alter_column("email", existing_type=sa.String(254), nullable=False)
        b.drop_constraint("users_username_key", type_="unique")
        b.drop_column("username")
