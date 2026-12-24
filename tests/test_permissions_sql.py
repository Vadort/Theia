"""Forme SQL de la condition « dossier autorisé » : le type du paramètre décide si PostgreSQL convertit la liste une fois ou à chaque ligne."""
import uuid

from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from mam.models import Asset
from mam.permissions import in_folders


def test_folder_list_is_typed_once_not_cast_for_each_row():
    ids = [uuid.uuid4(), uuid.uuid4()]
    q = select(Asset.id).where(in_folders("postgresql", Asset.folder_id, ids)).compile(dialect=postgresql.psycopg.dialect())
    assert "::UUID[]" in str(q) and "CAST(" not in str(q)
    assert list(q.params.values()) == ["{" + ",".join(map(str, ids)) + "}"]
