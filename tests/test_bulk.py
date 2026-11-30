"""Opérations groupées : suppression de plusieurs médias (droits par dossier appliqués à chaque élément, réussite
partielle détaillée, aucune fuite d'existence) et de plusieurs comptes (garde-fous du compte courant et du dernier
administrateur, accès réservé aux sessions administrateur)."""
import uuid

import pytest

from mam.auth import hash_password
from mam.models import Asset, AssetStatus, AuditEvent, FolderGrant, FolderRole, User
from mam.permissions import create_folder

PW = "mot de passe solide 2026"


def headers(client, username):
    r = client.post("/auth/login", json={"username": username, "password": PW})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture
def world(ctx):
    client, _, Session, _ = ctx
    with Session() as s:
        people = {n: User(username=n, password_hash=hash_password(PW), is_active=True, is_admin=(n == "chef"))
                  for n in ("chef", "monteur", "lecteur")}
        s.add_all(people.values())
        s.flush()
        folders = {n: create_folder(s, n, None) for n in ("gere", "lu", "prive")}
        s.add_all([FolderGrant(folder_id=folders["gere"].id, user_id=people["monteur"].id, role=FolderRole.MANAGER),
                   FolderGrant(folder_id=folders["lu"].id, user_id=people["monteur"].id, role=FolderRole.READER)])
        assets = {}
        for name, folder in (("a1", "gere"), ("a2", "gere"), ("b1", "lu"), ("c1", "prive")):
            a = Asset(title=name, filename=f"{name}.mp4", mime_type="video/mp4", size_bytes=1, folder_id=folders[folder].id,
                      storage_key=f"originals/{uuid.uuid4()}", status=AssetStatus.INDEXED)
            s.add(a)
            s.flush()
            assets[name] = a.id
        s.commit()
        ids = {n: u.id for n, u in people.items()}
    return client, Session, assets, ids


def test_bulk_asset_delete_applies_rights_to_each_item(world):
    client, Session, assets, _ = world
    h = headers(client, "monteur")
    unknown = uuid.uuid4()
    body = {"ids": [str(assets[n]) for n in ("a1", "a2", "b1", "c1")] + [str(unknown), str(assets["a1"])]}   # doublon
    r = client.post("/assets/delete", headers=h, json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["requested"] == 5 and set(out["succeeded"]) == {str(assets["a1"]), str(assets["a2"])}
    failed = {f["id"]: f["status"] for f in out["failed"]}
    assert failed == {str(assets["b1"]): 403, str(assets["c1"]): 404, str(unknown): 404}      # privé : non révélé
    with Session() as s:
        assert {a.title for a in s.query(Asset)} == {"b1", "c1"}
        assert s.query(AuditEvent).filter_by(action="asset_deleted").count() == 2


def test_bulk_asset_delete_limits_and_scopes(world):
    client, _, assets, _ = world
    h = headers(client, "chef")
    assert client.post("/assets/delete", headers=h, json={"ids": []}).status_code == 422
    assert client.post("/assets/delete", headers=h, json={"ids": [str(uuid.uuid4())] * 201}).status_code == 422
    assert client.post("/assets/delete", json={"ids": [str(assets["a1"])]}).status_code == 401
    tok = client.post("/tokens", headers=h, json={"name": "lecture", "scopes": ["read"], "expires_in_days": 1}).json()["token"]
    r = client.post("/assets/delete", headers={"Authorization": f"Bearer {tok}"}, json={"ids": [str(assets["a1"])]})
    assert r.status_code == 403                                                   # permission « delete » absente


def test_bulk_asset_delete_admin_deletes_all(world):
    client, Session, assets, _ = world
    r = client.post("/assets/delete", headers=headers(client, "chef"), json={"ids": [str(i) for i in assets.values()]})
    assert r.status_code == 200 and len(r.json()["succeeded"]) == 4 and r.json()["failed"] == []
    with Session() as s:
        assert s.query(Asset).count() == 0


def test_bulk_user_delete_with_guards(world):
    client, Session, _, ids = world
    h = headers(client, "chef")
    body = {"ids": [str(ids["monteur"]), str(ids["chef"]), str(ids["lecteur"]), str(uuid.uuid4())]}
    out = client.post("/users/delete", headers=h, json=body).json()
    assert set(out["succeeded"]) == {str(ids["monteur"]), str(ids["lecteur"])}
    failed = {f["id"]: (f["status"], f["detail"]) for f in out["failed"]}
    assert failed[str(ids["chef"])] == (400, "impossible de supprimer son propre compte")
    assert sorted(s for s, _ in failed.values()) == [400, 404]
    with Session() as s:
        assert [u.username for u in s.query(User)] == ["chef"]


def test_bulk_user_delete_keeps_one_active_admin(world):
    client, Session, _, ids = world
    with Session() as s:
        for n in ("a2", "a3"):
            s.add(User(username=n, password_hash=hash_password(PW), is_active=True, is_admin=True))
        s.commit()
        admins = [u.id for u in s.query(User).filter(User.username.in_(("a2", "a3")))]
    # Les deux autres administrateurs sont supprimés : le compte courant (administrateur actif) reste.
    out = client.post("/users/delete", headers=headers(client, "chef"), json={"ids": [str(i) for i in admins]}).json()
    assert len(out["succeeded"]) == 2
    with Session() as s:
        assert s.query(User).filter_by(is_admin=True, is_active=True).count() == 1


def test_bulk_user_delete_admin_session_only(world):
    client, _, _, ids = world
    assert client.post("/users/delete", headers=headers(client, "monteur"), json={"ids": [str(ids["lecteur"])]}).status_code == 403
    tok = client.post("/tokens", headers=headers(client, "chef"), json={"name": "u", "scopes": ["users"], "expires_in_days": 1}).json()["token"]
    r = client.post("/users/delete", headers={"Authorization": f"Bearer {tok}"}, json={"ids": [str(ids["lecteur"])]})
    assert r.status_code == 403                                                   # suppression : session exigée
