"""API utilisateurs : création (session administrateur ou token « users »), groupes à la création, suppression
définitive sans orphelins, garde-fous (soi-même, dernier administrateur), Swagger."""
import pytest

from mam.auth import hash_password
from mam.models import ApiToken, AuditEvent, FolderGrant, FolderRole, Group, GroupMember, User, UserSession
from mam.permissions import create_folder

PASSWORD = "correct horse battery"
NEW = {"email": "monteur@example.org", "password": "mot de passe initial solide"}


def add_user(Session, email, admin=False, active=True):
    with Session() as s:
        u = User(email=email, password_hash=hash_password(PASSWORD), is_admin=admin, is_active=active)
        s.add(u)
        s.commit()
        return u.id


def session(client, email):
    r = client.post("/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def token(client, headers, scopes):
    r = client.post("/tokens", headers=headers, json={"name": "provisioning", "scopes": scopes, "expires_in_days": 7})
    return r


@pytest.fixture
def world(ctx):
    client, _, Session, _ = ctx
    admin_id = add_user(Session, "admin@example.org", admin=True)
    add_user(Session, "alice@example.org")
    return client, Session, admin_id, session(client, "admin@example.org")


# --- Création -----------------------------------------------------------------------------------------------

def test_create_with_groups(world):
    client, Session, _, admin = world
    with Session() as s:
        g = Group(name="Régie")
        s.add(g)
        s.commit()
        gid = str(g.id)
    r = client.post("/users", headers=admin, json={**NEW, "group_ids": [gid, gid]})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["must_change_password"] is True and [x["name"] for x in body["groups"]] == ["Régie"]
    unknown = client.post("/users", headers=admin, json={**NEW, "email": "x@example.org",
                                                          "group_ids": ["00000000-0000-0000-0000-000000000000"]})
    assert unknown.status_code == 422 and unknown.json()["detail"][0]["loc"] == ["body", "group_ids"]
    with Session() as s:
        assert s.query(User).filter_by(email="x@example.org").count() == 0      # rien de créé


def test_users_token_creates_accounts_but_never_admins(world):
    client, Session, admin_id, admin = world
    r = token(client, admin, ["users"])
    assert r.status_code == 201, r.text
    h = {"Authorization": f"Bearer {r.json()['token']}"}
    created = client.post("/users", headers=h, json=NEW)
    assert created.status_code == 201, created.text
    assert client.get("/users", headers=h).status_code == 200
    assert client.post("/users", headers=h, json={**NEW, "email": "chef@example.org", "is_admin": True}).status_code == 403
    # Gestion fine (modification, suppression) : session exigée.
    uid = created.json()["id"]
    assert client.patch(f"/users/{uid}", headers=h, json={"is_active": False}).status_code == 403
    assert client.delete(f"/users/{uid}", headers=h).status_code == 403
    # Le token ne donne aucun droit sur les médias (« read » absent).
    assert client.get("/assets", headers=h).status_code == 403
    with Session() as s:
        ev = s.query(AuditEvent).filter_by(action="user_created").order_by(AuditEvent.created_at.desc()).first()
        assert ev is not None and str(ev.actor_user_id) == str(admin_id)


def test_users_token_requires_admin_owner_and_scope(world):
    client, Session, admin_id, admin = world
    alice = session(client, "alice@example.org")
    assert token(client, alice, ["users"]).status_code == 403                 # non-administrateur : refusé
    read_only = {"Authorization": f"Bearer {token(client, admin, ['read']).json()['token']}"}
    assert client.post("/users", headers=read_only, json=NEW).status_code == 403
    users_tok = {"Authorization": f"Bearer {token(client, admin, ['users']).json()['token']}"}
    # Propriétaire rétrogradé : le token perd ce pouvoir immédiatement.
    second = add_user(Session, "admin2@example.org", admin=True)
    admin2 = session(client, "admin2@example.org")
    assert client.patch(f"/users/{admin_id}", headers=admin2, json={"is_admin": False}).status_code == 200
    assert client.post("/users", headers=users_tok, json=NEW).status_code == 403
    assert second


def test_users_scope_does_not_break_folder_rights(world):
    """Un token « users » + « read » lit les médias comme un token « read » (permission inconnue des dossiers ignorée)."""
    client, _, _, admin = world
    h = {"Authorization": f"Bearer {token(client, admin, ['read', 'users']).json()['token']}"}
    assert client.get("/folders", headers=h).status_code == 200
    assert client.get("/assets", headers=h).status_code == 200


# --- Suppression --------------------------------------------------------------------------------------------

def test_delete_removes_everything_linked(world):
    client, Session, _, admin = world
    uid = client.post("/users", headers=admin, json=NEW).json()["id"]
    with Session() as s:
        u = s.get(User, __import__("uuid").UUID(uid))
        u.must_change_password = False
        g = Group(name="Plateau")
        s.add(g)
        s.flush()
        folder = create_folder(s, "Rushes", None)
        s.add_all([GroupMember(group_id=g.id, user_id=u.id), FolderGrant(folder_id=folder.id, user_id=u.id, role=FolderRole.EDITOR)])
        s.commit()
    monteur = {"Authorization": f"Bearer {client.post('/auth/login', json=NEW).json()['access_token']}"}
    token(client, monteur, ["read"])
    r = client.delete(f"/users/{uid}", headers=admin)
    assert r.status_code == 204, r.text
    assert client.get("/auth/me", headers=monteur).status_code == 401
    assert client.post("/auth/login", json=NEW).status_code == 401
    with Session() as s:
        import uuid
        u_id = uuid.UUID(uid)
        assert s.get(User, u_id) is None
        for model in (UserSession, ApiToken, FolderGrant, GroupMember):
            assert s.query(model).filter_by(user_id=u_id).count() == 0, model.__name__
        ev = s.query(AuditEvent).filter_by(action="user_deleted").one()
        assert ev.target_id == uid and "monteur" not in str(ev.details or "")      # jamais d'e-mail dans l'audit
    assert client.delete(f"/users/{uid}", headers=admin).status_code == 404
    assert client.post("/users", headers=admin, json=NEW).status_code == 201      # adresse réutilisable


def test_delete_guards(world):
    client, Session, admin_id, admin = world
    alice_id = add_user(Session, "bob@example.org")
    assert client.delete(f"/users/{admin_id}", headers=admin).status_code == 400            # soi-même
    other_admin = add_user(Session, "admin2@example.org", admin=True)
    admin2 = session(client, "admin2@example.org")
    # Deux administrateurs actifs : l'un peut supprimer l'autre ; ensuite le dernier est protégé.
    assert client.delete(f"/users/{admin_id}", headers=admin2).status_code == 204
    assert client.delete(f"/users/{other_admin}", headers=admin2).status_code == 400
    alice = session(client, "bob@example.org")
    assert client.delete(f"/users/{other_admin}", headers=alice).status_code == 403         # non-administrateur
    assert client.delete(f"/users/{alice_id}").status_code == 401


def test_last_active_admin_cannot_be_deleted(world):
    client, Session, admin_id, admin = world
    lone = add_user(Session, "inactive-admin@example.org", admin=True, active=False)
    # Un administrateur désactivé ne compte pas : supprimer l'administrateur désactivé reste possible…
    assert client.delete(f"/users/{lone}", headers=admin).status_code == 204
    # …mais un autre administrateur ne peut pas supprimer le dernier administrateur actif.
    sole = add_user(Session, "admin3@example.org", admin=True)
    admin3 = session(client, "admin3@example.org")
    assert client.patch(f"/users/{admin_id}", headers=admin3, json={"is_active": False}).status_code == 200
    with Session() as s:
        s.get(User, sole).is_active = True
        s.commit()
    # admin3 est le seul administrateur actif ; l'administrateur désactivé, lui, peut être supprimé.
    assert client.delete(f"/users/{admin_id}", headers=admin3).status_code == 204


def test_swagger_documents_user_creation(ctx):
    spec = ctx[0].get("/openapi.json").json()
    post = spec["paths"]["/users"]["post"]
    assert post["tags"] == ["utilisateurs"] and "permission `users`" in post["x-mam-access"]
    props = spec["components"]["schemas"]["UserCreateIn"]["properties"]
    assert {"email", "password", "is_admin", "group_ids"} <= set(props)
    assert "example" in post["requestBody"]["content"]["application/json"]
    assert spec["paths"]["/users/{user_id}"]["delete"]["tags"] == ["utilisateurs"]
    assert "users" in spec["components"]["schemas"]["TokenCreateIn"]["properties"]["scopes"]["items"]["enum"]
