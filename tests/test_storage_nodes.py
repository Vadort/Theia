"""Stockages SMB/NFS sur un Swarm à deux nœuds : un service de montage par nœud (manager « app » principal, worker
« media » secondaire), identifiants obtenus du principal chiffrés avec le jeton commun, état par nœud, règles
d'ingest appliquées au nœud media. Un seul nœud : comportement inchangé (tests de test_storages.py)."""
import io
import os
import urllib.error
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from mam.models import Storage, StorageNodeState
from mam.permissions import create_folder
from mam.storages import mounter as mod
from mam.storages.mounter import Mounter, peer_credentials
from test_storage_access import SRC, make
from test_storages import SMB_PASS, FakeMounterClient, api  # noqa: F401  (fixtures)

PEER = "p" * 48
API_TOKEN = "a" * 48


class Node:
    """Un nœud simulé : ses propres montages, son dossier d'identifiants et son service de montage."""

    def __init__(self, Session, tmp_path, name, role, primary, peer_fetch=None, redis=None):
        self.mounted, self.calls, self.fail = set(), [], None

        def runner(args, timeout):
            self.calls.append(args)
            if args[0] == "mount":
                if self.fail:
                    return 32, self.fail
                self.mounted.add(args[4])
            elif args[0] == "umount":
                self.mounted.discard(args[-1])
            return 0, ""
        st = SimpleNamespace(f_blocks=1000, f_frsize=4096, f_bavail=250)
        self.m = Mounter(Session, str(tmp_path / name / "storages"), str(tmp_path / name / "creds"), runner=runner,
                         is_mount=lambda p: p in self.mounted, stat=lambda p: st if p in self.mounted else None,
                         access_probe=lambda p, ro: "rw", node=name, role=role, primary=primary, peer_fetch=peer_fetch,
                         redis=redis)


@pytest.fixture
def cluster(ctx, tmp_path, monkeypatch):
    """Manager (principal, « app ») et worker (secondaire, « media ») ; le worker joint le principal par son API
    HTTP réelle (/peer/credentials), servie ici par TestClient à la place du réseau overlay."""
    _, _, Session, queue = ctx
    monkeypatch.setenv("MOUNTER_PEER_TOKEN", PEER)
    monkeypatch.setenv("MOUNTER_TOKEN", API_TOKEN)
    with Session() as s:
        folder = create_folder(s, "NAS", None)
        st = Storage(name="NAS", protocol="smb", host="nas", share="videos", read_only=False, folder_id=folder.id,
                     options={"version": "3.1.1", "username": "mam"}, credentials_set=True)
        s.add(st)
        s.commit()
        sid = st.id
    mgr = Node(Session, tmp_path, "manager", "app", True, redis=queue.r)
    client = TestClient(mod.app)
    mod._state["mounter"] = mgr.m
    down = {"value": False}

    def urlopen(req, timeout):                                    # réseau overlay simulé → API du principal
        if down["value"]:
            raise urllib.error.URLError("connection refused")
        path = req.full_url.split("8091", 1)[1]
        r = client.get(path, headers=dict(req.header_items()))
        if r.status_code >= 400:
            raise urllib.error.HTTPError(req.full_url, r.status_code, r.text, {}, None)
        return io.BytesIO(r.content)
    monkeypatch.setattr(mod.urllib.request, "urlopen", urlopen)
    wrk = Node(Session, tmp_path, "worker", "media", False, peer_credentials("http://storage-mounter:8091", PEER),
               redis=queue.r)
    yield Session, sid, mgr, wrk, client, down
    mod._state.pop("mounter", None)


def rows(Session, sid):
    with Session() as s:
        return {r.node: r for r in s.scalars(select(StorageNodeState).where(StorageNodeState.storage_id == sid))}


def test_storage_added_once_is_mounted_on_both_nodes_with_credentials_from_primary(cluster):
    Session, sid, mgr, wrk, _, _ = cluster
    mgr.m.save_credentials(sid, "mam", SMB_PASS, None)       # déposés par l'API sur le principal seulement
    mgr.m.reconcile()
    wrk.m.reconcile()
    with Session() as s:
        assert s.get(Storage, sid).state == "mounted"
    r = rows(Session, sid)
    assert (r["manager"].state, r["manager"].primary, r["manager"].role) == ("mounted", True, "app")
    assert (r["worker"].state, r["worker"].primary, r["worker"].role, r["worker"].access) == ("mounted", False, "media", "rw")
    path = wrk.m.credentials_path(sid)                        # identifiants reçus, fichier 0600 propre au worker
    assert open(path).read() == open(mgr.m.credentials_path(sid)).read()
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    assert wrk.calls[-1][-1].endswith(f"credentials={path}") and SMB_PASS not in " ".join(wrk.calls[-1])
    assert mgr.m.redis.get("mam:storage-mounter:heartbeat:node:worker")


def test_worker_failure_never_changes_the_global_state(cluster):
    Session, sid, mgr, wrk, _, _ = cluster
    mgr.m.save_credentials(sid, "mam", SMB_PASS, None)
    mgr.m.reconcile()
    wrk.fail = "mount error(13): Permission denied"            # export ou pare-feu du NAS limité au manager
    wrk.m.reconcile()
    with Session() as s:
        assert s.get(Storage, sid).state == "mounted"         # le manager reste monté (API, indexer)
    w = rows(Session, sid)["worker"]
    assert w.state == "error" and "accès refusé" in w.state_message


def test_credentials_rotation_reaches_the_worker(cluster):
    Session, sid, mgr, wrk, _, _ = cluster
    mgr.m.save_credentials(sid, "mam", SMB_PASS, None)
    mgr.m.reconcile()
    wrk.m.reconcile()
    mgr.m.save_credentials(sid, "mam", "Nouveau-secret-2", None)   # mot de passe changé dans l'interface…
    with Session() as s:
        s.get(Storage, sid).revision = Storage.revision + 1   # … qui fait remonter le stockage partout
        s.commit()
    mgr.m.reconcile()
    wrk.m.reconcile()
    assert "Nouveau-secret-2" in open(wrk.m.credentials_path(sid)).read()
    assert rows(Session, sid)["worker"].mounted_revision == 2


def test_primary_unreachable_or_wrong_token_reported_on_the_worker(cluster, monkeypatch):
    Session, sid, mgr, wrk, _, down = cluster
    mgr.m.save_credentials(sid, "mam", SMB_PASS, None)
    down["value"] = True
    wrk.m.reconcile()
    w = rows(Session, sid)["worker"]
    assert w.state == "error" and "principal injoignable" in w.state_message and wrk.calls == []
    down["value"] = False
    wrk.m.peer_fetch = peer_credentials("http://storage-mounter:8091", "x" * 48)
    wrk.m.reconcile()
    assert "MOUNTER_PEER_TOKEN refusé" in rows(Session, sid)["worker"].state_message
    wrk.m.peer_fetch = peer_credentials("http://storage-mounter:8091", "")
    wrk.m.reconcile()
    assert "MOUNTER_PEER_TOKEN absent" in rows(Session, sid)["worker"].state_message


def test_peer_endpoint_only_for_mounters_and_encrypted(cluster):
    Session, sid, mgr, _, client, _ = cluster
    mgr.m.save_credentials(sid, "mam", SMB_PASS, None)
    url = f"/peer/credentials/{sid}"
    assert client.get(url).status_code == 401
    assert client.get(url, headers={"Authorization": f"Bearer {API_TOKEN}"}).status_code == 401   # jeton de l'API refusé
    r = client.get(url, headers={"Authorization": f"Bearer {PEER}"})
    assert r.status_code == 200 and SMB_PASS not in r.text and r.json()["sealed"].startswith("fernet1:")
    assert client.get(f"/peer/credentials/{uuid.uuid4()}", headers={"Authorization": f"Bearer {PEER}"}).status_code == 404
    mgr.m.primary = False                                      # un secondaire ne redistribue jamais
    assert client.get(url, headers={"Authorization": f"Bearer {PEER}"}).status_code == 404


def test_nfs_storage_needs_no_credentials_on_the_worker(cluster):
    Session, _, mgr, wrk, _, down = cluster
    with Session() as s:
        st = Storage(name="Archives", protocol="nfs", host="nas", share="/archives", options={"version": "4.1"},
                     folder_id=s.scalar(select(Storage.folder_id)))
        s.add(st)
        s.commit()
        nid = st.id
    down["value"] = True                                       # principal injoignable : sans effet en NFS
    wrk.m.reconcile()
    assert rows(Session, nid)["worker"].state == "mounted"


# --- API : état par nœud et destination d'un ingest -----------------------------------------------------------

def node_row(Session, sid, node, primary, role, **values):
    with Session() as s:
        s.add(StorageNodeState(storage_id=sid, node=node, primary=primary, role=role,
                               updated_at=values.pop("updated_at", datetime.now(timezone.utc)), **values))
        s.commit()


def test_api_shows_states_per_node_and_refuses_ingest_without_worker_rights(api):  # noqa: F811
    client, Session, _, _, folders, login, _ = api
    sid = make(Session, folders, "Rédaction", read_only=False, access="rw")
    h = login("admin")
    one = {s["name"]: s for s in client.get("/storages", headers=h).json()["items"]}["Rédaction"]
    assert one["nodes"] == [] and one["ingest_target"] is True               # un seul nœud : inchangé
    node_row(Session, sid, "manager", True, "app", state="mounted", access="rw")
    node_row(Session, sid, "worker", False, "media", state="error", state_message="accès refusé", access=None)
    out = {s["name"]: s for s in client.get("/storages", headers=h).json()["items"]}["Rédaction"]
    assert [(n["node"], n["state"]) for n in out["nodes"]] == [("manager", "mounted"), ("worker", "error")]
    assert out["ingest_target"] is False and "worker" in out["ingest_problem"]
    body = {**SRC, "folder_id": str(folders["nas"]), "storage_id": str(sid)}
    r = client.post("/ingest/sources", headers=h, json=body)
    assert r.status_code == 422 and "nœud worker" in r.json()["detail"][0]["msg"]
    with Session() as s:                                                       # monté et rw sur le worker : accepté
        w = s.get(StorageNodeState, (sid, "worker"))
        w.state, w.state_message, w.access, w.updated_at = "mounted", None, "rw", datetime.now(timezone.utc)
        s.commit()
    assert client.post("/ingest/sources", headers=h, json=body).status_code == 201


def test_silent_worker_mounter_shown_offline_and_blocks_new_ingest(api):  # noqa: F811
    client, Session, _, _, folders, login, _ = api
    sid = make(Session, folders, "Rédaction", read_only=False, access="rw")
    node_row(Session, sid, "manager", True, "app", state="mounted", access="rw")
    node_row(Session, sid, "worker", False, "media", state="mounted", access="rw",
             updated_at=datetime.now(timezone.utc) - timedelta(minutes=10))
    out = {s["name"]: s for s in client.get("/storages", headers=login("admin")).json()["items"]}["Rédaction"]
    worker = [n for n in out["nodes"] if n["node"] == "worker"][0]
    assert worker["state"] == "offline" and worker["access"] is None and "sans nouvelles" in worker["state_message"]
    assert out["ingest_target"] is False


def test_ingest_rule_applies_to_the_ingest_node_only(api):  # noqa: F811
    """Trois nœuds : un worker FFmpeg en lecture seule ne bloque pas un ingest, le nœud de l'ingest si."""
    client, Session, _, _, folders, login, _ = api
    sid = make(Session, folders, "Rédaction", read_only=False, access="rw")
    node_row(Session, sid, "manager", True, "app", state="mounted", access="rw")
    node_row(Session, sid, "wrk1", False, "media,ingest", state="mounted", access="rw")
    node_row(Session, sid, "wrk2", False, "media", state="mounted", access="ro")
    h = login("admin")
    out = {s["name"]: s for s in client.get("/storages", headers=h).json()["items"]}["Rédaction"]
    assert out["ingest_target"] is True and out["ingest_problem"] is None
    with Session() as s:
        w = s.get(StorageNodeState, (sid, "wrk1"))
        w.access = "ro"
        s.commit()
    out = {s["name"]: s for s in client.get("/storages", headers=h).json()["items"]}["Rédaction"]
    assert out["ingest_target"] is False and "nœud wrk1" in out["ingest_problem"]
