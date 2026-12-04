"""Ergonomie Stockage / Ingest : test de connexion d'un stockage avant d'enregistrer (montage temporaire privé,
rien de conservé), indexation mise en pause / reprise (scan arrêté proprement, progression publiée), test d'une
configuration SRT et redémarrage explicite de l'écoute. Droits : administrateurs."""
import os
import time
import uuid

import pytest
from sqlalchemy import select

from mam.ingest import HEARTBEAT_KEY
from mam.models import IngestSource, Storage, StorageScan
from mam.storages.mounter import TestIn as MountTestIn
from test_ingest_api import SECRET, body as srt_body, world  # noqa: F401  (fixture)
from test_storages import SMB_PASS, FakeMounterClient, api, mounter_env, scan_env, smb  # noqa: F401  (fixtures)


# --- Service de montage : test sans rien conserver --------------------------------------------------

def test_mounter_test_mounts_privately_checks_write_and_cleans_up(mounter_env):
    m, Session, sid, calls, mounted, runner = mounter_env
    r = m.test(MountTestIn(protocol="smb", host="nas.local", share="videos", options={"username": "mam"},
                      read_only=False, password=SMB_PASS))
    assert r["ok"] is True and r["writable"] is True and r["free_bytes"] == 250 * 4096 and r["entries"] == 0
    mount = calls[0]
    target = mount[4]
    assert mount[0] == "mount" and not target.startswith(m.root)              # hors de la racine partagée
    creds = [o for o in mount[-1].split(",") if o.startswith("credentials=")][0].split("=", 1)[1]
    assert SMB_PASS not in " ".join(mount) and not os.path.exists(creds)       # identifiants temporaires effacés
    assert calls[-1][0] == "umount" and not mounted and not os.path.exists(os.path.dirname(target))
    with Session() as s:                                                      # rien enregistré
        assert s.get(Storage, sid).state == "unmounted"


def test_mounter_test_explains_failures_and_reuses_stored_credentials(mounter_env):
    m, _, sid, calls, mounted, runner = mounter_env
    no_pass = MountTestIn(protocol="smb", host="nas", share="v", options={"username": "mam"})
    assert m.test(no_pass) == {"ok": False, "field": "password", "message": "saisissez le mot de passe pour tester la connexion"}
    m.save_credentials(sid, "mam", SMB_PASS, None)
    assert m.test(MountTestIn(**{**no_pass.model_dump(), "storage_id": sid}))["ok"] is True
    assert calls[-2][-1].endswith(f"credentials={m.credentials_path(sid)}")
    runner.fail = "mount error(113): No route to host"
    r = m.test(MountTestIn(protocol="nfs", host="nas", share="/exports/v", options={}))
    assert r["ok"] is False and r["message"].startswith("serveur injoignable") and not mounted


# --- API : test de connexion ------------------------------------------------------------------------

class FakeTestingMounter(FakeMounterClient):
    def __init__(self):
        super().__init__()
        self.tested = []

    def test(self, payload):
        from mam.storages.client import MounterUnavailable
        if self.down:
            raise MounterUnavailable("service de montage injoignable")
        self.tested.append(payload)
        if payload["host"] == "nas.local":
            return {"ok": True, "message": "connexion réussie", "total_bytes": 10, "free_bytes": 4, "entries": 3, "writable": None}
        return {"ok": False, "field": "username", "message": "accès refusé"}


@pytest.fixture
def api_test(api):
    from mam.api.main import app
    from mam.storages.client import get_mounter_client
    fake = FakeTestingMounter()
    app.dependency_overrides[get_mounter_client] = lambda: fake
    client, Session, queue, _, folders, login, root = api
    return client, Session, fake, folders, login


def test_storage_test_before_saving(api_test):
    client, Session, fake, folders, login = api_test
    h = login("admin")
    payload = {k: v for k, v in smb(folders["nas"]).items() if k not in ("name", "folder_id")}
    r = client.post("/storages/test", headers=h, json=payload)
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["entries"] == 3
    assert fake.tested[0]["password"] == SMB_PASS                         # transmis au service, sans être conservé
    with Session() as s:
        assert s.scalar(select(Storage.id)) is None                     # rien n'est créé
    bad = client.post("/storages/test", headers=h, json={**payload, "host": "autre.local"}).json()
    assert bad == {"ok": False, "message": "accès refusé", "field": "options.username", "total_bytes": None,
                   "free_bytes": None, "entries": None, "writable": None}
    err = client.post("/storages/test", headers=h, json={**payload, "host": "nas,uid=0"})
    assert err.status_code == 422 and err.json()["detail"][0]["loc"][-1] == "host"   # erreur rattachée au champ
    assert client.post("/storages/test", headers=login("lecteur"), json=payload).status_code == 403
    fake.down = True
    assert client.post("/storages/test", headers=h, json=payload).status_code == 503


# --- Indexation : pause, reprise, progression --------------------------------------------------------

def test_pause_cancels_pending_scan_and_resume_by_scanning(api_test):
    client, Session, _, folders, login = api_test
    h = login("admin")
    sid = client.post("/storages", headers=h, json=smb(folders["nas"])).json()["id"]
    with Session() as s:
        s.get(Storage, uuid.UUID(sid)).state = "mounted"
        s.commit()
    assert client.post(f"/storages/{sid}/scan", headers=h).status_code == 202
    r = client.patch(f"/storages/{sid}", headers=h, json={"scan_paused": True})
    assert r.status_code == 200 and r.json()["scan_paused"] is True
    assert r.json()["last_scan"]["status"] == "cancelled"
    with Session() as s:
        assert s.get(Storage, uuid.UUID(sid)).revision == 1               # pas de remontage pour une pause
    r = client.post(f"/storages/{sid}/scan", headers=h)                    # « Reprendre » : relance et sort de pause
    assert r.status_code == 202
    assert client.get("/storages", headers=h).json()["items"][0]["scan_paused"] is False


def test_paused_storage_not_scheduled_and_running_scan_stops_with_progress(scan_env, monkeypatch):
    Session, queue, sid, _, d, put, scan, sc = scan_env
    from mam.storages import scanner as mod
    monkeypatch.setattr(mod, "PROGRESS_EVERY_FILES", 2)
    for i in range(5):
        put(f"clip{i}.mp4")
    with Session() as s:
        s.get(Storage, sid).scan_paused = True
        s.commit()
    assert sc.schedule_due() == 0                                         # en pause : aucun scan automatique
    skipped = scan()
    assert skipped.status == "cancelled" and "pause" in skipped.error
    with Session() as s:
        s.get(Storage, sid).scan_paused = False
        s.commit()
    assert scan().pending == 5                                            # 1re observation (stabilité)
    sc.advance(61)
    seen = []
    real_walk = sc._walk

    def walk(root, stats, errors, skip=frozenset(), unreadable=None):                                   # pause demandée pendant le parcours
        for i, item in enumerate(real_walk(root, stats, errors, skip)):
            if i == 3:
                with Session() as s:
                    seen.append(s.scalar(select(StorageScan.files_seen).where(StorageScan.status == "running")))
                    s.get(Storage, sid).scan_paused = True
                    s.commit()
            yield item
    sc._walk = walk
    result = scan()
    assert result.status == "cancelled" and result.added == 4 and result.missing == 0
    assert seen == [2]                                                    # progression publiée en cours de scan
    assert queue.stats("index")["pending"] == 4                           # médias trouvés indexés quand même


# --- Ingest : test de configuration et redémarrage --------------------------------------------------

def test_source_test_lists_checks_without_saving(world):  # noqa: F811
    client, Session, queue, folders, login = world
    h = login("admin")
    cfg = srt_body(folders["direct"])["config"]
    r = client.post("/ingest/sources/test", headers=h, json={"folder_id": str(folders["direct"]), "config": cfg})
    assert r.status_code == 200
    body = r.json()
    checks = {c["key"]: c for c in body["checks"]}
    assert body["ok"] is False and checks["service"]["status"] == "error"           # service d'ingest absent
    assert checks["config"]["status"] == "ok" and "9000" in checks["config"]["message"]
    assert body["address"].startswith("srt://") and SECRET not in r.text
    queue.r.set(HEARTBEAT_KEY, str(time.time()))
    assert client.post("/ingest/sources/test", headers=h, json={"folder_id": str(folders["direct"]), "config": cfg}).json()["ok"] is True
    no_folder = client.post("/ingest/sources/test", headers=h, json={"config": cfg}).json()
    assert {c["key"]: c["status"] for c in no_folder["checks"]}["folder"] == "error"
    bad = client.post("/ingest/sources/test", headers=h, json={"config": {**cfg, "passphrase": "court"}})
    assert bad.status_code == 422 and bad.json()["detail"][0]["loc"][-1] == "passphrase"
    with Session() as s:
        assert s.scalar(select(IngestSource.id)) is None                          # rien d'enregistré
    sid = client.post("/ingest/sources", headers=h, json=srt_body(folders["direct"])).json()["id"]
    taken = client.post("/ingest/sources/test", headers=h, json={"config": cfg})
    assert taken.status_code == 422 and taken.json()["detail"][0]["loc"][-1] == "port"   # port pris par la source
    own = client.post("/ingest/sources/test", headers=h, json={"config": {k: v for k, v in cfg.items() if k != "passphrase"},
                                                              "source_id": sid, "folder_id": str(folders["direct"])})
    assert own.status_code == 200 and own.json()["ok"] is True                    # son propre port, phrase conservée
    assert client.post("/ingest/sources/test", headers=login("contrib"), json={"config": cfg}).status_code == 403


def test_restart_source_bumps_revision_only_when_listening(world):  # noqa: F811
    client, Session, _, folders, login = world
    h = login("admin")
    sid = client.post("/ingest/sources", headers=h, json=srt_body(folders["direct"])).json()["id"]
    r = client.post(f"/ingest/sources/{sid}/restart", headers=h)
    assert r.status_code == 200
    with Session() as s:
        assert s.get(IngestSource, uuid.UUID(sid)).revision == 2
    client.patch(f"/ingest/sources/{sid}", headers=h, json={"enabled": False})
    assert client.post(f"/ingest/sources/{sid}/restart", headers=h).status_code == 409
    assert client.post(f"/ingest/sources/{sid}/restart", headers=login("contrib")).status_code == 403
