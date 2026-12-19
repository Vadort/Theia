"""version des droits : validité du cache des droits par dossier (mam.rights_cache)

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-19
"""
import sqlalchemy as sa
from alembic import op

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("rights_version",
                    sa.Column("id", sa.Integer(), primary_key=True),
                    sa.Column("version", sa.BigInteger(), nullable=False, server_default="0"))
    op.execute("INSERT INTO rights_version (id, version) VALUES (1, 0)")


def downgrade() -> None:
    op.drop_table("rights_version")
