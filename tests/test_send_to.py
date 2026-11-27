"""« Send to » vers un stockage de playout (étiquette ply) :
- source : format pivot prêt, original conforme (aucun transcodage), aucun pivot configuré, attente puis échec du pivot ;
- anti-écrasement : nom existant refusé avec un nom libre proposé, remplacement seulement sur confirmation, fichier
  apparu pendant la copie conservé, jamais de fichier incomplet sous le nom final ;
- suivi et relance : en attente, en cours, terminé, en échec, relance unique (pas de double relance) ;
- droits : lecture du média + dépôt dans le dossier du stockage de playout, vérifiés par l'API ;
- stockages ply : jamais indexés ni surveillés (API, planificateur, scans, revérification), refusés comme cible d'ingest."""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from mam.auth import hash_password
from mam.models import (AppSetting, Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, FolderGrant,
                        FolderRole, IngestSource, SendJob, Storage, StoragePendingFile, StorageScan, User)
from mam.permissions import create_folder
from mam.send import Sender, default_filename, suggest_name, validate_filename
from mam.storage import ObjectNotFound
from test_storages import FakeMounterClient, api, scan_env, smb  # noqa: F401  (fixtures)

PASSWORD = "mot de passe de test 42"
PIVOT = b"MXF-PIVOT" * 100
ORIGINAL = b"ORIGINAL" * 50


class Store:
    """Stockage objet en mémoire (pivots, originaux)."""

    def __init__(self, objects=None, fail_after: int | None = None):
        self.objects, self.fail_after = dict(objects or {}), fail_after

    def download(self, key, fileobj):
        if key not in self.objects:
            raise ObjectNotFound(key)
        data = self.objects[key]
        if self.fail_after is not None:
            fileobj.write(data[: self.fail_after])
            raise OSError(5, "Input/output error")
        for i in range(0, len(data), 64):
            fileobj.write(data[i:i + 64])


@pytest.fixture
def env(api):
    client, Session, queue, fake, folders, login, root = api
    with Session() as s:
        ply_folder = create_folder(s, "Playout", None)
        op = User(email="operateur@example.org", password_hash=hash_password(PASSWORD), is_admin=False)
        s.add(op)
        s.flush()
        # opérateur : lecture du NAS (médias), dépôt dans le dossier du stockage de playout
        s.add_all([FolderGrant(folder_id=folders["nas"], user_id=op.id, role=FolderRole.READER),
                   FolderGrant(folder_id=ply_folder.id, user_id=op.id, role=FolderRole.CONTRIBUTOR)])
        ply = Storage(name="Playout A", protocol="smb", host="ply.local", share="air", options={}, read_only=False,
                      folder_id=ply_folder.id, state="mounted", tags=["ply"], scan_interval_minutes=0)
        nas = Storage(name="NAS rushes", protocol="nfs", host="nas", share="/v", options={}, read_only=False,
                      folder_id=folders["nas"], state="mounted")
        asset = Asset(title="JT 13h — ouverture", filename="jt.mov", mime_type="video/quicktime", size_bytes=len(ORIGINAL),
                      storage_key="originals/jt", folder_id=folders["nas"], status=AssetStatus.INDEXED,
                      media_metadata={"detected_kind": "video"})
        s.add_all([ply, nas, asset])
        s.commit()
        ids = {"ply": ply.id, "nas": nas.id, "asset": asset.id, "ply_folder": ply_folder.id}
    (root / str(ids["ply"])).mkdir(parents=True)

    def login_op():
        r = client.post("/auth/login", json={"email": "operateur@example.org", "password": PASSWORD})
        return {"Authorization": f"Bearer {r.json()['access_token']}"}
    return client, Session, queue, folders, login, login_op, root, ids


def pivot(Session, asset_id, status=DerivativeStatus.READY, uses_original=False, profile="mxf_xdcam_hd422", error=None):
    with Session() as s:
        s.add(Derivative(asset_id=asset_id, kind=DerivativeKind.PIVOT, format="mxf", profile=profile, status=status,
                         storage_key=f"derivatives/{asset_id}/pivot.mxf", uses_original=uses_original,
                         size_bytes=len(ORIGINAL) if uses_original else len(PIVOT), attempts=1, error=error))
        s.commit()


def sender(Session, queue, root, store=None, **kw):
    store = store or Store({"originals/jt": ORIGINAL})
    return Sender(Session, store, queue, str(root), require_mount=False, **kw)


def job(Session, send_id):
    with Session() as s:
        return s.get(SendJob, uuid.UUID(send_id))


def ply_file(root, ids, rel):
    return root / str(ids["ply"]) / rel


# --- Source envoyée ---------------------------------------------------------------------------------

def test_ready_pivot_is_sent_without_transcoding_and_written_atomically(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    pivot(Session, ids["asset"])
    h = login_op()
    opts = client.get(f"/assets/{ids['asset']}/send-options", headers=h).json()
    assert [t["name"] for t in opts["targets"]] == ["Playout A"]                 # ply seulement (pas le NAS indexé)
    assert opts["source"]["state"] == "ready" and opts["source"]["source"] == "pivot"
    assert opts["default_filename"] == "JT 13h - ouverture.mxf"
    r = client.post(f"/assets/{ids['asset']}/sends", headers=h, json={"storage_id": str(ids["ply"]), "storage_subdir": "Antenne"})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    assert r.json()["status"] == "pending" and r.json()["path"] == "Antenne/JT 13h - ouverture.mxf"
    store = Store({f"derivatives/{ids['asset']}/pivot.mxf": PIVOT})
    assert sender(Session, queue, root, store).run_once() is True
    j = job(Session, sid)
    assert j.status == "done" and j.source == "pivot" and j.bytes_done == len(PIVOT) and j.attempts == 1
    assert ply_file(root, ids, "Antenne/JT 13h - ouverture.mxf").read_bytes() == PIVOT
    assert not [p for p in os.listdir(root / str(ids["ply"]) / "Antenne") if p.endswith(".partial")]
    assert queue.r.llen("mam:q:derive") == 0                                    # aucun transcodage demandé
    out = client.get(f"/assets/{ids['asset']}/sends", headers=h).json()
    assert out[0]["status"] == "done" and out[0]["status_label"] == "Terminé" and out[0]["progress"] == 100


def test_conform_original_sent_as_is(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    pivot(Session, ids["asset"], uses_original=True)
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"])})
    sender(Session, queue, root).run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "done" and j.source == "original" and "sans transcodage" in j.source_label
    assert ply_file(root, ids, "JT 13h - ouverture.mxf").read_bytes() == ORIGINAL


def test_no_pivot_configured_sends_original(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    with Session() as s:
        s.add(AppSetting(key="pivot", value={"profile": "none", "auto": False}))
        s.commit()
    opts = client.get(f"/assets/{ids['asset']}/send-options", headers=login_op()).json()
    assert opts["source"]["source"] == "original" and opts["default_filename"].endswith(".mov")
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"])})
    sender(Session, queue, root).run_once()
    assert job(Session, r.json()["id"]).status == "done"
    assert ply_file(root, ids, "JT 13h - ouverture.mov").read_bytes() == ORIGINAL


def test_waits_for_pivot_then_sends_and_fails_clearly_if_pivot_fails(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"])})
    assert r.status_code == 201 and "à produire" in r.json()["detail"]
    assert queue.r.llen("mam:q:derive") == 1                                    # pivot demandé, une seule fois
    s = sender(Session, queue, root, Store({f"derivatives/{ids['asset']}/pivot.mxf": PIVOT}))
    assert s.run_once() is False and job(Session, r.json()["id"]).status == "pending"
    with Session() as db:
        d = db.scalar(select(Derivative).where(Derivative.asset_id == ids["asset"]))
        d.status, d.size_bytes = DerivativeStatus.READY, len(PIVOT)
        db.commit()
    assert s.run_once() is True and job(Session, r.json()["id"]).status == "done"
    # second envoi : pivot en échec → envoi en échec, explication claire
    with Session() as db:
        db.scalar(select(Derivative).where(Derivative.asset_id == ids["asset"])).status = DerivativeStatus.FAILED
        db.commit()
    r2 = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"]), "filename": "b.mxf"})
    with Session() as db:                                                       # le pivot relancé échoue à nouveau
        db.scalar(select(Derivative).where(Derivative.asset_id == ids["asset"])).status = DerivativeStatus.FAILED
        db.commit()
    s.run_once()
    j = job(Session, r2.json()["id"])
    assert j.status == "failed" and "format pivot" in j.error and "relancez" in j.error


# --- Anti-écrasement ---------------------------------------------------------------------------------

def test_existing_name_refused_with_suggestion_then_overwrite_on_confirmation(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    pivot(Session, ids["asset"])
    ply_file(root, ids, "JT.mxf").write_bytes(b"ancien")
    h = login_op()
    body = {"storage_id": str(ids["ply"]), "filename": "JT.mxf"}
    r = client.post(f"/assets/{ids['asset']}/sends", headers=h, json=body)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "exists" and r.json()["detail"]["suggestion"] == "JT (2).mxf"
    with Session() as s:
        assert s.scalar(select(SendJob)) is None                               # rien n'est lancé
    r = client.post(f"/assets/{ids['asset']}/sends", headers=h, json={**body, "overwrite": True})
    assert r.status_code == 201
    sender(Session, queue, root, Store({f"derivatives/{ids['asset']}/pivot.mxf": PIVOT})).run_once()
    assert ply_file(root, ids, "JT.mxf").read_bytes() == PIVOT


def test_file_appearing_before_copy_is_never_overwritten(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    pivot(Session, ids["asset"])
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"]), "filename": "x.mxf"})
    ply_file(root, ids, "x.mxf").write_bytes(b"pose par le playout")
    sender(Session, queue, root, Store({f"derivatives/{ids['asset']}/pivot.mxf": PIVOT})).run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "failed" and "existe déjà" in j.error
    assert ply_file(root, ids, "x.mxf").read_bytes() == b"pose par le playout"


def test_duplicate_active_send_refused(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    pivot(Session, ids["asset"])
    body = {"storage_id": str(ids["ply"]), "filename": "a.mxf"}
    assert client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json=body).status_code == 201
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json=body)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "duplicate"


@pytest.mark.parametrize("name", ["../evil.mxf", "a/b.mxf", ".cache", "", "x" * 201, "a\x00b"])
def test_invalid_filenames_refused(env, name):
    client, Session, queue, folders, login, login_op, root, ids = env
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"]), "filename": name or " "})
    assert r.status_code == 422 and "filename" in r.json()["detail"][0]["loc"]


def test_filename_helpers():
    assert default_filename("JT/13h: ouverture?", "mxf") == "JT_13h_ ouverture.mxf"
    assert validate_filename("  Sujet été (v2).mxf ") == "Sujet été (v2).mxf"
    with pytest.raises(ValueError):
        validate_filename("a/b")


def test_suggest_name(tmp_path):
    (tmp_path / "a.mxf").write_bytes(b"")
    (tmp_path / "a (2).mxf").write_bytes(b"")
    assert suggest_name(str(tmp_path), "a.mxf") == "a (3).mxf"


# --- Suivi, erreurs et relance ------------------------------------------------------------------------

def test_transient_error_retried_then_failed_and_partial_removed(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    pivot(Session, ids["asset"])
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"])})
    broken = Store({f"derivatives/{ids['asset']}/pivot.mxf": PIVOT}, fail_after=100)
    s = sender(Session, queue, root, broken)
    for attempt in (1, 2):
        s.run_once()
        j = job(Session, r.json()["id"])
        assert j.status == "pending" and j.attempts == attempt and "nouvel essai" in j.detail
    s.run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "failed" and "3 tentatives" in j.error
    assert os.listdir(root / str(ids["ply"])) == []                            # ni fichier final ni fichier partiel


def test_retry_failed_send_once_with_new_name(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    pivot(Session, ids["asset"])
    h = login_op()
    r = client.post(f"/assets/{ids['asset']}/sends", headers=h, json={"storage_id": str(ids["ply"]), "filename": "a.mxf"})
    sid = r.json()["id"]
    assert client.post(f"/sends/{sid}/retry", headers=h, json={}).status_code == 409   # pas en échec : refus
    with Session() as s:
        j = s.get(SendJob, uuid.UUID(sid))
        j.status, j.error = "failed", "test"
        s.commit()
    ply_file(root, ids, "a.mxf").write_bytes(b"x")
    r = client.post(f"/sends/{sid}/retry", headers=h, json={})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "exists"
    r = client.post(f"/sends/{sid}/retry", headers=h, json={"filename": "a (2).mxf"})
    assert r.status_code == 202 and r.json()["status"] == "pending" and r.json()["filename"] == "a (2).mxf"
    assert client.post(f"/sends/{sid}/retry", headers=h, json={}).status_code == 409   # double clic : une seule relance
    sender(Session, queue, root, Store({f"derivatives/{ids['asset']}/pivot.mxf": PIVOT})).run_once()
    assert ply_file(root, ids, "a (2).mxf").read_bytes() == PIVOT and ply_file(root, ids, "a.mxf").read_bytes() == b"x"


def test_interrupted_send_is_resumed(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    pivot(Session, ids["asset"])
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"])})
    with Session() as s:
        j = s.get(SendJob, uuid.UUID(r.json()["id"]))
        j.status, j.heartbeat_at = "processing", datetime.now(timezone.utc) - timedelta(minutes=10)
        s.commit()
    s = sender(Session, queue, root, Store({f"derivatives/{ids['asset']}/pivot.mxf": PIVOT}))
    assert s.recover_stale() == 1
    s.run_once()
    assert job(Session, r.json()["id"]).status == "done"


def test_unmounted_destination_waits(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    pivot(Session, ids["asset"])
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"])})
    with Session() as s:
        s.get(Storage, ids["ply"]).state = "error"
        s.commit()
    sender(Session, queue, root).run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "pending" and "non monté" in j.detail


# --- Droits ------------------------------------------------------------------------------------------

def test_rights_checked_by_api(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    pivot(Session, ids["asset"])
    body = {"storage_id": str(ids["ply"])}
    # « lecteur » lit le média mais ne peut pas déposer dans le dossier du stockage de playout
    assert client.get(f"/assets/{ids['asset']}/send-options", headers=login("lecteur")).json()["targets"] == []
    assert client.post(f"/assets/{ids['asset']}/sends", headers=login("lecteur"), json=body).status_code == 403
    # « autre » ne voit pas le média
    assert client.post(f"/assets/{ids['asset']}/sends", headers=login("autre"), json=body).status_code == 404
    # stockage non ply (indexé) : jamais une destination
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login("admin"), json={"storage_id": str(ids["nas"])})
    assert r.status_code == 422 and "playout" in r.json()["detail"][0]["msg"]


# --- Stockages ply : ni indexés ni surveillés ----------------------------------------------------------

def test_ply_storage_api_rules(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    h = login("admin")
    r = client.post("/storages", headers=h, json=smb(folders["nas"], name="Air", tags=["PLY"]))
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "read_only"          # doit être en écriture
    r = client.post("/storages", headers=h, json=smb(folders["nas"], name="Air", tags=["ply"], read_only=False,
                                                   watch_enabled=True))
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "watch_enabled"
    r = client.post("/storages", headers=h, json=smb(folders["nas"], name="Air", tags=["ply"], read_only=False,
                                                   scan_interval_minutes=60))
    assert r.status_code == 201 and r.json()["playout"] is True and r.json()["scan_interval_minutes"] == 0
    air = r.json()["id"]
    assert client.post(f"/storages/{air}/scan", headers=h).status_code == 409
    assert client.patch(f"/storages/{air}", headers=h, json={"watch_enabled": True}).status_code == 422
    assert client.patch(f"/storages/{air}", headers=h, json={"read_only": True}).status_code == 422
    assert client.patch(f"/storages/{air}", headers=h, json={"scan_interval_minutes": 30}).status_code == 422
    assert client.patch(f"/storages/{air}", headers=h, json={"tags": ["bad tag!"]}).status_code == 422


def test_tagging_existing_storage_ply_stops_watch_and_pending_work(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    with Session() as s:
        nas = s.get(Storage, ids["nas"])
        nas.watch_enabled, nas.scan_interval_minutes = True, 60
        s.add(StorageScan(storage_id=nas.id, status="pending", trigger="watch"))
        s.add(StoragePendingFile(storage_id=nas.id, path="a.mxf", size=1, mtime=1.0, observed_at=datetime.now(timezone.utc)))
        s.commit()
    r = client.patch(f"/storages/{ids['nas']}", headers=login("admin"), json={"tags": ["ply"]})
    assert r.status_code == 200, r.text
    assert r.json()["playout"] and not r.json()["watch_enabled"] and r.json()["scan_interval_minutes"] == 0
    with Session() as s:
        assert s.scalar(select(StorageScan.status).where(StorageScan.storage_id == ids["nas"])) == "cancelled"
        assert s.scalar(select(StoragePendingFile)) is None


def test_ingest_storage_cannot_become_ply_and_ply_is_not_an_ingest_target(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    with Session() as s:
        s.add(IngestSource(name="Plateau", protocol="srt", folder_id=folders["nas"], storage_id=ids["nas"], listen_port=9000,
                           config={}, max_duration_seconds=3600))
        s.commit()
    r = client.patch(f"/storages/{ids['nas']}", headers=login("admin"), json={"tags": ["ply"]})
    assert r.status_code == 409
    from mam.api.ingest_routes import _target_storage
    from fastapi import HTTPException
    with Session() as s, pytest.raises(HTTPException) as e:
        _target_storage(s, ids["ply"], None)
    assert e.value.status_code == 422 and "playout" in str(e.value.detail)


def test_scanner_never_indexes_ply_storage(scan_env):
    Session, queue, sid, fid, d, put, scan, sc = scan_env
    put("deja-diffuse.mxf")
    with Session() as s:
        st = s.get(Storage, sid)
        st.tags, st.watch_enabled, st.scan_interval_minutes = ["ply"], True, 1   # même mal configuré en base
        s.add(StoragePendingFile(storage_id=sid, path="deja-diffuse.mxf", size=4, mtime=1.0,
                                 observed_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        s.commit()
    assert sc.schedule_due() == 0                                               # planificateur : aucun scan
    assert sc.confirm_pending() == 0                                            # revérification : rien d'indexé
    out = scan()                                                                # scan forcé : annulé
    assert out.status == "cancelled" and "playout" in out.error
    with Session() as s:
        assert s.scalar(select(Asset).where(Asset.storage_id == sid)) is None
    assert queue.r.llen("mam:q:index") == 0
