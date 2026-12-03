"""ID court des assets (« ID » dans l'interface)

6 caractères A-Z et 0-9, unique, attribué à chaque nouvel asset et recherchable. Les assets existants reçoivent un ID
tiré au hasard pendant la migration. Sous PostgreSQL, la colonne a aussi une valeur par défaut calculée par la base
(mam_new_asset_code) pour les insertions SQL directes ; l'application attribue elle-même l'ID (mam.models).

Retour arrière : la colonne est supprimée (les ID attribués sont perdus, rien d'autre).

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-03
"""
import secrets
import string

import sqlalchemy as sa
from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None

ALPHABET = string.ascii_uppercase + string.digits

PG_FUNCTION = """
CREATE OR REPLACE FUNCTION mam_new_asset_code() RETURNS varchar(6) LANGUAGE plpgsql VOLATILE AS $$
DECLARE
  alphabet constant text := 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789';
  candidate varchar(6);
BEGIN
  FOR attempt IN 1..20 LOOP
    candidate := '';
    FOR i IN 1..6 LOOP
      candidate := candidate || substr(alphabet, 1 + floor(random() * 36)::int, 1);
    END LOOP;
    IF NOT EXISTS (SELECT 1 FROM assets WHERE code = candidate) THEN
      RETURN candidate;
    END IF;
  END LOOP;
  RAISE EXCEPTION 'aucun ID d''asset libre après 20 tirages';
END $$;
"""


def upgrade() -> None:
    bind = op.get_bind()
    with op.batch_alter_table("assets") as b:
        b.add_column(sa.Column("code", sa.String(6), nullable=True))
    assets = sa.table("assets", sa.column("id", sa.Uuid()), sa.column("code", sa.String(6)))
    used: set[str] = set()
    for (asset_id,) in bind.execute(sa.select(assets.c.id)).all():
        code = "".join(secrets.choice(ALPHABET) for _ in range(6))
        while code in used:
            code = "".join(secrets.choice(ALPHABET) for _ in range(6))
        used.add(code)
        bind.execute(assets.update().where(assets.c.id == asset_id).values(code=code))
    with op.batch_alter_table("assets") as b:
        b.alter_column("code", existing_type=sa.String(6), nullable=False)
        b.create_unique_constraint("assets_code_key", ["code"])
    if bind.dialect.name == "postgresql":
        op.execute(PG_FUNCTION)
        op.alter_column("assets", "code", server_default=sa.text("mam_new_asset_code()"))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.alter_column("assets", "code", server_default=None)
        op.execute("DROP FUNCTION IF EXISTS mam_new_asset_code()")
    with op.batch_alter_table("assets") as b:
        b.drop_constraint("assets_code_key", type_="unique")
        b.drop_column("code")
