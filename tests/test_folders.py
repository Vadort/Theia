import json
import logging
import uuid

import pytest
from sqlalchemy import select

from mam.auth import Principal, hash_password
from mam.models import ApiToken, AuditEvent, Folder, FolderGrant, FolderRole, User
from mam.permissions import ALL_RIGHTS, Right, create_folder, effective_rights, folder_rights_map

PASSWORD = "mot de passe solide"
R = Right


# --- Logique de droits -------------------------------------------------------------------------

@pytest.fixture
def tree(ctx):
    """Racine/
         ├─ Projets/ ── Secret/
         └─ Public/"""
    _, _, Session, _ = ctx
    with Session() as s:
        root = create_folder(s, "Racine", None)
        projets = create_folder(s, "Projets", root)
        secret = create_folder(s, "Secret", projets)
        public = create_folder(s, "Public", root)
        users = {name: User(email=f"{name}@example.org", password_hash=hash_password(PASSWORD),
                            is_admin=name == "admin", is_active=True) for name in ("alice", "bob", "admin")}
        s.add_all(users.values())
        s.commit()
        return {"Session": Session, "root": root.id, "projets": projets.id, "secret": secret.id,
                "public": public.id, **{n: u.id for n, u in users.items()}}


def grant(t, user, folder, role):
    with t["Session"]() as s:
        s.add(FolderGrant(folder_id=t[folder], user_id=t[user], role=role))
        s.commit()


def rights(t, user, folder, token=None):
    with t["Session"]() as s:
        p = Principal(s.get(User, t[user]), token=token)
        return effective_rights(s, p, s.get(Folder, t[folder]))


def test_inheritance_and_nearest_grant(tree):
    grant(tree, "alice", "root", FolderRole.READER)
    grant(tree, "alice", "projets", FolderRole.EDITOR)
    assert rights(tree, "alice", "public") == {R.READ}                       # hérité de la racine
    assert rights(tree, "alice", "secret") == {R.READ, R.UPLOAD, R.EDIT}     # le plus proche gagne
    assert rights(tree, "bob", "public") == set()                           # aucun grant


def test_none_is_an_exception(tree):
    grant(tree, "alice", "root", FolderRole.MANAGER)
    grant(tree, "alice", "secret", FolderRole.NONE)
    assert rights(tree, "alice", "projets") == ALL_RIGHTS
    assert rights(tree, "alice", "secret") == set()


def test_admin_has_everything(tree):
    assert rights(tree, "admin", "secret") == ALL_RIGHTS


def test_token_scopes_and_root_folder(tree):
    grant(tree, "alice", "root", FolderRole.MANAGER)
    token = ApiToken(scopes=["read", "upload"], root_folder_id=tree["projets"])
    assert rights(tree, "alice", "secret", token) == {R.READ, R.UPLOAD}      # ∩ scopes, jamais admin
    assert rights(tree, "alice", "public", token) == set()                  # hors du sous-arbre
    admin_token = ApiToken(scopes=["read", "upload", "edit", "delete"], root_folder_id=None)
    assert R.ADMIN not in rights(tree, "admin", "secret", admin_token)


def test_rights_map(tree):
    grant(tree, "alice", "projets", FolderRole.READER)
    grant(tree, "alice", "secret", FolderRole.NONE)
    with tree["Session"]() as s:
        visible = folder_rights_map(s, Principal(s.get(User, tree["alice"])))
    assert set(visible) == {tree["projets"]}


# --- Routes ------------------------------------------------------------------------------------

def login(client, name):
    r = client.post("/auth/login", json={"email": f"{name}@example.org", "password": PASSWORD})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_root_creation_admin_only(ctx, tree):
    client = ctx[0]
    assert client.post("/folders", headers=login(client, "alice"), json={"name": "X"}).status_code == 403
    r = client.post("/folders", headers=login(client, "admin"), json={"name": "Archives"})
    assert r.status_code == 201 and r.json()["parent_id"] is None and "admin" in r.json()["rights"]
    assert client.post("/folders", headers=login(client, "admin"), json={"name": "Archives"}).status_code == 409
    assert client.post("/folders", headers=login(client, "admin"), json={"name": "  "}).status_code == 422


def test_subfolder_creation_requires_modification(ctx, tree):
    """Créer un sous-dossier : « Modification » ou « Gestion » sur le parent ; « Lecture seule » ou dépôt : refusé."""
    client = ctx[0]
    grant(tree, "alice", "projets", FolderRole.EDITOR)
    grant(tree, "bob", "public", FolderRole.CONTRIBUTOR)
    r = client.post("/folders", headers=login(client, "alice"), json={"name": "Neuf", "parent_id": str(tree["projets"])})
    assert r.status_code == 201 and r.json()["can_rename"] is True and r.json()["can_create_child"] is True
    r = client.post("/folders", headers=login(client, "bob"), json={"name": "Neuf", "parent_id": str(tree["public"])})
    assert r.status_code == 403
    assert client.post("/folders", headers=login(client, "alice"), json={"name": "Racine 2"}).status_code == 403  # racine : admin


def test_rename_and_delete_need_modification_on_folder_and_parent(ctx, tree):
    client = ctx[0]
    grant(tree, "alice", "projets", FolderRole.EDITOR)
    alice = login(client, "alice")
    # Secret hérite de Modification et son parent (Projets) aussi : autorisé
    assert client.patch(f"/folders/{tree['secret']}", headers=alice, json={"name": "Archives 2024"}).status_code == 200
    # Projets : Modification, mais pas sur son parent (Racine) → refusé
    assert client.patch(f"/folders/{tree['projets']}", headers=alice, json={"name": "X"}).status_code == 403
    assert client.delete(f"/folders/{tree['projets']}", headers=alice).status_code == 403
    # exception « Lecture seule » sur le sous-dossier : il reste protégé
    grant(tree, "alice", "secret", FolderRole.READER)
    assert client.patch(f"/folders/{tree['secret']}", headers=alice, json={"name": "Y"}).status_code == 403
    assert client.delete(f"/folders/{tree['secret']}", headers=alice).status_code == 403
    listed = {f["name"]: f for f in client.get("/folders", headers=alice).json()}
    assert listed["Archives 2024"]["can_rename"] is False and listed["Projets"]["can_create_child"] is True


def test_name_conflicts_and_invalid_names(ctx, tree):
    client = ctx[0]
    admin = login(client, "admin")
    r = client.post("/folders", headers=admin, json={"name": "projets", "parent_id": str(tree["root"])})
    assert r.status_code == 409 and "existe déjà" in r.json()["detail"]                # casse ignorée
    assert client.patch(f"/folders/{tree['public']}", headers=admin, json={"name": "PROJETS"}).status_code == 409
    assert client.patch(f"/folders/{tree['public']}", headers=admin, json={"name": "Public"}).status_code == 200  # inchangé
    for bad in ("a/b", "a\\b", "..", "  ", "x\x00y"):
        assert client.post("/folders", headers=admin, json={"name": bad, "parent_id": str(tree["root"])}).status_code == 422, bad
    r = client.post("/folders", headers=admin, json={"name": "  Été   2026 ", "parent_id": str(tree["root"])})
    assert r.status_code == 201 and r.json()["name"] == "Été 2026"


def test_delete_non_empty_counts_hidden_content(ctx, tree):
    """Le contenu invisible pour la personne (exception « Interdit ») compte aussi : rien n'est supprimé en cachette."""
    client = ctx[0]
    grant(tree, "alice", "projets", FolderRole.EDITOR)
    grant(tree, "alice", "secret", FolderRole.NONE)
    admin = login(client, "admin")
    r = client.delete(f"/folders/{tree['projets']}", headers=admin)
    assert r.status_code == 409 and "1 sous-dossier" in r.json()["detail"]
    assert client.delete(f"/folders/{tree['secret']}", headers=admin).status_code == 204
    assert client.delete(f"/folders/{tree['projets']}", headers=admin).status_code == 204


def test_move_impact_counts_only(ctx, tree):
    client = ctx[0]
    grant(tree, "alice", "root", FolderRole.EDITOR)
    grant(tree, "bob", "public", FolderRole.READER)
    alice = login(client, "alice")
    same = client.get(f"/folders/{tree['secret']}/move-impact", headers=alice, params={"source_id": str(tree["projets"])}).json()
    assert same == {"same_access": True, "newly_visible": 0, "no_longer_visible": 0, "level_changed": 0}
    r = client.get(f"/folders/{tree['public']}/move-impact", headers=alice, params={"source_id": str(tree["projets"])})
    assert r.json() == {"same_access": False, "newly_visible": 1, "no_longer_visible": 0, "level_changed": 0}
    assert "bob" not in r.text                                                            # aucun nom
    bob = login(client, "bob")
    assert client.get(f"/folders/{tree['public']}/move-impact", headers=bob,
                      params={"source_id": str(tree["public"])}).status_code == 403           # lecture seule


def test_invisible_folder_is_404_visible_is_403(ctx, tree):
    client = ctx[0]
    grant(tree, "alice", "public", FolderRole.READER)
    alice = login(client, "alice")
    assert client.get(f"/folders/{tree['secret']}", headers=alice).status_code == 404
    assert client.get(f"/folders/{uuid.uuid4()}", headers=alice).status_code == 404   # même réponse
    assert client.get(f"/folders/{tree['public']}", headers=alice).json()["rights"] == ["read"]
    assert client.patch(f"/folders/{tree['public']}", headers=alice, json={"name": "Y"}).status_code == 403


def test_list_folders_only_accessible(ctx, tree):
    client = ctx[0]
    grant(tree, "alice", "projets", FolderRole.CONTRIBUTOR)
    listed = client.get("/folders", headers=login(client, "alice")).json()
    assert {f["name"]: f["rights"] for f in listed} == {"Projets": ["read", "upload"], "Secret": ["read", "upload"]}


def test_grants_lifecycle_and_inheritance(ctx, tree):
    client = ctx[0]
    grant(tree, "alice", "root", FolderRole.MANAGER)
    alice, bob_id = login(client, "alice"), str(tree["bob"])
    r = client.put(f"/folders/{tree['projets']}/grants/{bob_id}", headers=alice, json={"role": "reader"})
    assert r.status_code == 200 and r.json()["role"] == "reader"
    bob = login(client, "bob")
    assert client.get(f"/folders/{tree['secret']}", headers=bob).status_code == 200      # hérité
    client.put(f"/folders/{tree['secret']}/grants/{bob_id}", headers=alice, json={"role": "none"})
    assert client.get(f"/folders/{tree['secret']}", headers=bob).status_code == 404      # exception
    grants = client.get(f"/folders/{tree['secret']}/grants", headers=alice).json()
    assert [(g["email"], g["role"]) for g in grants] == [("bob@example.org", "none")]
    assert client.delete(f"/folders/{tree['secret']}/grants/{bob_id}", headers=alice).status_code == 204
    assert client.get(f"/folders/{tree['secret']}", headers=bob).status_code == 200      # retour à l'hérité
    assert client.put(f"/folders/{tree['secret']}/grants/{bob_id}", headers=bob,
                      json={"role": "manager"}).status_code == 403                     # pas d'auto-promotion
    assert client.put(f"/folders/{tree['secret']}/grants/{uuid.uuid4()}", headers=alice,
                      json={"role": "reader"}).status_code == 404


def test_delete_folder_rules(ctx, tree):
    client = ctx[0]
    admin = login(client, "admin")
    assert client.delete(f"/folders/{tree['projets']}", headers=admin).status_code == 409   # sous-dossier
    assert client.delete(f"/folders/{tree['secret']}", headers=admin).status_code == 204
    assert client.delete(f"/folders/{tree['projets']}", headers=admin).status_code == 204


def test_token_cannot_manage_folders(ctx, tree):
    client = ctx[0]
    admin = login(client, "admin")
    token = client.post("/tokens", headers=admin, json={"name": "t", "scopes": ["read"], "expires_in_days": 1}).json()["token"]
    h = {"Authorization": f"Bearer {token}"}
    assert client.get("/folders", headers=h).status_code == 200
    assert client.post("/folders", headers=h, json={"name": "Z"}).status_code == 403
    assert client.put(f"/folders/{tree['public']}/grants/{tree['bob']}", headers=h, json={"role": "reader"}).status_code == 403


def test_token_root_folder(ctx, tree):
    client = ctx[0]
    grant(tree, "alice", "projets", FolderRole.EDITOR)
    alice = login(client, "alice")
    body = {"name": "t", "scopes": ["read"], "expires_in_days": 1}
    assert client.post("/tokens", headers=alice, json={**body, "root_folder_id": str(tree["public"])}).status_code == 404
    r = client.post("/tokens", headers=alice, json={**body, "root_folder_id": str(tree["secret"])})
    assert r.status_code == 201 and r.json()["root_folder_id"] == str(tree["secret"])
    h = {"Authorization": f"Bearer {r.json()['token']}"}
    assert [f["name"] for f in client.get("/folders", headers=h).json()] == ["Secret"]


# --- Audit -------------------------------------------------------------------------------------

def test_audit_persisted_and_admin_only(ctx, tree):
    client, _, Session, _ = ctx
    client.post("/auth/login", json={"email": "alice@example.org", "password": "faux-mdp-XYZ"})
    alice = login(client, "alice")
    client.get(f"/folders/{tree['public']}", headers=alice)
    grant(tree, "alice", "public", FolderRole.READER)
    client.patch(f"/folders/{tree['public']}", headers=alice, json={"name": "Y"})   # refusé
    admin = login(client, "admin")
    client.put(f"/folders/{tree['public']}/grants/{tree['bob']}", headers=admin, json={"role": "editor"})

    assert client.get("/audit", headers=alice).status_code == 403
    events = client.get("/audit", headers=admin).json()
    by_action = {e["action"]: e for e in events}
    assert by_action["login_failed"]["outcome"] == "denied"
    assert by_action["access_denied"]["target_id"] == str(tree["public"])
    assert by_action["grant_set"]["details"] == {"grantee_id": str(tree["bob"]), "new_role": "editor"}
    denied = client.get("/audit", headers=admin, params={"outcome": "denied"}).json()
    assert {e["action"] for e in denied} == {"login_failed", "access_denied"}
    page = client.get("/audit", headers=admin, params={"limit": 2}).json()
    older = client.get("/audit", headers=admin, params={"before_id": page[-1]["id"]}).json()
    assert all(e["id"] < page[-1]["id"] for e in older)
    assert client.get("/audit/retention", headers=alice).status_code == 403
    assert client.get("/audit/retention", headers=admin).json() == {"days": 90}     # AUDIT_RETENTION_DAYS par défaut
    with Session() as s:
        dump = json.dumps([e.details for e in s.scalars(select(AuditEvent))]) + str(
            [(e.action, e.ip) for e in s.scalars(select(AuditEvent))])
    assert "faux-mdp-XYZ" not in dump and PASSWORD not in dump and "mam_sess_" not in dump
    assert "alice@example.org" not in dump


def test_audit_db_failure_does_not_break_request(ctx, tree, monkeypatch, caplog):
    from mam.api import deps
    client = ctx[0]
    monkeypatch.setattr(deps, "AuditEvent", lambda **kw: (_ for _ in ()).throw(RuntimeError("db down")))
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        assert login(client, "alice")["Authorization"].startswith("Bearer mam_sess_")
    assert any(getattr(r, "event", "") == "audit" and r.action == "login" for r in caplog.records)
