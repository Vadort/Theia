"""Trois niveaux d'accès par dossier — Interdit, Lecture seule, Modification — appliqués par l'API
sur toutes les routes : dossiers, recherche, fiche, fichiers des médias, jobs, dépôt, relances, suppression.

Arborescence de test (droits de « bob ») :
    Projets           Modification
    └── Projets/RH    Interdit (exception à l'héritage)
        └── Paie      (hérite d'Interdit)
    Archives          Lecture seule
    Direction         aucun droit attribué (= Interdit par défaut)
"""
import io
import logging

import pytest

from mam.auth import hash_password
from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, FolderGrant, FolderRole, User
from mam.permissions import AccessLevel, access_level, create_folder, role_level, Right

PASSWORD = "mot de passe solide"


@pytest.fixture
def tree(ctx):
    client, storage, Session, queue = ctx
    with Session() as s:
        admin = User(email="admin@example.org", password_hash=hash_password(PASSWORD), is_active=True, is_admin=True)
        bob = User(email="bob@example.org", password_hash=hash_password(PASSWORD), is_active=True, is_admin=False)
        s.add_all([admin, bob])
        s.flush()
        projets = create_folder(s, "Projets", None)
        rh = create_folder(s, "RH", projets)
        paie = create_folder(s, "Paie", rh)
        archives = create_folder(s, "Archives", None)
        direction = create_folder(s, "Direction", None)
        s.add_all([FolderGrant(folder_id=projets.id, user_id=bob.id, role=FolderRole.EDITOR),
                   FolderGrant(folder_id=rh.id, user_id=bob.id, role=FolderRole.NONE),
                   FolderGrant(folder_id=archives.id, user_id=bob.id, role=FolderRole.READER)])
        assets, jobs = {}, {}
        for name, folder in (("projets", projets), ("rh", rh), ("paie", paie), ("archives", archives), ("direction", direction)):
            a = Asset(title=f"Média {name}", filename=f"{name}.mp4", mime_type="video/mp4", size_bytes=3,
                      storage_key=f"originals/{name}", folder_id=folder.id, status=AssetStatus.INDEXED,
                      media_metadata={"detected_kind": "video"}, duration_seconds=3.0)
            s.add(a)
            s.flush()
            s.add(Derivative(asset_id=a.id, kind=DerivativeKind.THUMBNAIL, status=DerivativeStatus.READY, format="jpeg",
                             storage_key=f"derivatives/{name}/thumb.jpg"))
            proxy = Derivative(asset_id=a.id, kind=DerivativeKind.PROXY, status=DerivativeStatus.FAILED, format="mp4",
                               storage_key=f"derivatives/{name}/proxy.mp4", error="échec")
            s.add(proxy)
            s.flush()
            assets[name], jobs[name] = a.id, proxy.id
            storage.objects[f"originals/{name}"] = (b"abc", "video/mp4")
            storage.objects[f"derivatives/{name}/thumb.jpg"] = (b"jpg", "image/jpeg")
        s.commit()
        folders = {"projets": projets.id, "rh": rh.id, "paie": paie.id, "archives": archives.id, "direction": direction.id}
        users = {"admin": admin.id, "bob": bob.id}
    return client, Session, queue, folders, assets, jobs, users


def login(client, email):
    r = client.post("/auth/login", json={"email": email, "password": PASSWORD})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


# Niveau effectif attendu pour bob, par dossier de l'asset
EXPECTED = {"projets": "modify", "rh": "forbidden", "paie": "forbidden", "archives": "read_only", "direction": "forbidden"}


def test_level_helpers():
    assert role_level(FolderRole.NONE) is AccessLevel.FORBIDDEN
    assert role_level(FolderRole.READER) is AccessLevel.READ_ONLY
    assert role_level(FolderRole.EDITOR) is AccessLevel.MODIFY
    assert role_level(FolderRole.CONTRIBUTOR) is None and role_level(FolderRole.MANAGER) is None
    assert access_level(frozenset()) is AccessLevel.FORBIDDEN
    assert access_level({Right.READ, Right.UPLOAD}) is AccessLevel.READ_ONLY       # dépôt sans modification
    assert access_level({Right.READ, Right.EDIT}) is AccessLevel.MODIFY


def test_folders_list_shows_effective_level_and_hides_forbidden(tree):
    client, _, _, folders, *_ = tree
    listed = {f["name"]: f for f in client.get("/folders", headers=login(client, "bob@example.org")).json()}
    assert set(listed) == {"Projets", "Archives"}                       # RH, Paie, Direction invisibles
    assert listed["Projets"]["access"] == "modify" and listed["Archives"]["access"] == "read_only"
    assert sorted(listed["Projets"]["rights"]) == ["edit", "read", "upload"]  # Modification : ni supprimer ni administrer
    h = login(client, "bob@example.org")
    for name in ("rh", "paie", "direction"):
        assert client.get(f"/folders/{folders[name]}", headers=h).status_code == 404


def test_search_returns_only_readable_folders(tree):
    client, *_ = tree
    titles = {a["title"] for a in client.get("/assets", headers=login(client, "bob@example.org")).json()["items"]}
    assert titles == {"Média projets", "Média archives"}
    assert client.get("/assets", headers=login(client, "bob@example.org"), params={"q": "rh"}).json()["total"] == 0


@pytest.mark.parametrize("name", list(EXPECTED))
def test_consultation_matrix(tree, name):
    """Fiche, vignette et original : accessibles en Lecture seule et Modification ; Interdit → 404 (existence cachée)."""
    client, _, _, _, assets, _, _ = tree
    h = login(client, "bob@example.org")
    expected = 404 if EXPECTED[name] == "forbidden" else 200
    for path in ("", "/thumbnail", "/original"):
        assert client.get(f"/assets/{assets[name]}{path}", headers=h).status_code == expected, (name, path)


def test_jobs_visibility_and_retry_by_level(tree):
    client, _, _, _, _, jobs, _ = tree
    h = login(client, "bob@example.org")
    items = {i["asset"]["title"]: i for i in client.get("/jobs", headers=h, params={"kind": "proxy"}).json()["items"]}
    assert set(items) == {"Média projets", "Média archives"}
    assert items["Média projets"]["can_retry"] is True and items["Média archives"]["can_retry"] is False
    assert client.post(f"/jobs/{jobs['archives']}/retry", headers=h).status_code == 403       # Lecture seule
    for name in ("rh", "paie", "direction"):
        assert client.post(f"/jobs/{jobs[name]}/retry", headers=h).status_code == 404          # Interdit
    assert client.post(f"/jobs/{jobs['projets']}/retry", headers=h).status_code == 202         # Modification


def test_upload_by_level(tree):
    client, _, _, folders, *_ = tree
    h = login(client, "bob@example.org")

    def upload(folder):
        return client.post("/assets", headers=h, data={"title": "nouveau", "folder_id": str(folders[folder])},
                           files={"file": ("n.mp4", io.BytesIO(b"abc"), "video/mp4")}).status_code
    assert upload("projets") == 201          # Modification : dépôt permis
    assert upload("archives") == 403         # Lecture seule
    assert upload("rh") == 404 and upload("direction") == 404   # Interdit


def test_modify_level_cannot_delete_and_read_only_cannot_edit(tree, caplog):
    client, _, _, _, assets, _, _ = tree
    h = login(client, "bob@example.org")
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        assert client.delete(f"/assets/{assets['projets']}", headers=h).status_code == 403   # suppression = rôle avancé
        assert client.post(f"/assets/{assets['archives']}/retry", headers=h).status_code == 403
    denied = [r for r in caplog.records if getattr(r, "action", None) == "access_denied"]
    assert len(denied) == 2 and {r.right for r in denied} == {"delete", "edit"}


def test_set_levels_through_api_and_inheritance(tree):
    client, _, _, folders, assets, _, users = tree
    admin = login(client, "admin@example.org")
    url = f"/folders/{folders['rh']}/grants/{users['bob']}"
    # Lecture seule sur RH : l'exception Interdit est remplacée, Paie en hérite
    r = client.put(url, headers=admin, json={"level": "read_only"})
    assert r.status_code == 200 and r.json()["role"] == "reader" and r.json()["level"] == "read_only"
    bob = login(client, "bob@example.org")
    assert client.get(f"/assets/{assets['paie']}", headers=bob).status_code == 200
    listed = {f["name"]: f["access"] for f in client.get("/folders", headers=bob).json()}
    assert listed["RH"] == "read_only" and listed["Paie"] == "read_only"
    # Interdit de nouveau : RH et Paie disparaissent
    assert client.put(url, headers=admin, json={"level": "forbidden"}).json()["level"] == "forbidden"
    assert client.get(f"/assets/{assets['paie']}", headers=bob).status_code == 404
    # Modification
    assert client.put(url, headers=admin, json={"level": "modify"}).json()["role"] == "editor"
    grants = client.get(f"/folders/{folders['rh']}/grants", headers=admin).json()
    assert [(g["email"], g["level"]) for g in grants] == [("bob@example.org", "modify")]
    # rôle avancé : niveau null
    assert client.put(url, headers=admin, json={"role": "manager"}).json()["level"] is None


@pytest.mark.parametrize("body", [{}, {"level": "read_only", "role": "reader"}, {"level": "admin"}, {"role": "inconnu"}])
def test_grant_body_validation(tree, body):
    client, _, _, folders, _, _, users = tree
    r = client.put(f"/folders/{folders['archives']}/grants/{users['bob']}", headers=login(client, "admin@example.org"), json=body)
    assert r.status_code == 422


def test_only_folder_managers_can_change_levels(tree):
    client, _, _, folders, _, _, users = tree
    bob = login(client, "bob@example.org")   # Modification sur Projets, mais pas « administrer »
    r = client.put(f"/folders/{folders['projets']}/grants/{users['admin']}", headers=bob, json={"level": "forbidden"})
    assert r.status_code == 403


def test_admin_is_never_restricted(tree):
    """Un administrateur (session) garde tous les droits : un niveau Interdit ne s'applique pas à lui."""
    client, _, _, folders, assets, _, users = tree
    admin = login(client, "admin@example.org")
    client.put(f"/folders/{folders['direction']}/grants/{users['admin']}", headers=admin, json={"level": "forbidden"})
    assert client.get(f"/assets/{assets['direction']}", headers=admin).status_code == 200
