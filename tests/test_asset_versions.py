"""Fiche média : renommage (titre) et versions successives du fichier original. Droit `edit` pour modifier
(contrôlé par l'API), `read` pour consulter ; original remplacé conservé, dérivés refaits, aucun doublon."""
import io
import logging

import pytest
from sqlalchemy import select

from mam.auth import hash_password
from mam.models import (Asset, AssetStatus, AssetVersion, Derivative, DerivativeKind, DerivativeStatus, FolderGrant,
                        FolderRole, SearchOutbox, User)
from mam.permissions import create_folder

PASSWORD = "mot de passe solide"


@pytest.fixture
def world(ctx):
    """bob : Modification sur Projets, Lecture seule sur Archives, rien sur Direction."""
    client, storage, Session, queue = ctx
    with Session() as s:
        bob = User(email="bob@example.org", password_hash=hash_password(PASSWORD), is_active=True)
        s.add(bob)
        s.flush()
        projets, archives, direction = (create_folder(s, n, None) for n in ("Projets", "Archives", "Direction"))
        s.add_all([FolderGrant(folder_id=projets.id, user_id=bob.id, role=FolderRole.EDITOR),
                   FolderGrant(folder_id=archives.id, user_id=bob.id, role=FolderRole.READER)])
        ids = {}
        for name, folder in (("p", projets), ("a", archives), ("d", direction)):
            a = Asset(title=f"média {name}", filename=f"{name}.mp4", mime_type="video/mp4", size_bytes=3,
                      storage_key=f"originals/{name}", folder_id=folder.id, status=AssetStatus.INDEXED,
                      media_metadata={"detected_kind": "video"}, duration_seconds=2.0)
            s.add(a)
            s.flush()
            ids[name] = a.id
            storage.objects[f"originals/{name}"] = (b"v1!", "video/mp4")
        for kind, key in ((DerivativeKind.THUMBNAIL, "derivatives/p/thumbnail.jpg"), (DerivativeKind.PROXY, "derivatives/p/proxy.mp4")):
            s.add(Derivative(asset_id=ids["p"], kind=kind, status=DerivativeStatus.READY, format="x", storage_key=key))
            storage.objects[key] = (b"d", "x")
        s.commit()
        s.execute(SearchOutbox.__table__.delete())
        s.commit()
    r = client.post("/auth/login", json={"email": "bob@example.org", "password": PASSWORD})
    return client, storage, Session, queue, {"Authorization": f"Bearer {r.json()['access_token']}"}, ids


def new_version(client, h, aid, data=b"version 2", name="P1010261.MOV", mime="application/octet-stream", comment=None):
    form = {"comment": comment} if comment is not None else {}
    return client.post(f"/assets/{aid}/versions", headers=h, data=form, files={"file": (name, io.BytesIO(data), mime)})


# --- Renommage --------------------------------------------------------------------------------------------

def test_rename_with_edit_right_resyncs_search_and_is_audited(world, caplog):
    client, _, Session, _, h, ids = world
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        r = client.patch(f"/assets/{ids['p']}", headers=h, json={"title": "  Journal   de 20 h  "})
    assert r.status_code == 200 and r.json()["title"] == "Journal de 20 h"
    with Session() as s:
        assert s.get(Asset, ids["p"]).title == "Journal de 20 h"
        assert s.scalars(select(SearchOutbox.asset_id)).all() == [ids["p"]]          # index de recherche resynchronisé
    assert "asset_renamed" in [rec.action for rec in caplog.records if getattr(rec, "event", None) == "audit"]


def test_rename_rights_and_validation(world):
    client, _, _, _, h, ids = world
    assert client.patch(f"/assets/{ids['a']}", headers=h, json={"title": "x"}).status_code == 403     # lecture seule
    assert client.patch(f"/assets/{ids['d']}", headers=h, json={"title": "x"}).status_code == 404     # interdit
    assert client.patch(f"/assets/{ids['p']}", json={"title": "x"}).status_code == 401
    for bad in ("", "   ", "x" * 256):
        assert client.patch(f"/assets/{ids['p']}", headers=h, json={"title": bad}).status_code == 422, bad


# --- Versions ---------------------------------------------------------------------------------------------

def test_initial_history_has_one_current_version(world):
    client, _, _, _, h, ids = world
    body = client.get(f"/assets/{ids['p']}/versions", headers=h).json()
    assert body["can_add"] is True and len(body["items"]) == 1
    v = body["items"][0]
    assert v["number"] == 1 and v["current"] is True and v["filename"] == "p.mp4" and v["replaced_at"] is None
    assert client.get(f"/assets/{ids['a']}/versions", headers=h).json()["can_add"] is False           # lecture seule
    assert client.get(f"/assets/{ids['d']}/versions", headers=h).status_code == 404


def test_new_version_keeps_previous_original_redoes_processing(world, caplog):
    client, storage, Session, queue, h, ids = world
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        r = new_version(client, h, ids["p"], comment="Montage final, son mixé")
    assert r.status_code == 201, r.text
    items = r.json()["items"]
    assert [(v["number"], v["current"]) for v in items] == [(2, True), (1, False)]
    assert items[0]["filename"] == "P1010261.MOV" and items[0]["mime_type"] == "video/quicktime"   # type déduit
    assert items[0]["created_by"] == "bob@example.org" and items[0]["comment"] == "Montage final, son mixé"
    assert items[1]["filename"] == "p.mp4" and items[1]["replaced_at"]
    with Session() as s:
        a = s.get(Asset, ids["p"])
        assert a.file_version == 2 and a.status is AssetStatus.PENDING and a.media_metadata is None
        assert a.storage_key.startswith(f"originals/{ids['p']}/") and storage.objects[a.storage_key][0] == b"version 2"
        old = s.scalars(select(AssetVersion)).one()
        assert old.storage_key == "originals/p" and storage.objects["originals/p"][0] == b"v1!"     # ancien conservé
        assert s.scalars(select(Derivative).where(Derivative.asset_id == ids["p"])).all() == []     # dérivés refaits
    assert "derivatives/p/proxy.mp4" not in storage.objects and "derivatives/p/thumbnail.jpg" not in storage.objects
    assert queue.stats("index")["pending"] == 1
    assert "asset_version_added" in [rec.action for rec in caplog.records if getattr(rec, "event", None) == "audit"]
    # détail de l'asset : numéro de version
    assert client.get(f"/assets/{ids['p']}", headers=h).json()["file_version"] == 2


def test_versions_downloadable_and_deleted_with_the_asset(world, ctx):
    client, storage, Session, _, h, ids = world
    assert new_version(client, h, ids["p"]).status_code == 201
    token = client.post("/auth/media-token", headers=h).json()["token"]
    assert client.get(f"/assets/{ids['p']}/versions/1/original?access={token}").content == b"v1!"
    assert client.get(f"/assets/{ids['p']}/versions/2/original?access={token}").content == b"version 2"
    assert client.get(f"/assets/{ids['p']}/versions/7/original?access={token}").status_code == 404
    with Session() as s:
        s.get(Asset, ids["p"]).status = AssetStatus.INDEXED
        current = s.get(Asset, ids["p"]).storage_key
        admin = User(email="root@example.org", password_hash=hash_password(PASSWORD), is_active=True, is_admin=True)
        s.add(admin)
        s.commit()
    ah = {"Authorization": "Bearer " + client.post("/auth/login", json={"email": "root@example.org", "password": PASSWORD}).json()["access_token"]}
    assert client.delete(f"/assets/{ids['p']}", headers=ah).status_code == 204
    assert "originals/p" not in storage.objects and current not in storage.objects                 # toutes les versions


def test_new_version_refused_without_right_while_processing_or_on_network_storage(world):
    client, storage, Session, queue, h, ids = world
    assert new_version(client, h, ids["a"]).status_code == 403
    assert new_version(client, h, ids["d"]).status_code == 404
    assert new_version(client, h, ids["p"], data=b"").status_code == 400
    with Session() as s:
        s.get(Asset, ids["p"]).status = AssetStatus.PROCESSING
        s.commit()
    r = new_version(client, h, ids["p"])
    assert r.status_code == 409 and "traitement en cours" in r.json()["detail"]
    assert list(k for k in storage.objects if k.startswith(f"originals/{ids['p']}/")) == []       # rien envoyé
    assert queue.stats("index")["pending"] == 0


def test_second_version_numbers_continue(world):
    client, _, Session, _, h, ids = world
    assert new_version(client, h, ids["p"], data=b"deux").status_code == 201
    with Session() as s:
        s.get(Asset, ids["p"]).status = AssetStatus.INDEXED
        s.commit()
    items = new_version(client, h, ids["p"], data=b"trois", name="v3.mxf").json()["items"]
    assert [v["number"] for v in items] == [3, 2, 1] and items[0]["mime_type"] == "application/mxf"


# --- Historique des actions -------------------------------------------------------------------------------

def test_history_shows_who_did_what_most_recent_first_without_metadata_values(world):
    """Renommage, métadonnées, régénération d'un proxy, Send to, workflows lancé et déclenché : chaque ligne avec son
    auteur ; valeurs des métadonnées jamais renvoyées ; stockage nommé ; workflow automatique sans auteur."""
    from datetime import datetime, timedelta, timezone

    from mam.models import AuditEvent, Storage, Workflow, WorkflowRun
    client, _, Session, _, h, ids = world
    assert client.patch(f"/assets/{ids['p']}", headers=h, json={"title": "Journal"}).status_code == 200
    assert client.put(f"/assets/{ids['p']}/metadata", headers=h,
                      json={"items": [{"key": "Lieu", "value": "secret de tournage"}]}).status_code == 200
    with Session() as s:
        bob = s.scalars(select(User).where(User.email == "bob@example.org")).one()
        ply = Storage(name="Playout A", protocol="smb", host="nas", share="ply", enabled=True,
                      folder_id=s.get(Asset, ids["p"]).folder_id)
        s.add(ply)
        s.flush()
        now = datetime.now(timezone.utc)
        s.add_all([
            AuditEvent(action="derivative_regenerated", outcome="success", actor_user_id=bob.id, target_type="asset",
                       target_id=str(ids["p"]), details={"kind": "proxy", "job_id": "x"}, created_at=now + timedelta(seconds=1)),
            AuditEvent(action="asset_send_requested", outcome="success", actor_user_id=bob.id, target_type="asset",
                       target_id=str(ids["p"]), details={"storage_id": str(ply.id), "send_id": "y"},
                       created_at=now + timedelta(seconds=2)),
            AuditEvent(action="access_denied", outcome="denied", actor_user_id=bob.id, target_type="asset",
                       target_id=str(ids["p"]), created_at=now + timedelta(seconds=3)),
            AuditEvent(action="asset_renamed", outcome="success", target_type="asset", target_id=str(ids["d"]),
                       details={"new_title": "autre média"}, created_at=now + timedelta(seconds=3))])
        wf = Workflow(name="Enrichir", trigger={}, graph={"nodes": [], "edges": []}, owner_id=bob.id)
        s.add(wf)
        s.flush()
        s.add_all([
            WorkflowRun(workflow_id=wf.id, workflow_version=1, asset_id=ids["p"], trigger_key="manual:1", graph={},
                        triggered_by="manual", started_by=bob.id, status="succeeded", created_at=now + timedelta(seconds=4)),
            WorkflowRun(workflow_id=wf.id, workflow_version=1, asset_id=ids["p"], trigger_key="auto:1", graph={},
                        triggered_by="trigger.media_ready", status="running", created_at=now + timedelta(seconds=5))])
        s.commit()

    r = client.get(f"/assets/{ids['p']}/history", headers=h)
    assert r.status_code == 200
    items = r.json()["items"]
    assert [i["action"] for i in items] == ["workflow_run", "workflow_run", "asset_send_requested",
                                            "derivative_regenerated", "asset_metadata_updated", "asset_renamed"]
    auto, manual, send, regen, meta, rename = items
    assert auto["user"] is None and auto["details"]["manual"] is False and auto["details"]["workflow"] == "Enrichir"
    assert manual["user"]["username"] == "bob@example.org" and manual["details"]["manual"] is True
    assert manual["details"]["status"] == "succeeded"
    assert send["details"] == {"storage": "Playout A"}
    assert regen["details"] == {"kind": "proxy"} and regen["user"]["username"] == "bob@example.org"
    assert "secret de tournage" not in r.text and meta["details"] == {"items": 1}
    assert rename["details"]["new_title"] == "Journal"
    assert r.json()["next_before"] is None

    page = client.get(f"/assets/{ids['p']}/history", headers=h, params={"limit": 2}).json()
    assert [i["action"] for i in page["items"]] == ["workflow_run", "workflow_run"] and page["next_before"]
    rest = client.get(f"/assets/{ids['p']}/history", headers=h, params={"limit": 50, "before": page["next_before"]}).json()
    assert [i["action"] for i in rest["items"]][0] == "asset_send_requested" and len(rest["items"]) == 4


def test_history_needs_read_right(world):
    client, _, _, _, h, ids = world
    assert client.get(f"/assets/{ids['a']}/history", headers=h).status_code == 200      # lecture seule : visible
    assert client.get(f"/assets/{ids['d']}/history", headers=h).status_code == 404      # aucun droit
    assert client.get(f"/assets/{ids['p']}/history").status_code == 401
