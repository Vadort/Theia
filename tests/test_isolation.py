"""Isolation entre dossiers et contrôle d'accès sur toutes les routes."""
import io
import uuid

import pytest
from sqlalchemy import select

from mam.api.main import app
from mam.auth import hash_password
from mam.models import Asset, AssetStatus, AuditEvent, Derivative, DerivativeKind, DerivativeStatus, FolderGrant, \
    FolderRole, User
from mam.permissions import create_folder

PASSWORD = "mot de passe solide"
PUBLIC_ROUTES = {("GET", "/auth/methods"), ("GET", "/auth/oidc/login"), ("GET", "/auth/oidc/callback"), ("POST", "/auth/oidc/session"),
                 ("GET", "/health"), ("GET", "/ready"), ("POST", "/auth/login"),
                 ("GET", "/openapi.json"), ("GET", "/docs"), ("GET", "/docs/oauth2-redirect"), ("GET", "/redoc"),
                 # configuration initiale : publique par nature, fermée (409) dès qu'un admin existe (test_account_setup.py)
                 ("GET", "/setup/status"), ("POST", "/setup"),
                 ("GET", "/integrations/premiere.ccx"), ("GET", "/integrations/aftereffects.ccx"),
                 ("GET", "/integrations/ingest-agent"), ("GET", "/integrations/ingest-agent/{filename}"),   # installeurs, les mêmes pour tous
                          # code du panneau, comme /ui : ni compte ni donnée
                 # adresse de rappel d'un workflow : signature HMAC propre à l'exécution et à la brique (403 sans elle)
                 ("POST", "/workflow-hooks/{run_id}/{node_id}"),
                 # déclencheur Webhook d'un workflow : adresse signée propre au workflow (403 sans elle)
                 ("POST", "/workflow-triggers/{workflow_id}/webhook")}


def test_every_route_requires_authentication(ctx):
    """Toute nouvelle route non protégée fait échouer ce test."""
    import re
    client = ctx[0]
    checked = 0
    # Le schéma OpenAPI liste toutes les routes exposées, quelle que soit la façon de les inclure.
    for path, operations in app.openapi()["paths"].items():
        for method in operations:
            method = method.upper()
            if (method, path) in PUBLIC_ROUTES:
                continue
            concrete = re.sub(r"\{[^}]+\}", str(uuid.uuid4()), path)
            r = client.request(method, concrete)
            assert r.status_code == 401, f"{method} {path} répond {r.status_code} sans authentification"
            checked += 1
    assert checked >= 20


@pytest.fixture
def world(ctx):
    """Deux équipes : A (alice) et B (bob) ; carol lit A sauf A/Confidentiel ; admin voit tout."""
    client, storage, Session, queue = ctx
    with Session() as s:
        team_a = create_folder(s, "Equipe A", None)
        secret_a = create_folder(s, "Confidentiel", team_a)
        team_b = create_folder(s, "Equipe B", None)
        users = {n: User(email=f"{n}@example.org", password_hash=hash_password(PASSWORD), is_admin=n == "admin",
                         is_active=True) for n in ("alice", "bob", "carol", "admin")}
        s.add_all(users.values())
        s.flush()
        s.add_all([
            FolderGrant(folder_id=team_a.id, user_id=users["alice"].id, role=FolderRole.MANAGER),
            FolderGrant(folder_id=team_b.id, user_id=users["bob"].id, role=FolderRole.MANAGER),
            FolderGrant(folder_id=team_a.id, user_id=users["carol"].id, role=FolderRole.READER),
            FolderGrant(folder_id=secret_a.id, user_id=users["carol"].id, role=FolderRole.NONE),
        ])
        assets = {}
        for name, folder in (("a1", team_a), ("a_secret", secret_a), ("b1", team_b)):
            asset = Asset(title=f"Titre {name}", filename=f"{name}.mp4", mime_type="video/mp4", size_bytes=3,
                          storage_key=f"originals/{name}", folder_id=folder.id, status=AssetStatus.INDEXED)
            s.add(asset)
            assets[name] = asset
        s.flush()
        s.add(Derivative(asset_id=assets["a1"].id, kind=DerivativeKind.PROXY, format="mp4", attempts=1,
                         status=DerivativeStatus.FAILED, error="ffmpeg", storage_key="derivatives/a1/proxy.mp4"))
        s.commit()
        ids = {"team_a": team_a.id, "secret_a": secret_a.id, "team_b": team_b.id,
               **{k: v.id for k, v in assets.items()}, **{k: u.id for k, u in users.items()}}
    storage.objects.update({"originals/a1": (b"x", "video/mp4"), "derivatives/a1/proxy.mp4": (b"y", "video/mp4")})

    def login(name):
        r = client.post("/auth/login", json={"email": f"{name}@example.org", "password": PASSWORD})
        return {"Authorization": f"Bearer {r.json()['access_token']}"}

    return client, ids, login, Session, storage, queue


def titles(r):
    assert r.status_code == 200, r.text
    return sorted(a["title"] for a in r.json()["items"])


def test_search_is_isolated(world):
    client, ids, login, *_ = world
    assert titles(client.get("/assets", headers=login("alice"))) == ["Titre a1", "Titre a_secret"]
    assert titles(client.get("/assets", headers=login("bob"))) == ["Titre b1"]
    assert titles(client.get("/assets", headers=login("carol"))) == ["Titre a1"]          # exception `none`
    assert titles(client.get("/assets", headers=login("admin"))) == ["Titre a1", "Titre a_secret", "Titre b1"]
    # Filtrer sur un dossier invisible ne révèle rien.
    assert titles(client.get("/assets", headers=login("bob"), params={"folder_id": str(ids["team_a"])})) == []


def test_get_asset_hidden_as_404(world):
    client, ids, login, *_ = world
    bob, carol = login("bob"), login("carol")
    assert client.get(f"/assets/{ids['a1']}", headers=bob).status_code == 404
    assert client.get(f"/assets/{uuid.uuid4()}", headers=bob).status_code == 404         # même réponse
    assert client.get(f"/assets/{ids['a_secret']}", headers=carol).status_code == 404
    detail = client.get(f"/assets/{ids['a1']}", headers=carol).json()
    assert detail["derivatives"][0]["kind"] == "proxy" and detail["folder_id"] == str(ids["team_a"])


def test_upload_requires_upload_right_on_target_folder(world):
    client, ids, login, *_ = world

    def up(headers, folder):
        return client.post("/assets", headers=headers, data={"title": "t", "folder_id": str(folder)},
                           files={"file": ("x.mp4", io.BytesIO(b"abc"), "video/mp4")})

    assert up(login("alice"), ids["team_a"]).status_code == 201
    assert up(login("alice"), ids["team_b"]).status_code == 404          # dossier invisible
    assert up(login("carol"), ids["team_a"]).status_code == 403          # reader : pas d'upload
    assert up(login("alice"), uuid.uuid4()).status_code == 404


def test_retry_rules(world):
    client, ids, login, Session, _, queue = world
    assert client.post(f"/assets/{ids['a1']}/retry", headers=login("carol")).status_code == 403   # reader
    assert client.post(f"/assets/{ids['a1']}/retry", headers=login("bob")).status_code == 404
    r = client.post(f"/assets/{ids['a1']}/retry", headers=login("alice"))
    assert r.status_code == 202 and r.json() == {"queued": ["proxy"]}
    assert queue.reserve("derive", 0.1).type == "proxy"
    with Session() as s:
        d = s.scalar(select(Derivative).where(Derivative.asset_id == ids["a1"]))
        assert d.status is DerivativeStatus.PENDING and d.error is None
    assert client.post(f"/assets/{ids['b1']}/retry", headers=login("bob")).status_code == 409   # rien en échec


def test_retry_failed_asset_reindexes(world):
    client, ids, login, Session, _, queue = world
    with Session() as s:
        s.get(Asset, ids["b1"]).status = AssetStatus.FAILED
        s.commit()
    assert client.post(f"/assets/{ids['b1']}/retry", headers=login("bob")).json() == {"queued": ["index"]}
    assert queue.reserve("index", 0.1).asset_id == str(ids["b1"])


def test_delete_rules_and_cleanup(world):
    client, ids, login, Session, storage, _ = world
    assert client.delete(f"/assets/{ids['a1']}", headers=login("carol")).status_code == 403
    assert client.delete(f"/assets/{ids['a1']}", headers=login("bob")).status_code == 404
    assert client.delete(f"/assets/{ids['a1']}", headers=login("alice")).status_code == 204
    assert client.get(f"/assets/{ids['a1']}", headers=login("alice")).status_code == 404
    assert storage.objects == {}                                       # original + dérivé supprimés
    with Session() as s:
        assert s.scalar(select(Derivative).where(Derivative.asset_id == ids["a1"])) is None


def test_token_limited_by_scopes_and_root_folder(world):
    client, ids, login, *_ = world
    alice = login("alice")
    token = client.post("/tokens", headers=alice, json={
        "name": "t", "scopes": ["read"], "expires_in_days": 1, "root_folder_id": str(ids["secret_a"])}).json()["token"]
    h = {"Authorization": f"Bearer {token}"}
    assert titles(client.get("/assets", headers=h)) == ["Titre a_secret"]   # sous-arbre seulement
    assert client.get(f"/assets/{ids['a1']}", headers=h).status_code == 404
    assert client.delete(f"/assets/{ids['a_secret']}", headers=h).status_code == 403   # scope delete absent


def test_admin_token_does_not_bypass_folders_as_session(world):
    client, ids, login, *_ = world
    admin = login("admin")
    token = client.post("/tokens", headers=admin, json={
        "name": "t", "scopes": ["read"], "expires_in_days": 1, "root_folder_id": str(ids["team_b"])}).json()["token"]
    assert titles(client.get("/assets", headers={"Authorization": f"Bearer {token}"})) == ["Titre b1"]


def test_asset_without_folder_admin_only(world):
    client, ids, login, Session, *_ = world
    with Session() as s:
        orphan = Asset(title="Orphelin", filename="o.mp4", mime_type="video/mp4", size_bytes=1, storage_key="o")
        s.add(orphan)
        s.commit()
        orphan_id = orphan.id
    assert client.get(f"/assets/{orphan_id}", headers=login("alice")).status_code == 404
    assert client.get(f"/assets/{orphan_id}", headers=login("admin")).status_code == 200


def test_denials_are_audited(world):
    client, ids, login, Session, *_ = world
    client.delete(f"/assets/{ids['a1']}", headers=login("carol"))
    with Session() as s:
        ev = s.scalar(select(AuditEvent).where(AuditEvent.action == "access_denied"))
    assert ev.target_type == "asset" and ev.target_id == str(ids["a1"]) and ev.details["right"] == "delete"
