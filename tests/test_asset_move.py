"""Classement d'un asset dans un autre dossier (glisser-déposer) : droits sur les deux dossiers,
contrôlés par l'API ; index de recherche resynchronisé ; audit."""
import logging

import pytest
from sqlalchemy import select

from mam.auth import hash_password
from mam.models import Asset, AssetStatus, FolderGrant, FolderRole, SearchOutbox, User
from mam.permissions import create_folder

PASSWORD = "mot de passe solide"


@pytest.fixture
def world(ctx):
    """bob : Modification sur Projets (et donc Projets/À trier), Lecture seule sur Archives, rien sur Direction."""
    client, _, Session, _ = ctx
    with Session() as s:
        bob = User(email="bob@example.org", password_hash=hash_password(PASSWORD), is_active=True)
        s.add(bob)
        s.flush()
        projets = create_folder(s, "Projets", None)
        tri = create_folder(s, "À trier", projets)
        archives = create_folder(s, "Archives", None)
        direction = create_folder(s, "Direction", None)
        s.add_all([FolderGrant(folder_id=projets.id, user_id=bob.id, role=FolderRole.EDITOR),
                   FolderGrant(folder_id=archives.id, user_id=bob.id, role=FolderRole.READER)])
        assets = {}
        for name, folder in (("p", projets), ("a", archives), ("d", direction)):
            a = Asset(title=f"média {name}", filename=f"{name}.mp4", mime_type="video/mp4", size_bytes=1,
                      storage_key=f"o/{name}", folder_id=folder.id, status=AssetStatus.INDEXED)
            s.add(a)
            s.flush()
            assets[name] = a.id
        s.commit()
        s.execute(SearchOutbox.__table__.delete())  # on ne regarde que les écritures du déplacement
        s.commit()
        folders = {"projets": projets.id, "tri": tri.id, "archives": archives.id, "direction": direction.id}
    r = client.post("/auth/login", json={"email": "bob@example.org", "password": PASSWORD})
    return client, Session, {"Authorization": f"Bearer {r.json()['access_token']}"}, folders, assets


def move(client, headers, asset_id, folder_id):
    return client.post(f"/assets/{asset_id}/move", headers=headers, json={"folder_id": str(folder_id)})


def test_move_between_editable_folders(world, caplog):
    client, Session, h, folders, assets = world
    with Session() as s:
        version = s.get(Asset, assets["p"]).version
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        r = move(client, h, assets["p"], folders["tri"])
    assert r.status_code == 200 and r.json()["folder_id"] == str(folders["tri"])
    with Session() as s:
        moved = s.get(Asset, assets["p"])
        assert moved.folder_id == folders["tri"] and moved.version == version + 1
        assert assets["p"] in set(s.scalars(select(SearchOutbox.asset_id)))     # l'index suivra
    audit = [r for r in caplog.records if getattr(r, "action", None) == "asset_moved"]
    assert audit and audit[0].to_folder == str(folders["tri"]) and audit[0].from_folder == str(folders["projets"])
    # visible dans le nouveau dossier, plus dans l'ancien
    listed = lambda f: {a["id"] for a in client.get("/assets", headers=h, params={"folder_id": str(f)}).json()["items"]}  # noqa: E731
    assert str(assets["p"]) in listed(folders["tri"]) and str(assets["p"]) not in listed(folders["projets"])


def test_move_to_read_only_target_refused(world):
    client, Session, h, folders, assets = world
    r = move(client, h, assets["p"], folders["archives"])
    assert r.status_code == 403 and "edit" in r.json()["detail"]
    with Session() as s:
        assert s.get(Asset, assets["p"]).folder_id == folders["projets"]


def test_move_from_read_only_source_refused(world):
    client, _, h, folders, assets = world
    assert move(client, h, assets["a"], folders["projets"]).status_code == 403


def test_move_to_forbidden_or_unknown_target_hidden(world):
    client, _, h, folders, assets = world
    assert move(client, h, assets["p"], folders["direction"]).status_code == 404
    assert move(client, h, assets["p"], "00000000-0000-0000-0000-000000000000").status_code == 404
    assert move(client, h, assets["d"], folders["projets"]).status_code == 404        # asset non lisible


def test_move_to_same_folder_is_a_no_op(world):
    client, Session, h, folders, assets = world
    r = move(client, h, assets["p"], folders["projets"])
    assert r.status_code == 200
    with Session() as s:
        assert not list(s.scalars(select(SearchOutbox.asset_id)))


def test_move_requires_authentication_and_edit_scope(world):
    client, _, h, folders, assets = world
    assert client.post(f"/assets/{assets['p']}/move", json={"folder_id": str(folders["tri"])}).status_code == 401
    token = client.post("/tokens", headers=h, json={"name": "lecture", "scopes": ["read"], "expires_in_days": 1}).json()["token"]
    assert move(client, {"Authorization": f"Bearer {token}"}, assets["p"], folders["tri"]).status_code == 403
    assert client.post(f"/assets/{assets['p']}/move", headers=h, json={"folder_id": "pas-un-uuid"}).status_code == 422
