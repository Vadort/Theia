import logging
import uuid
from datetime import timedelta

import pytest

from mam.auth import (SESSION_PREFIX, authenticate, create_session, hash_password, hash_token, resolve_session,
                      utcnow, verify_password)
from mam.models import User, UserSession

PASSWORD = "correct horse battery"


def add_user(Session, email="alice@example.org", password=PASSWORD, admin=False, active=True):
    with Session() as s:
        user = User(email=email, password_hash=hash_password(password), is_admin=admin, is_active=active)
        s.add(user)
        s.commit()
        return user.id


def login(client, email="alice@example.org", password=PASSWORD):
    return client.post("/auth/login", json={"email": email, "password": password})


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


# --- Mots de passe ---------------------------------------------------------------------------

def test_password_hash_roundtrip_and_salt():
    h1, h2 = hash_password("secret-123456"), hash_password("secret-123456")
    assert h1 != h2 and h1.startswith("scrypt$")
    assert verify_password("secret-123456", h1)
    assert not verify_password("secret-1234567", h1)
    assert not verify_password("x", "garbage")


def test_authenticate_rules(ctx):
    _, _, Session, _ = ctx
    add_user(Session)
    add_user(Session, email="bob@example.org", active=False)
    with Session() as s:
        assert authenticate(s, "  ALICE@example.org ", PASSWORD) is not None
        assert authenticate(s, "alice@example.org", "wrong") is None
        assert authenticate(s, "nobody@example.org", PASSWORD) is None
        assert authenticate(s, "bob@example.org", PASSWORD) is None  # compte désactivé


# --- Connexion, sessions ----------------------------------------------------------------------

def test_login_me_logout(ctx):
    client, _, Session, _ = ctx
    add_user(Session)
    r = login(client)
    assert r.status_code == 200
    token = r.json()["access_token"]
    assert token.startswith(SESSION_PREFIX)
    with Session() as s:  # jeton jamais stocké en clair
        stored = s.query(UserSession).one()
        assert stored.token_hash == hash_token(token) and token not in stored.token_hash
    me = client.get("/auth/me", headers=bearer(token))
    assert me.status_code == 200 and me.json()["email"] == "alice@example.org"
    assert "password_hash" not in me.json()
    assert client.post("/auth/logout", headers=bearer(token)).status_code == 204
    assert client.get("/auth/me", headers=bearer(token)).status_code == 401


def test_bad_credentials_same_answer(ctx):
    client, _, Session, _ = ctx
    add_user(Session)
    a, b = login(client, password="wrong"), login(client, email="nobody@example.org")
    assert a.status_code == b.status_code == 401 and a.json() == b.json()


@pytest.mark.parametrize("header", [None, "Bearer", "Basic abc", "Bearer mam_sess_inconnu", "Bearer autre"])
def test_missing_or_invalid_token(ctx, header):
    client = ctx[0]
    r = client.get("/auth/me", headers={"Authorization": header} if header else {})
    assert r.status_code == 401 and r.headers["WWW-Authenticate"] == "Bearer"


def test_session_expiry_and_idle_timeout(ctx):
    _, _, Session, _ = ctx
    user_id = add_user(Session)
    with Session() as s:
        token, session = create_session(s, s.get(User, user_id), ttl_seconds=3600)
        assert resolve_session(s, token, idle_seconds=600) is not None
        session.last_seen_at = utcnow() - timedelta(seconds=601)  # inactif trop longtemps
        s.commit()
        assert resolve_session(s, token, idle_seconds=600) is None
        session.last_seen_at = utcnow()
        session.expires_at = utcnow() - timedelta(seconds=1)  # expiration absolue
        s.commit()
        assert resolve_session(s, token, idle_seconds=600) is None


def test_deactivated_user_loses_session(ctx):
    client, _, Session, _ = ctx
    user_id = add_user(Session)
    token = login(client).json()["access_token"]
    with Session() as s:
        s.get(User, user_id).is_active = False
        s.commit()
    assert client.get("/auth/me", headers=bearer(token)).status_code == 401


def test_list_and_revoke_own_sessions(ctx):
    client, _, Session, _ = ctx
    add_user(Session)
    add_user(Session, email="bob@example.org")
    t1, t2 = login(client).json()["access_token"], login(client).json()["access_token"]
    bob = login(client, email="bob@example.org").json()["access_token"]
    sessions = client.get("/auth/sessions", headers=bearer(t1)).json()
    assert len(sessions) == 2 and sum(s["current"] for s in sessions) == 1
    other = next(s["id"] for s in sessions if not s["current"])
    bob_session = client.get("/auth/sessions", headers=bearer(bob)).json()[0]["id"]
    assert client.delete(f"/auth/sessions/{bob_session}", headers=bearer(t1)).status_code == 404  # pas la sienne
    assert client.delete(f"/auth/sessions/{other}", headers=bearer(t1)).status_code == 204
    assert client.get("/auth/me", headers=bearer(t2)).status_code == 401
    assert client.get("/auth/me", headers=bearer(bob)).status_code == 200


def test_change_password_revokes_other_sessions(ctx):
    client, _, Session, _ = ctx
    add_user(Session)
    current, other = login(client).json()["access_token"], login(client).json()["access_token"]
    new = "un tout nouveau mot de passe"
    r = client.post("/auth/password", headers=bearer(current), json={"current_password": "wrong", "new_password": new})
    assert r.status_code == 403
    r = client.post("/auth/password", headers=bearer(current), json={"current_password": PASSWORD, "new_password": "court"})
    assert r.status_code == 422
    r = client.post("/auth/password", headers=bearer(current), json={"current_password": PASSWORD, "new_password": new})
    assert r.status_code == 204
    assert client.get("/auth/me", headers=bearer(current)).status_code == 200
    assert client.get("/auth/me", headers=bearer(other)).status_code == 401
    assert login(client).status_code == 401 and login(client, password=new).status_code == 200


# --- Limitation des tentatives -----------------------------------------------------------------

def test_login_rate_limited_per_account(ctx):
    client, _, Session, _ = ctx
    add_user(Session)
    for _ in range(3):
        assert login(client, password="wrong").status_code == 401
    blocked = login(client)  # même le bon mot de passe est refusé pendant la fenêtre
    assert blocked.status_code == 429 and int(blocked.headers["Retry-After"]) > 0


def test_success_resets_account_counter(ctx):
    client, _, Session, _ = ctx
    add_user(Session)
    for _ in range(2):
        login(client, password="wrong")
    assert login(client).status_code == 200
    for _ in range(2):
        assert login(client, password="wrong").status_code == 401


def test_login_rate_limited_per_ip(ctx):
    client, _, Session, _ = ctx
    add_user(Session)
    for i in range(10):  # comptes différents, même IP
        login(client, email=f"u{i}@example.org", password="wrong")
    assert login(client).status_code == 429


# --- Administration des utilisateurs -----------------------------------------------------------

def test_users_admin_only(ctx):
    client, _, Session, _ = ctx
    add_user(Session)
    token = login(client).json()["access_token"]
    assert client.get("/users", headers=bearer(token)).status_code == 403
    assert client.get("/users").status_code == 401


def test_admin_creates_and_deactivates_user(ctx):
    client, _, Session, _ = ctx
    add_user(Session, email="admin@example.org", admin=True)
    admin = bearer(login(client, email="admin@example.org").json()["access_token"])
    r = client.post("/users", headers=admin, json={"email": "Carol@Example.org", "password": "mot de passe solide"})
    assert r.status_code == 201 and r.json()["email"] == "carol@example.org"
    assert client.post("/users", headers=admin, json={"email": "carol@example.org", "password": "mot de passe solide"}).status_code == 409
    assert client.post("/users", headers=admin, json={"email": "pas-un-email", "password": "mot de passe solide"}).status_code == 422
    assert client.post("/users", headers=admin, json={"email": "d@example.org", "password": "court"}).status_code == 422
    carol = login(client, email="carol@example.org", password="mot de passe solide").json()["access_token"]
    user_id = r.json()["id"]
    assert client.patch(f"/users/{user_id}", headers=admin, json={"is_active": False}).json()["is_active"] is False
    assert client.get("/auth/me", headers=bearer(carol)).status_code == 401  # sessions révoquées


def test_admin_cannot_lock_himself_out(ctx):
    client, _, Session, _ = ctx
    admin_id = add_user(Session, email="admin@example.org", admin=True)
    admin = bearer(login(client, email="admin@example.org").json()["access_token"])
    assert client.patch(f"/users/{admin_id}", headers=admin, json={"is_admin": False}).status_code == 400


def test_audit_logs_never_contain_secrets(ctx, caplog):
    client, _, Session, _ = ctx
    add_user(Session)
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        login(client, password="wrong-password-xyz")
        token = login(client).json()["access_token"]
    actions = [r.action for r in caplog.records if getattr(r, "event", None) == "audit"]
    assert actions == ["login_failed", "login"]
    text = " ".join(str(vars(r)) for r in caplog.records)
    assert PASSWORD not in text and "wrong-password-xyz" not in text and token not in text
    assert "alice@example.org" not in text


def test_login_refused_when_redis_down(ctx, monkeypatch):
    import redis

    from mam.api.deps import get_login_limiter
    from mam.api.main import app

    client, _, Session, _ = ctx
    add_user(Session)
    limiter = app.dependency_overrides[get_login_limiter]()

    def down(*_):
        raise redis.ConnectionError("down")

    monkeypatch.setattr(limiter, "check", down)
    assert login(client).status_code == 503


def test_admin_unblocks_a_login(ctx):
    """« Trop de tentatives » : levé tout de suite par un administrateur, et par lui seul."""
    client, _, Session, _ = ctx
    alice = add_user(Session)
    add_user(Session, email="admin@example.org", admin=True)
    add_user(Session, email="bob@example.org")
    admin = bearer(login(client, email="admin@example.org").json()["access_token"])
    bob = bearer(login(client, email="bob@example.org").json()["access_token"])
    url = f"/users/{alice}/unlock"
    assert client.post(url, headers=admin).json() == {"was_blocked": False}
    for _ in range(3):
        login(client, password="wrong")
    assert login(client).status_code == 429
    assert client.post(url, headers=bob).status_code == 403 and client.post(url).status_code == 401
    assert login(client).status_code == 429
    assert client.post(url, headers=admin).json() == {"was_blocked": True}
    assert login(client).status_code == 200
    for i in range(10):                       # adresse bloquée par d'autres comptes : alice est débloquée aussi
        login(client, email=f"u{i}@example.org", password="wrong")
    assert login(client).status_code == 429
    assert client.post(url, headers=admin).json() == {"was_blocked": True}
    assert login(client).status_code == 200
    assert client.post(f"/users/{uuid.uuid4()}/unlock", headers=admin).status_code == 404


# --- Audit de sécurité : blocage de compte, mot de passe propre ---------------------------------

def test_failures_from_one_ip_do_not_lock_account_elsewhere(ctx):
    """Quelqu'un qui connaît un identifiant ne bloque plus son titulaire depuis une autre machine."""
    from mam.api.deps import get_login_limiter
    from mam.api.main import app
    from mam.auth import TooManyAttempts
    limiter = app.dependency_overrides[get_login_limiter]()
    for _ in range(limiter.max_account):
        limiter.failure("alice@example.org", "203.0.113.9")
    with pytest.raises(TooManyAttempts):
        limiter.check("alice@example.org", "203.0.113.9")       # l'attaquant est bloqué
    limiter.check("alice@example.org", "198.51.100.7")          # le titulaire, ailleurs, peut se connecter


def test_distributed_failures_still_lock_account(ctx):
    from mam.api.deps import get_login_limiter
    from mam.api.main import app
    from mam.auth import TooManyAttempts
    limiter = app.dependency_overrides[get_login_limiter]()
    for i in range(limiter.max_account * limiter.GLOBAL_FACTOR):
        limiter.failure("alice@example.org", f"10.0.{i // 250}.{i % 250}")
    with pytest.raises(TooManyAttempts):
        limiter.check("alice@example.org", "198.51.100.7")


def test_admin_cannot_reset_own_password_without_current(ctx):
    """Son propre mot de passe : POST /auth/password (ancien exigé), jamais PATCH /users/{soi}."""
    client, _, Session, _ = ctx
    add_user(Session, email="admin@example.org", admin=True)
    token = login(client, email="admin@example.org").json()["access_token"]
    me = client.get("/auth/me", headers=bearer(token)).json()["id"]
    r = client.patch(f"/users/{me}", headers=bearer(token), json={"password": "nouveau mot de passe pirate"})
    assert r.status_code == 400 and "Mon compte" in r.json()["detail"]
    assert client.get("/auth/me", headers=bearer(token)).status_code == 200    # session intacte
    assert login(client, email="admin@example.org").status_code == 200        # ancien mot de passe inchangé


def test_single_session_setting(ctx):
    """Paramètres → Connexions : plusieurs sessions par défaut ; sur option, une connexion ferme la précédente."""
    client, _, Session, _ = ctx
    add_user(Session, admin=True)
    add_user(Session, email="bob@example.org")
    token = lambda email: login(client, email).json()["access_token"]           # noqa: E731
    works = lambda t: client.get("/auth/me", headers=bearer(t)).status_code == 200   # noqa: E731
    a1, a2, b1 = token("alice@example.org"), token("alice@example.org"), token("bob@example.org")
    assert works(a1) and works(a2) and works(b1)
    assert client.get("/settings/sessions", headers=bearer(a1)).json() == {"single": False}
    assert client.put("/settings/sessions", headers=bearer(b1), json={"single": True}).status_code == 403
    assert client.put("/settings/sessions", headers=bearer(a1), json={"single": True}).json() == {"single": True}
    assert works(a1) and works(a2)                    # rien n'est fermé au moment du réglage
    a3 = token("alice@example.org")
    assert works(a3) and not works(a1) and not works(a2) and works(b1)
    assert login(client, "alice@example.org", "mauvais mot de passe").status_code == 401 and works(a3)
    events = client.get("/audit?action=login", headers=bearer(a3)).json()
    assert events[0]["details"]["sessions_closed"] == 2 and events[0]["actor_name"]
    assert client.put("/settings/sessions", headers=bearer(a3), json={"single": False}).status_code == 200
    a4 = token("alice@example.org")
    assert works(a3) and works(a4)
