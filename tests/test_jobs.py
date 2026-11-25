"""Jobs (vignettes, proxys) : liste filtrée par droits, relance contrôlée côté API, sans doublon."""
import logging

import pytest

from mam.auth import hash_password
from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, FolderGrant, FolderRole, User
from mam.permissions import create_folder, default_folder

PASSWORD = "mot de passe solide"


def _user(s, email, role=None, folder=None, admin=False):
    u = User(email=email, password_hash=hash_password(PASSWORD), is_active=True, is_admin=admin)
    s.add(u)
    s.flush()
    if role:
        s.add(FolderGrant(folder_id=folder.id, user_id=u.id, role=role))
    return u


def _asset(s, title, folder, status=AssetStatus.INDEXED):
    a = Asset(title=title, filename=f"{title}.mp4", mime_type="video/mp4", size_bytes=10,
              storage_key=f"originals/{title}", folder_id=folder.id, status=status,
              media_metadata={"detected_kind": "video"}, duration_seconds=4.0)
    s.add(a)
    s.flush()
    return a


def _deriv(s, asset, kind, status, error=None):
    d = Derivative(asset_id=asset.id, kind=kind, status=status, format="jpeg" if kind is DerivativeKind.THUMBNAIL else "mp4",
                   storage_key=f"derivatives/{asset.id}/{kind.value}", attempts=2 if status is DerivativeStatus.FAILED else 1,
                   error=error)
    s.add(d)
    s.flush()
    return d


@pytest.fixture
def world(ctx):
    client, _, Session, queue = ctx
    with Session() as s:
        media = default_folder(s)
        private = create_folder(s, "Privé", None)
        _user(s, "editor@example.org", FolderRole.EDITOR, media)
        _user(s, "reader@example.org", FolderRole.READER, media)
        _user(s, "admin@example.org", admin=True)
        a1 = _asset(s, "reportage", media)
        thumb = _deriv(s, a1, DerivativeKind.THUMBNAIL, DerivativeStatus.READY)
        proxy = _deriv(s, a1, DerivativeKind.PROXY, DerivativeStatus.FAILED, "abandon après 3 tentatives : délai")
        a2 = _asset(s, "secret", private)
        hidden = _deriv(s, a2, DerivativeKind.PROXY, DerivativeStatus.FAILED, "x")
        a3 = _asset(s, "pas-indexe", media, status=AssetStatus.FAILED)
        orphan = _deriv(s, a3, DerivativeKind.THUMBNAIL, DerivativeStatus.FAILED, "y")
        s.commit()
        ids = {"thumb": thumb.id, "proxy": proxy.id, "hidden": hidden.id, "orphan": orphan.id, "a1": a1.id}
    return client, Session, queue, ids


def login(client, email):
    r = client.post("/auth/login", json={"email": email, "password": PASSWORD})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_list_is_limited_to_readable_assets_and_ordered(world):
    client, _, _, ids = world
    body = client.get("/jobs", headers=login(client, "editor@example.org")).json()
    got = [(i["asset"]["title"], i["kind"], i["status"]) for i in body["items"]]
    assert ("secret", "proxy", "failed") not in got
    assert got[-1] == ("reportage", "thumbnail", "ready")              # terminés en dernier
    assert body["total"] == 3 and body["counts"] == {"pending": 0, "processing": 0, "ready": 1, "failed": 2}
    proxy = next(i for i in body["items"] if i["id"] == str(ids["proxy"]))
    assert proxy["can_retry"] is True and proxy["error"].startswith("abandon") and proxy["attempts"] == 2


def test_reader_cannot_retry_and_admin_sees_everything(world):
    client, _, _, ids = world
    items = client.get("/jobs", headers=login(client, "reader@example.org")).json()["items"]
    assert items and not any(i["can_retry"] for i in items)
    admin = client.get("/jobs", headers=login(client, "admin@example.org")).json()
    assert admin["total"] == 4 and any(i["id"] == str(ids["hidden"]) and i["can_retry"] for i in admin["items"])


def test_filters_and_pagination(world):
    client, _, _, ids = world
    h = login(client, "editor@example.org")
    body = client.get("/jobs", headers=h, params={"status": "failed", "kind": "proxy"}).json()
    assert [i["id"] for i in body["items"]] == [str(ids["proxy"])] and body["total"] == 1
    assert client.get("/jobs", headers=h, params={"asset_id": str(ids["a1"])}).json()["total"] == 2
    page = client.get("/jobs", headers=h, params={"limit": 1, "offset": 1}).json()
    assert len(page["items"]) == 1 and page["total"] == 3
    assert client.get("/jobs", headers=h, params={"status": "inconnu"}).status_code == 422


def test_retry_failed_job_once(world, caplog):
    client, Session, queue, ids = world
    h = login(client, "editor@example.org")
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        r = client.post(f"/jobs/{ids['proxy']}/retry", headers=h)
    assert r.status_code == 202 and r.json()["status"] == "pending" and r.json()["can_retry"] is False
    assert queue.stats("derive")["pending"] == 1
    assert "job_retried" in [rec.action for rec in caplog.records if getattr(rec, "event", None) == "audit"]
    with Session() as s:
        d = s.get(Derivative, ids["proxy"])
        assert d.status is DerivativeStatus.PENDING and d.error is None and d.progress is None
    # double clic : la seconde relance est refusée, aucune tâche en double
    second = client.post(f"/jobs/{ids['proxy']}/retry", headers=h)
    assert second.status_code == 409 and "pending" in second.json()["detail"]
    assert queue.stats("derive")["pending"] == 1


def test_retry_rights_enforced_by_api(world):
    client, _, _, ids = world
    assert client.post(f"/jobs/{ids['proxy']}/retry", headers=login(client, "reader@example.org")).status_code == 403
    editor = login(client, "editor@example.org")
    assert client.post(f"/jobs/{ids['hidden']}/retry", headers=editor).status_code == 404   # dossier non lisible
    assert client.post("/jobs/00000000-0000-0000-0000-000000000000/retry", headers=editor).status_code == 404
    assert client.post(f"/jobs/{ids['proxy']}/retry").status_code == 401


def test_retry_refused_when_not_failed_or_asset_not_indexed(world):
    client, _, _, ids = world
    h = login(client, "editor@example.org")
    r = client.post(f"/jobs/{ids['thumb']}/retry", headers=h)
    assert r.status_code == 409 and "ready" in r.json()["detail"]
    r = client.post(f"/jobs/{ids['orphan']}/retry", headers=h)
    assert r.status_code == 409 and "indexation" in r.json()["detail"]


def test_api_token_needs_edit_scope(world):
    client, _, _, ids = world
    h = login(client, "editor@example.org")
    read_only = client.post("/tokens", headers=h, json={"name": "lecture", "scopes": ["read"], "expires_in_days": 1}).json()["token"]
    bearer = {"Authorization": f"Bearer {read_only}"}
    assert client.get("/jobs", headers=bearer).status_code == 200
    assert client.post(f"/jobs/{ids['proxy']}/retry", headers=bearer).status_code == 403
    editor_token = client.post("/tokens", headers=h, json={"name": "ops", "scopes": ["read", "edit"], "expires_in_days": 1}).json()["token"]
    assert client.post(f"/jobs/{ids['proxy']}/retry", headers={"Authorization": f"Bearer {editor_token}"}).status_code == 202


def test_asset_detail_exposes_job_ids_and_progress(world):
    client, Session, _, ids = world
    with Session() as s:
        s.get(Derivative, ids["thumb"]).progress = 100
        s.commit()
    derivs = client.get(f"/assets/{ids['a1']}", headers=login(client, "editor@example.org")).json()["derivatives"]
    thumb = next(d for d in derivs if d["kind"] == "thumbnail")
    assert thumb["id"] == str(ids["thumb"]) and thumb["progress"] == 100 and thumb["attempts"] == 1
