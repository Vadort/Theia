"""Identifiant de connexion distinct de l'e-mail : comptes sans « @ », e-mail facultatif et validé seulement s'il est
fourni, connexion par identifiant ou par e-mail, unicité croisée, compatibilité des anciens clients."""
import pytest

from mam.auth import hash_password, validate_username
from mam.models import User

PW = "mot de passe solide 2026"


def login(client, ident, pw=PW, field="username"):
    return client.post("/auth/login", json={field: ident, "password": pw})


@pytest.fixture
def admin(ctx):
    client, _, Session, _ = ctx
    with Session() as s:
        s.add(User(username="chef", email=None, password_hash=hash_password(PW), is_admin=True, is_active=True))
        s.commit()
    r = login(client, "chef")
    assert r.status_code == 200, r.text
    return client, Session, {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.mark.parametrize("value, expected", [
    ("jdupont", "jdupont"), ("Jean.Dupont", "jean.dupont"), ("monteur_01", "monteur_01"), ("régie-2", None),
    ("a@b.fr", "a@b.fr"), ("x", None), ("-x", None), ("a b", None), ("a" * 65, None), ("régie", None),
])
def test_username_rules(value, expected):
    if expected is None:
        with pytest.raises(ValueError):
            validate_username(value)
    else:
        assert validate_username(value) == expected


def test_setup_without_email(ctx, setup_code):
    client = ctx[0]
    r = client.post("/setup", json={"username": "Administrateur", "password": PW, "setup_code": setup_code})
    assert r.status_code == 201, r.text
    assert r.json()["username"] == "administrateur" and r.json()["email"] is None
    assert login(client, "ADMINISTRATEUR").status_code == 200                     # sans tenir compte de la casse


def test_setup_still_accepts_old_email_only_payload(ctx, setup_code):
    r = ctx[0].post("/setup", json={"email": "Admin@Example.org", "password": PW, "setup_code": setup_code})
    assert r.status_code == 201 and r.json()["username"] == r.json()["email"] == "admin@example.org"


def test_create_user_without_at_and_optional_email(admin):
    client, _, h = admin
    r = client.post("/users", headers=h, json={"username": "monteur01", "password": PW})
    assert r.status_code == 201, r.text
    assert r.json()["username"] == "monteur01" and r.json()["email"] is None
    r = client.post("/users", headers=h, json={"username": "regie", "email": "Regie@Example.org", "password": PW})
    assert r.status_code == 201 and r.json()["email"] == "regie@example.org"
    for ident in ("monteur01", "regie", "regie@example.org"):                     # identifiant ou e-mail
        assert login(client, ident).status_code == 200, ident


@pytest.mark.parametrize("body, status", [
    ({"username": "x"}, 422), ({"username": "avec espace"}, 422), ({"username": "accentué"}, 422),
    ({"username": "ok-nom", "email": "pas-une-adresse"}, 422), ({"email": "pas-une-adresse"}, 422), ({}, 422),
])
def test_invalid_identities_refused(admin, body, status):
    client, _, h = admin
    assert client.post("/users", headers=h, json={**body, "password": PW}).status_code == status


def test_username_and_email_never_ambiguous(admin):
    client, _, h = admin
    assert client.post("/users", headers=h, json={"username": "alice", "email": "alice@example.org", "password": PW}).status_code == 201
    dup = client.post("/users", headers=h, json={"username": "ALICE", "password": PW})
    assert dup.status_code == 409 and "identifiant" in dup.json()["detail"]
    dup = client.post("/users", headers=h, json={"username": "bob", "email": "alice@example.org", "password": PW})
    assert dup.status_code == 409 and "e-mail" in dup.json()["detail"]
    # Identifiant égal à l'e-mail d'un autre compte : refusé (sinon une connexion par e-mail serait ambiguë).
    assert client.post("/users", headers=h, json={"username": "alice@example.org", "password": PW}).status_code == 409
    assert client.post("/users", headers=h, json={"username": "carl", "email": "chef", "password": PW}).status_code == 422


def test_login_old_field_and_wrong_credentials(admin):
    client, _, h = admin
    client.post("/users", headers=h, json={"username": "dora", "email": "dora@example.org", "password": PW})
    assert login(client, "dora@example.org", field="email").status_code == 200          # ancien champ « email »
    assert login(client, "dora", pw="faux mot de passe").status_code == 401
    assert login(client, "inconnu").status_code == 401
    assert client.post("/auth/login", json={"password": PW}).status_code == 422


def test_limiter_counts_one_account_whatever_the_identifier(admin, monkeypatch):
    client, _, h = admin
    client.post("/users", headers=h, json={"username": "eve", "email": "eve@example.org", "password": PW})
    keys = []
    from mam import auth
    real = auth.LoginLimiter._keys
    monkeypatch.setattr(auth.LoginLimiter, "_keys", lambda self, account, ip: keys.append(account) or real(self, account, ip))
    login(client, "eve", pw="faux")
    login(client, "eve@example.org", pw="faux")
    assert keys and set(keys) == {"eve"}                                               # même compteur


def test_outputs_expose_username(admin):
    client, Session, h = admin
    uid = client.post("/users", headers=h, json={"username": "fred", "password": PW}).json()["id"]
    users = client.get("/users", headers=h).json()
    assert {u["username"] for u in users} >= {"chef", "fred"}
    access = client.get(f"/users/{uid}/access", headers=h).json()
    assert access["username"] == "fred" and access["email"] is None
    gid = client.post("/groups", headers=h, json={"name": "Régie"}).json()["id"]
    detail = client.put(f"/groups/{gid}/members/{uid}", headers=h).json()
    assert [m["username"] for m in detail["member_list"]] == ["fred"]


def test_model_fills_username_from_email_for_old_callers(ctx):
    _, _, Session, _ = ctx
    with Session() as s:
        u = User(email="Ancien@Example.org", password_hash=hash_password(PW), is_active=True)
        s.add(u)
        s.commit()
        assert u.username == u.email == "ancien@example.org"
