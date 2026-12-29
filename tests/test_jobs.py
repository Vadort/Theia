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


def test_worker_shown_except_while_waiting(world):
    client, Session, _, ids = world
    with Session() as s:
        s.get(Derivative, ids["thumb"]).node = "worker-1"
        proxy = s.get(Derivative, ids["proxy"])
        proxy.node, proxy.status = "worker-2", DerivativeStatus.PENDING              # relancé : personne ne l'a encore pris
        s.commit()
    items = {i["id"]: i["node"] for i in client.get("/jobs", headers=login(client, "editor@example.org")).json()["items"]}
    assert items[str(ids["thumb"])] == "worker-1" and items[str(ids["proxy"])] is None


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


# --- Régénération à la demande (menu contextuel « Relancer la création du proxy / de la vignette ») ---

def _regen(client, asset_id, kind, headers, replace=None):
    body = None if replace is None else {"replace": replace}
    return client.post(f"/assets/{asset_id}/derivatives/{kind}/regenerate", headers=headers, json=body)


def test_regenerate_ready_thumbnail_requires_confirmation_then_queues_once(world, caplog):
    client, Session, queue, ids = world
    h = login(client, "editor@example.org")
    r = _regen(client, ids["a1"], "thumbnail", h)
    assert r.status_code == 409 and "confirmer" in r.json()["detail"]
    assert queue.stats("derive")["pending"] == 0
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        r = _regen(client, ids["a1"], "thumbnail", h, replace=True)
    assert r.status_code == 202 and r.json()["id"] == str(ids["thumb"]) and r.json()["status"] == "pending"
    assert queue.stats("derive")["pending"] == 1
    assert "derivative_regenerated" in [rec.action for rec in caplog.records if getattr(rec, "event", None) == "audit"]
    # double clic / second onglet : job équivalent déjà en attente → refus, aucune tâche en double
    again = _regen(client, ids["a1"], "thumbnail", h, replace=True)
    assert again.status_code == 409 and "en attente" in again.json()["detail"]
    with Session() as s:
        s.get(Derivative, ids["thumb"]).status = DerivativeStatus.PROCESSING
        s.commit()
    busy = _regen(client, ids["a1"], "thumbnail", h, replace=True)
    assert busy.status_code == 409 and "en cours" in busy.json()["detail"]
    assert queue.stats("derive")["pending"] == 1


def test_regenerate_failed_proxy_without_confirmation(world):
    client, Session, queue, ids = world
    r = _regen(client, ids["a1"], "proxy", login(client, "editor@example.org"))
    assert r.status_code == 202 and r.json()["id"] == str(ids["proxy"])
    with Session() as s:
        d = s.get(Derivative, ids["proxy"])
        assert d.status is DerivativeStatus.PENDING and d.error is None
    assert queue.stats("derive")["pending"] == 1


def test_regenerate_creates_missing_derivative_once(world):
    client, Session, queue, _ = world
    with Session() as s:
        a = _asset(s, "sans-derive", default_folder(s))
        s.commit()
        aid = a.id
    h = login(client, "editor@example.org")
    r = _regen(client, aid, "proxy", h)
    assert r.status_code == 202 and r.json()["kind"] == "proxy" and r.json()["format"] == "mp4"
    assert _regen(client, aid, "proxy", h).status_code == 409
    with Session() as s:
        rows = s.query(Derivative).filter_by(asset_id=aid).all()
        assert [(d.kind, d.storage_key) for d in rows] == [(DerivativeKind.PROXY, f"derivatives/{aid}/proxy.mp4")]
    assert queue.stats("derive")["pending"] == 1


def test_regenerate_rights_and_media_checks(world):
    client, Session, queue, ids = world
    reader, editor = login(client, "reader@example.org"), login(client, "editor@example.org")
    assert _regen(client, ids["a1"], "proxy", reader).status_code == 403
    with Session() as s:
        hidden_asset = s.get(Derivative, ids["hidden"]).asset_id
        orphan_asset = s.get(Derivative, ids["orphan"]).asset_id
        img = Asset(title="photo", filename="photo.jpg", mime_type="image/jpeg", size_bytes=1, storage_key="originals/photo",
                    folder_id=default_folder(s).id, status=AssetStatus.INDEXED, media_metadata={"detected_kind": "image"})
        s.add(img)
        s.commit()
        img_id = img.id
    assert _regen(client, hidden_asset, "proxy", editor).status_code == 404            # dossier non lisible
    assert _regen(client, ids["a1"], "proxy", None).status_code == 401
    r = _regen(client, orphan_asset, "thumbnail", editor)
    assert r.status_code == 409 and "indexation" in r.json()["detail"]
    r = _regen(client, img_id, "proxy", editor)                                         # pas de proxy pour une image
    assert r.status_code == 409 and "type de média" in r.json()["detail"]
    assert _regen(client, img_id, "thumbnail", editor).status_code == 202
    assert _regen(client, ids["a1"], "pivot", editor).status_code == 422
    assert queue.stats("derive")["pending"] == 1


# --- « Supprimer le job » (menu contextuel de la page Jobs) : retiré de la liste, rien n'est détruit -------------

def _manager(Session):
    with Session() as s:
        _user(s, "manager@example.org", FolderRole.MANAGER, default_folder(s))
        s.commit()


def test_delete_ready_and_failed_jobs_hidden_not_destroyed(world, caplog):
    client, Session, queue, ids = world
    _manager(Session)
    h = login(client, "manager@example.org")
    items = {i["id"]: i for i in client.get("/jobs", headers=h).json()["items"]}
    assert items[str(ids["thumb"])]["can_delete"] is True
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        assert client.delete(f"/jobs/{ids['thumb']}", headers=h).status_code == 204     # terminé
        assert client.delete(f"/jobs/{ids['proxy']}", headers=h).status_code == 204     # en échec
    assert "job_deleted" in [rec.action for rec in caplog.records if getattr(rec, "event", None) == "audit"]
    body = client.get("/jobs", headers=h).json()
    assert {i["id"] for i in body["items"]}.isdisjoint({str(ids["thumb"]), str(ids["proxy"])})
    assert body["counts"]["ready"] == 0 and body["total"] == 1                            # compteurs à jour
    with Session() as s:                                                                  # rien de détruit
        t, p = s.get(Derivative, ids["thumb"]), s.get(Derivative, ids["proxy"])
        assert t.status is DerivativeStatus.READY and p.status is DerivativeStatus.FAILED and t.removed_at
    assert client.delete(f"/jobs/{ids['thumb']}", headers=h).status_code == 404           # déjà supprimé
    assert queue.stats("derive")["pending"] == 0


def test_delete_pending_cancels_and_worker_skips(world):
    client, Session, queue, ids = world
    _manager(Session)
    h = login(client, "manager@example.org")
    assert client.post(f"/jobs/{ids['proxy']}/retry", headers=h).status_code == 202      # en attente, tâche en file
    assert client.delete(f"/jobs/{ids['proxy']}", headers=h).status_code == 204
    with Session() as s:
        d = s.get(Derivative, ids["proxy"])
        assert d.status is DerivativeStatus.FAILED and "annulé" in d.error and d.removed_at is not None
    # la tâche restée en file est ignorée par le worker : pas de traitement, pas de réapparition
    from mam.transcoder.worker import Profile, Transcoder
    called = []
    tr = Transcoder(Session, None, queue, Profile(), timeout=10)
    tr._render = lambda *a, **k: called.append(a)
    task = queue.reserve("derive", timeout=1)
    tr.handle(task)
    assert not called and queue.stats("derive") == {"pending": 0, "processing": 0, "failed": 0}
    with Session() as s:
        assert s.get(Derivative, ids["proxy"]).status is DerivativeStatus.FAILED
    assert str(ids["proxy"]) not in {i["id"] for i in client.get("/jobs", headers=h).json()["items"]}
    # relance depuis la fiche du média (régénération) : le job réapparaît
    r = client.post(f"/assets/{ids['a1']}/derivatives/proxy/regenerate", headers=h)
    assert r.status_code == 202
    assert str(ids["proxy"]) in {i["id"] for i in client.get("/jobs", headers=h).json()["items"]}


def test_delete_processing_refused(world):
    client, Session, _, ids = world
    _manager(Session)
    with Session() as s:
        s.get(Derivative, ids["proxy"]).status = DerivativeStatus.PROCESSING
        s.commit()
    h = login(client, "manager@example.org")
    item = next(i for i in client.get("/jobs", headers=h).json()["items"] if i["id"] == str(ids["proxy"]))
    assert item["can_delete"] is False
    r = client.delete(f"/jobs/{ids['proxy']}", headers=h)
    assert r.status_code == 409 and "en cours" in r.json()["detail"]
    with Session() as s:
        assert s.get(Derivative, ids["proxy"]).removed_at is None


def test_delete_rights_enforced_by_api(world):
    client, Session, _, ids = world
    for email in ("editor@example.org", "reader@example.org"):                           # sans droit « supprimer »
        h = login(client, email)
        assert not any(i["can_delete"] for i in client.get("/jobs", headers=h).json()["items"])
        assert client.delete(f"/jobs/{ids['thumb']}", headers=h).status_code == 403
    assert client.delete(f"/jobs/{ids['hidden']}", headers=login(client, "editor@example.org")).status_code == 404   # illisible
    assert client.delete(f"/jobs/{ids['thumb']}").status_code == 401
    assert client.delete(f"/jobs/{ids['hidden']}", headers=login(client, "admin@example.org")).status_code == 204


def test_reconcile_ignores_cancelled_job(world):
    from datetime import timedelta

    from mam.auth import utcnow
    from mam.reconcile import reconcile
    _, Session, queue, ids = world
    with Session() as s:
        d = s.get(Derivative, ids["proxy"])
        d.status, d.removed_at = DerivativeStatus.PENDING, utcnow()
        d.updated_at = utcnow() - timedelta(hours=2)
        s.commit()
        assert reconcile(s, queue, stale_seconds=60).derive == 0


def test_failed_pivot_not_retried_without_pivot_format(world):
    """Aucun format pivot configuré (défaut) : un ancien pivot en échec ne se relance pas — le transcoder ignorerait
    la tâche et le job resterait « en attente » sans fin. Avec un format configuré, la relance redevient possible."""
    from mam.models import AppSetting
    client, Session, queue, ids = world
    with Session() as s:
        a = s.get(Asset, ids["a1"])
        d = _deriv(s, a, DerivativeKind.PIVOT, DerivativeStatus.FAILED, "espace disque insuffisant")
        d.profile = "mxf_xdcam_hd422"
        s.commit()
        pid = d.id
    h = login(client, "editor@example.org")
    item = next(i for i in client.get("/jobs", headers=h).json()["items"] if i["id"] == str(pid))
    assert item["can_retry"] is False
    r = client.post(f"/jobs/{pid}/retry", headers=h)
    assert r.status_code == 409 and "aucun format pivot" in r.json()["detail"]
    assert queue.stats("derive")["pending"] == 0
    with Session() as s:
        assert s.get(Derivative, pid).status is DerivativeStatus.FAILED                    # rien de modifié
        s.add(AppSetting(key="pivot", value={"profile": "mxf_xdcam_hd422", "auto": False}))
        s.commit()
    item = next(i for i in client.get("/jobs", headers=h).json()["items"] if i["id"] == str(pid))
    assert item["can_retry"] is True
    assert client.post(f"/jobs/{pid}/retry", headers=h).status_code == 202


def test_asset_detail_tells_removed_jobs(world):
    """La fiche reçoit removed_at : un échec retiré de la page Jobs n'y est plus proposé à la relance."""
    client, Session, queue, ids = world
    _manager(Session)
    h = login(client, "manager@example.org")
    assert client.delete(f"/jobs/{ids['proxy']}", headers=h).status_code == 204
    ds = {d["kind"]: d for d in client.get(f"/assets/{ids['a1']}", headers=h).json()["derivatives"]}
    assert ds["proxy"]["removed_at"] and ds["thumbnail"]["removed_at"] is None


def test_list_query_count_does_not_grow_with_jobs(world):
    """Pas de requête par ligne (N+1) : un champ de l'asset absent de load_only serait rechargé asset par asset."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    client, Session, _, _ = world
    h = login(client, "admin@example.org")
    statements = []

    def count(*_args):
        statements.append(1)

    def queries():
        statements.clear()
        event.listen(Engine, "before_cursor_execute", count)
        try:
            body = client.get("/jobs", headers=h).json()
        finally:
            event.remove(Engine, "before_cursor_execute", count)
        assert all(i["asset"]["code"] for i in body["items"])
        return len(statements), len(body["items"])

    before, n_before = queries()
    with Session() as s:
        media = default_folder(s)
        for n in range(6):
            _deriv(s, _asset(s, f"lot-{n}", media), DerivativeKind.PROXY, DerivativeStatus.FAILED, "z")
        s.commit()
    after, n_after = queries()
    assert n_after == n_before + 6 and after == before


def test_list_reads_capabilities_once_per_request(world):
    """jobs.retry et jobs.remove : les droits du compte sont lus une seule fois par requête."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    client, _, _, _ = world
    h = login(client, "editor@example.org")
    seen = []

    def count(_conn, _cursor, statement, *_args):
        if "FROM user_capabilities" in statement:
            seen.append(statement)

    event.listen(Engine, "before_cursor_execute", count)
    try:
        assert client.get("/jobs", headers=h).status_code == 200
    finally:
        event.remove(Engine, "before_cursor_execute", count)
    assert len(seen) == 1
