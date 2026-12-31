"""Dossier « INGEST » des dépôts de l'agent (POST /folders/ingest) : un seul, avec les droits de « Médias »."""
import pytest
from sqlalchemy import func, select

from mam.models import Folder, FolderGrant, FolderRole, User
from mam.permissions import create_folder, default_folder


def count(Session):
    with Session() as s:
        return s.scalar(select(func.count()).select_from(Folder).where(func.lower(Folder.name) == "ingest"))


def test_created_once_under_medias_and_usable(ctx, auth_headers):
    client, _, Session, _ = ctx
    first = client.post("/folders/ingest", headers=auth_headers)
    assert first.status_code == 200 and first.json()["name"] == "INGEST" and "upload" in first.json()["rights"]
    assert {client.post("/folders/ingest", headers=auth_headers).json()["id"] for _ in range(5)} == {first.json()["id"]}
    assert count(Session) == 1
    with Session() as s:
        assert first.json()["parent_id"] == str(default_folder(s).id)
    assert first.json()["id"] in [f["id"] for f in client.get("/folders", headers=auth_headers).json()]


def test_api_token_with_upload_only(ctx, auth_headers):
    client, _, Session, _ = ctx
    for scopes, expected in ((["read"], 403), (["upload"], 200)):
        token = client.post("/tokens", headers=auth_headers, json={"name": "agent", "scopes": scopes, "expires_in_days": 1}).json()["token"]
        assert client.post("/folders/ingest", headers={"Authorization": f"Bearer {token}"}).status_code == expected
        assert count(Session) == (expected == 200)


@pytest.mark.parametrize("name", ["INGEST", "Ingest"])
def test_existing_root_folder_is_used(ctx, auth_headers, name):
    client, _, Session, _ = ctx
    with Session() as s:
        folder = create_folder(s, name, None)
        s.flush()
        user = s.scalar(select(User).where(User.email == "tester@example.org"))
        s.add(FolderGrant(folder_id=folder.id, user_id=user.id, role=FolderRole.CONTRIBUTOR))
        s.commit()
        wanted = str(folder.id)
    assert client.post("/folders/ingest", headers=auth_headers).json()["id"] == wanted
    assert count(Session) == 1


def test_forbidden_folder_is_not_doubled(ctx, auth_headers):
    client, _, Session, _ = ctx
    with Session() as s:
        folder = create_folder(s, "INGEST", default_folder(s))
        s.flush()
        user = s.scalar(select(User).where(User.email == "tester@example.org"))
        s.add(FolderGrant(folder_id=folder.id, user_id=user.id, role=FolderRole.READER))
        s.commit()
    for _ in range(3):
        assert client.post("/folders/ingest", headers=auth_headers).status_code == 403
    assert count(Session) == 1


def test_two_agents_at_the_same_time(ctx, auth_headers, monkeypatch):
    """L'autre poste crée le dossier entre la lecture et l'écriture : on prend le sien."""
    from mam.api import folder_routes
    client, _, Session, _ = ctx
    real, seen = folder_routes.ingest_folder, []

    def late(db):
        rows, home = real(db)
        if not seen:
            seen.append(1)
            create_folder(db, "INGEST", home)
            db.commit()
            return [], home
        return rows, home
    monkeypatch.setattr(folder_routes, "ingest_folder", late)
    assert client.post("/folders/ingest", headers=auth_headers).status_code == 200
    assert count(Session) == 1
