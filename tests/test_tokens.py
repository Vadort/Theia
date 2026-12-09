import io
import logging
from datetime import timedelta

import pytest

from mam.auth import API_TOKEN_PREFIX, hash_password, hash_token, utcnow
from mam.models import ApiToken, User

PASSWORD = "mot de passe solide"


def add_user(Session, email="alice@example.org", admin=False):
    """Utilisateur `contributor` du dossier par défaut (read + upload)."""
    from mam.models import FolderGrant, FolderRole
    from mam.permissions import default_folder
    with Session() as s:
        u = User(email=email, password_hash=hash_password(PASSWORD), is_admin=admin, is_active=True)
        s.add(u)
        s.flush()
        s.add(FolderGrant(folder_id=default_folder(s).id, user_id=u.id, role=FolderRole.CONTRIBUTOR))
        s.commit()
        return u.id


def session_headers(client, email="alice@example.org"):
    r = client.post("/auth/login", json={"email": email, "password": PASSWORD})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def new_token(client, headers, scopes=("read",), days=30, name="script"):
    return client.post("/tokens", headers=headers, json={"name": name, "scopes": list(scopes),
                                                         "expires_in_days": days})


def upload(client, headers):
    return client.post("/assets", headers=headers, data={"title": "t"},
                       files={"file": ("a.mp4", io.BytesIO(b"abc"), "video/mp4")})


@pytest.fixture
def alice(ctx):
    client, _, Session, _ = ctx
    add_user(Session)
    return session_headers(client)


def test_create_shown_once_and_hashed(ctx, alice):
    client, _, Session, _ = ctx
    r = new_token(client, alice, scopes=["upload", "read", "read"])
    assert r.status_code == 201
    body = r.json()
    token = body["token"]
    assert token.startswith(API_TOKEN_PREFIX) and body["prefix"] == token[:12]
    assert body["scopes"] == ["read", "upload"]
    listed = client.get("/tokens", headers=alice).json()
    assert len(listed) == 1 and "token" not in listed[0]
    with Session() as s:
        rec = s.query(ApiToken).one()
    assert rec.token_hash == hash_token(token) and token not in str(vars(rec))


def test_scopes_enforced(ctx, alice):
    client = ctx[0]
    read_only = new_token(client, alice, scopes=["read"]).json()["token"]
    uploader = new_token(client, alice, scopes=["upload"]).json()["token"]
    assert client.get("/assets", headers=bearer(read_only)).status_code == 200
    assert upload(client, bearer(read_only)).status_code == 403
    assert upload(client, bearer(uploader)).status_code == 201
    assert client.get("/assets", headers=bearer(uploader)).status_code == 403


def test_token_cannot_manage_account_or_admin(ctx):
    client, _, Session, _ = ctx
    add_user(Session, email="admin@example.org", admin=True)
    admin = session_headers(client, "admin@example.org")
    token = new_token(client, admin, scopes=["read", "upload", "edit", "delete"]).json()["token"]
    h = bearer(token)
    assert client.get("/auth/me", headers=h).status_code == 200          # identité : autorisé
    assert client.get("/users", headers=h).status_code == 403            # admin : session exigée
    assert new_token(client, h).status_code == 403                      # pas de token créé par token
    assert client.get("/tokens", headers=h).status_code == 403
    assert client.get("/auth/sessions", headers=h).status_code == 403
    assert client.post("/auth/password", headers=h,
                       json={"current_password": PASSWORD, "new_password": "x" * 20}).status_code == 403
    assert client.post("/auth/logout", headers=h).status_code == 403


@pytest.mark.parametrize("payload", [
    {"name": "x", "scopes": [], "expires_in_days": 10},
    {"name": "x", "scopes": ["admin"], "expires_in_days": 10},
    {"name": "x", "scopes": ["read"]},                       # expiration obligatoire
    {"name": "x", "scopes": ["read"], "expires_in_days": 0},
    {"name": "x", "scopes": ["read"], "expires_in_days": 366},   # 1 an au plus
    {"name": "", "scopes": ["read"], "expires_in_days": 10},
])
def test_invalid_creation(ctx, alice, payload):
    assert ctx[0].post("/tokens", headers=alice, json=payload).status_code == 422


def test_token_valid_one_year_at_most(ctx, alice, monkeypatch):
    client = ctx[0]
    r = new_token(client, alice, days=365)
    assert r.status_code == 201
    assert timedelta(days=364) < _parse(r.json()["expires_at"]) - utcnow() <= timedelta(days=365)
    assert client.get("/tokens/policy", headers=alice).json() == {"max_days": 365, "max_active": 20}
    monkeypatch.setenv("API_TOKEN_MAX_DAYS", "3650")                 # réglage au-delà d'un an : ramené à 365
    assert client.get("/tokens/policy", headers=alice).json()["max_days"] == 365
    assert new_token(client, alice, days=366).status_code == 422
    monkeypatch.setenv("API_TOKEN_MAX_DAYS", "30")                   # réglable à la baisse
    assert client.get("/tokens/policy", headers=alice).json()["max_days"] == 30
    r = new_token(client, alice, days=31)
    assert r.status_code == 422 and "30 jours" in r.text


def test_token_policy_requires_a_session(ctx, alice):
    client = ctx[0]
    assert client.get("/tokens/policy").status_code == 401
    token = new_token(client, alice).json()["token"]
    assert client.get("/tokens/policy", headers=bearer(token)).status_code == 403   # gestion des tokens : session seule


def test_create_api_token_refuses_more_than_one_year(ctx, alice):
    from mam.auth import create_api_token
    with ctx[2]() as s:
        user = s.query(User).filter_by(email="alice@example.org").one()
        with pytest.raises(ValueError, match="365"):
            create_api_token(s, user, "x", ["read"], 366)


def _parse(value):
    from datetime import datetime, timezone
    d = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def test_max_active_tokens(ctx, alice, monkeypatch):
    monkeypatch.setenv("API_TOKEN_MAX_PER_USER", "2")
    client = ctx[0]
    assert new_token(client, alice).status_code == 201
    tid = new_token(client, alice).json()["id"]
    assert new_token(client, alice).status_code == 409
    client.delete(f"/tokens/{tid}", headers=alice)
    assert new_token(client, alice).status_code == 201


def test_revocation_is_immediate(ctx, alice):
    client = ctx[0]
    created = new_token(client, alice).json()
    assert client.get("/assets", headers=bearer(created["token"])).status_code == 200
    assert client.delete(f"/tokens/{created['id']}", headers=alice).status_code == 204
    assert client.get("/assets", headers=bearer(created["token"])).status_code == 401
    assert client.get("/tokens", headers=alice).json()[0]["revoked_at"] is not None


def test_expired_token_rejected(ctx, alice):
    client, _, Session, _ = ctx
    token = new_token(client, alice).json()["token"]
    with Session() as s:
        s.query(ApiToken).update({ApiToken.expires_at: utcnow() - timedelta(seconds=1)})
        s.commit()
    assert client.get("/assets", headers=bearer(token)).status_code == 401


def test_deactivated_owner_invalidates_tokens(ctx, alice):
    client, _, Session, _ = ctx
    token = new_token(client, alice).json()["token"]
    with Session() as s:
        s.query(User).update({User.is_active: False})
        s.commit()
    assert client.get("/assets", headers=bearer(token)).status_code == 401


def test_revoke_other_users_token(ctx, alice):
    client, _, Session, _ = ctx
    tid = new_token(client, alice).json()["id"]
    add_user(Session, email="bob@example.org")
    add_user(Session, email="admin@example.org", admin=True)
    bob = session_headers(client, "bob@example.org")
    admin = session_headers(client, "admin@example.org")
    assert client.delete(f"/tokens/{tid}", headers=bob).status_code == 404   # n'en révèle pas l'existence
    assert client.delete(f"/tokens/{tid}", headers=admin).status_code == 204


def test_last_used_at_updated(ctx, alice):
    client = ctx[0]
    token = new_token(client, alice).json()["token"]
    assert client.get("/tokens", headers=alice).json()[0]["last_used_at"] is None
    client.get("/assets", headers=bearer(token))
    assert client.get("/tokens", headers=alice).json()[0]["last_used_at"] is not None


def test_forged_token_rejected(ctx, alice):
    client = ctx[0]
    assert client.get("/assets", headers=bearer(API_TOKEN_PREFIX + "x" * 43)).status_code == 401


def test_audit_without_token_value(ctx, alice, caplog):
    client = ctx[0]
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        created = new_token(client, alice, scopes=["read"]).json()
        upload(client, bearer(created["token"]))                 # refusé : scope manquant
        client.delete(f"/tokens/{created['id']}", headers=alice)
    actions = [(r.action, getattr(r, "reason", None)) for r in caplog.records if getattr(r, "event", "") == "audit"]
    assert actions == [("token_created", None), ("access_denied", "scope_missing"), ("token_revoked", None)]
    assert created["token"] not in " ".join(str(vars(r)) for r in caplog.records)
