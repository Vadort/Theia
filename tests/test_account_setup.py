"""Compte administrateur initial (/setup), changement de mot de passe imposé, mots de passe interdits."""
import logging

import pytest

from mam.auth import check_password_policy
from mam.models import User
from test_auth import PASSWORD, add_user, bearer, login

ADMIN_PW = "phrase secrète du premier admin"


@pytest.fixture(autouse=True)
def _code(setup_code):
    global CODE
    CODE = setup_code


def setup_admin(client, email="root@example.org", password=ADMIN_PW, code=None):
    return client.post("/setup", json={"email": email, "password": password, "setup_code": CODE if code is None else code})


def test_setup_requires_server_code(ctx, monkeypatch):
    """Sans le code affiché sur le serveur, personne ne prend le premier compte administrateur."""
    client, _, Session, _ = ctx
    assert setup_admin(client, code="").status_code == 403
    assert setup_admin(client, code="0000-0000-0000-0000-0000").status_code == 403
    assert client.post("/setup", json={"email": "root@example.org", "password": ADMIN_PW}).status_code == 403
    assert setup_admin(client, code=CODE.replace("-", "").upper()).status_code == 201       # tirets, casse : indifférents
    with Session() as s:
        assert s.query(User).count() == 1


def test_setup_refused_without_secret_key(ctx, monkeypatch):
    client, _, Session, _ = ctx
    monkeypatch.setenv("MAM_SECRET_KEY", "")
    r = setup_admin(client)
    assert r.status_code == 503 and "MAM_SECRET_KEY" in r.json()["detail"]
    assert client.get("/setup/status").json() == {"needs_setup": True}


def test_setup_code_cli(setup_code, capsys, monkeypatch):
    from mam.cli import main
    assert main(["setup-code"]) == 0 and capsys.readouterr().out.strip() == setup_code
    assert len(setup_code.replace("-", "")) == 20
    monkeypatch.setenv("MAM_SECRET_KEY", "")
    assert main(["setup-code"]) == 2 and "MAM_SECRET_KEY" in capsys.readouterr().err


# --- /setup -----------------------------------------------------------------------------------

def test_setup_open_only_without_admin(ctx):
    client, _, Session, _ = ctx
    assert client.get("/setup/status").json() == {"needs_setup": True}
    r = setup_admin(client)
    assert r.status_code == 201
    body = r.json()
    assert body["is_admin"] is True and body["must_change_password"] is False and ADMIN_PW not in str(body) and "password_hash" not in body
    assert client.get("/setup/status").json() == {"needs_setup": False}
    # le compte créé fonctionne et a tous les droits d'administration
    token = login(client, email="root@example.org", password=ADMIN_PW).json()["access_token"]
    assert client.get("/users", headers=bearer(token)).status_code == 200
    # seconde tentative : refusée, aucun nouveau compte
    assert setup_admin(client, email="intrus@example.org").status_code == 409
    with Session() as s:
        assert s.query(User).count() == 1


def test_setup_closed_when_only_admin_is_deactivated(ctx):
    """Désactiver le dernier administrateur ne doit pas rouvrir la prise de contrôle publique."""
    client, _, Session, _ = ctx
    add_user(Session, email="ancien@example.org", admin=True, active=False)
    assert client.get("/setup/status").json() == {"needs_setup": False}
    assert setup_admin(client).status_code == 409


def test_setup_ignores_ordinary_users(ctx):
    client, _, Session, _ = ctx
    add_user(Session)  # utilisateur sans droits admin (créé en ligne de commande, par exemple)
    assert client.get("/setup/status").json() == {"needs_setup": True}
    assert setup_admin(client).status_code == 201


@pytest.mark.parametrize("payload", [
    {"email": "pas-un-email", "password": ADMIN_PW},
    {"email": "root@example.org", "password": "court"},
    {"email": "root@example.org", "password": "adminadminadmin"},
    {"email": "admin", "password": "adminadminadmin"},
])
def test_setup_validates_input(ctx, payload):
    client, _, _, _ = ctx
    assert client.post("/setup", json={**payload, "setup_code": CODE}).status_code == 422
    assert client.get("/setup/status").json() == {"needs_setup": True}


def test_setup_audited_without_secret(ctx, caplog):
    client, _, _, _ = ctx
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        setup_admin(client)
        setup_admin(client, email="second@example.org")
    actions = [r.action for r in caplog.records if getattr(r, "event", None) == "audit"]
    assert actions == ["initial_admin_created", "access_denied"]
    text = " ".join(str(vars(r)) for r in caplog.records)
    assert ADMIN_PW not in text and "root@example.org" not in text


# --- Aucun compte par défaut ------------------------------------------------------------------

def test_no_default_admin_credentials(ctx):
    client, _, _, _ = ctx
    for email in ("admin", "admin@example.org", "admin@localhost"):
        assert login(client, email=email, password="adminadminadmin").status_code == 401


@pytest.mark.parametrize("pw", ["adminadminadmin", "AdminAdminAdmin", " adminadminadmin "])
def test_known_default_password_refused_everywhere(pw):
    with pytest.raises(ValueError):
        check_password_policy(pw, 12)


def test_default_password_refused_on_change_and_reset(ctx):
    client, _, Session, _ = ctx
    admin_id = add_user(Session, email="admin@example.org", admin=True)
    user_id = add_user(Session)
    admin = bearer(login(client, email="admin@example.org").json()["access_token"])
    assert client.patch(f"/users/{user_id}", headers=admin, json={"password": "adminadminadmin"}).status_code == 422
    assert client.post("/users", headers=admin, json={"email": "x@example.org", "password": "adminadminadmin"}).status_code == 422
    r = client.post("/auth/password", headers=admin, json={"current_password": PASSWORD, "new_password": "adminadminadmin"})
    assert r.status_code == 422 and admin_id


# --- Changement imposé ------------------------------------------------------------------------

def _admin_creates_carol(client, Session):
    add_user(Session, email="admin@example.org", admin=True)
    admin = bearer(login(client, email="admin@example.org").json()["access_token"])
    r = client.post("/users", headers=admin, json={"email": "carol@example.org", "password": "mot de passe initial"})
    assert r.status_code == 201 and r.json()["must_change_password"] is True
    return admin, r.json()["id"]


def test_user_created_by_admin_must_change_password(ctx):
    client, _, Session, _ = ctx
    _admin_creates_carol(client, Session)
    carol = bearer(login(client, email="carol@example.org", password="mot de passe initial").json()["access_token"])
    me = client.get("/auth/me", headers=carol)
    assert me.status_code == 200 and me.json()["must_change_password"] is True
    # tout le reste est refusé côté API, pas seulement masqué dans l'interface
    for method, path in [("GET", "/assets"), ("GET", "/folders"), ("GET", "/auth/sessions"), ("GET", "/tokens"),
                         ("POST", "/tokens")]:
        r = client.request(method, path, headers=carol, json={"name": "t", "scopes": ["read"]} if method == "POST" else None)
        assert r.status_code == 403 and "changement de mot de passe" in r.json()["detail"], path
    # même mot de passe : refusé
    same = client.post("/auth/password", headers=carol,
                       json={"current_password": "mot de passe initial", "new_password": "mot de passe initial"})
    assert same.status_code == 422
    r = client.post("/auth/password", headers=carol,
                    json={"current_password": "mot de passe initial", "new_password": "mon propre mot de passe"})
    assert r.status_code == 204
    assert client.get("/auth/me", headers=carol).json()["must_change_password"] is False
    assert client.get("/assets", headers=carol).status_code == 200


def test_admin_reset_forces_change_again(ctx):
    client, _, Session, _ = ctx
    admin, carol_id = _admin_creates_carol(client, Session)
    carol = bearer(login(client, email="carol@example.org", password="mot de passe initial").json()["access_token"])
    client.post("/auth/password", headers=carol,
                json={"current_password": "mot de passe initial", "new_password": "mon propre mot de passe"})
    assert client.patch(f"/users/{carol_id}", headers=admin, json={"password": "nouveau mot de passe admin"}).status_code == 200
    carol = bearer(login(client, email="carol@example.org", password="nouveau mot de passe admin").json()["access_token"])
    assert client.get("/auth/me", headers=carol).json()["must_change_password"] is True
    assert client.get("/assets", headers=carol).status_code == 403


def test_forced_change_logout_allowed_and_denial_audited(ctx, caplog):
    client, _, Session, _ = ctx
    _admin_creates_carol(client, Session)
    carol = bearer(login(client, email="carol@example.org", password="mot de passe initial").json()["access_token"])
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        client.get("/assets", headers=carol)
    denied = [r for r in caplog.records if getattr(r, "action", None) == "access_denied"]
    assert denied and denied[0].reason == "password_change_required"
    assert client.post("/auth/logout", headers=carol).status_code == 204
