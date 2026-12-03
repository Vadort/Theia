"""MXL (bêta) : débit mesuré, état des flux, aperçu image, enregistrement depuis la page MXL (démarrage, arrêt,
états, doubles clics et demandes concurrentes, droits), page Ingest réservée à SRT ; puis un essai réel complet
(écrivain MXL → démarrage par l'API → enregistrement → arrêt → média vérifié)."""
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid

import pytest
from sqlalchemy import select

from mam.auth import hash_password
from mam.config import get_settings
from mam.ingest import HEARTBEAT_KEY, mxl
from mam.ingest.connectors import get_connector
from mam.ingest.recorder import Recorder
from mam.models import Asset, AuditEvent, IngestRecording, IngestSource, User
from mam.permissions import create_folder
from test_mxl_domains import make_flow

PW = "mot de passe administrateur 1"
MXL_IMAGE = os.environ.get("MAM_MXL_IMAGE", "mam-ingest-mxl")


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "mxl"
    r.mkdir()
    monkeypatch.setenv("MXL_DOMAINS", str(r))
    mxl.ACTIVE[:] = []
    yield r
    mxl.ACTIVE[:] = []


@pytest.fixture
def admin(ctx):
    client, _, Session, _ = ctx
    with Session() as s:
        s.add(User(username="admin", password_hash=hash_password(PW), is_admin=True, is_active=True))
        s.add(User(username="lecteur", password_hash=hash_password(PW), is_active=True))
        folder = create_folder(s, "Direct", None)
        s.commit()
        fid = str(folder.id)
    tok = client.post("/auth/login", json={"username": "admin", "password": PW}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}, fid


# --- Débit et état --------------------------------------------------------------------------------------------------

def test_grain_bytes_and_measure():
    assert mxl.grain_bytes({"media_type": "video/v210", "width": 1920, "height": 1080}) == 40 * 128 * 1080
    assert mxl.grain_bytes({"media_type": "video/v210", "width": 1280, "height": 720}) == 27 * 128 * 720
    assert mxl.grain_bytes({"media_type": "audio/float32", "channels": 2}) == 8
    assert mxl.grain_bytes({"media_type": "video/h264"}) is None                    # inconnu, jamais estimé
    first = mxl.measure(None, 1000, 10.0, 100, [])
    assert first["grain_rate"] is None and first["bytes_per_second"] is None        # un seul relevé : inconnu
    m = mxl.measure(first, 1050, 12.0, 100, [])
    assert m["grain_rate"] == 25.0 and m["bytes_per_second"] == 2500 and m["history"] == [[12.0, 2500]]
    still = mxl.measure(m, 1050, 14.0, 100, m["history"])
    assert still["grain_rate"] == 0.0 and still["bytes_per_second"] == 0             # zéro mesuré ≠ inconnu
    assert mxl.measure(m, 1050, 14.0, None, [])["bytes_per_second"] is None          # format inconnu
    assert mxl.measure(m, None, 14.0, 100, []) is None


def test_recorder_measures_rate_between_snapshots(ctx, root, monkeypatch):
    _, storage, Session, queue = ctx
    vid = make_flow(str(root), "Cam")
    rec = Recorder(Session, storage, queue, get_settings(), free_bytes=lambda: 10 ** 12, require_mount=False)
    now = time.time()
    snaps = iter([{vid: {"Head index": "1000", "Last write time": str(int(now * 1e9))}},
                  {vid: {"Head index": "1050", "Last write time": str(int((now + 2) * 1e9))}}])
    monkeypatch.setattr(mxl, "flow_live_info", lambda path, ids, run=None: next(snaps))
    first = rec._mxl_flow_info(mxl, str(root))
    rec._mxl_prev = first.pop("_keep")                      # relevé précédent (conservé par la boucle du service)
    info = rec._mxl_flow_info(mxl, str(root))
    m = info["flows"][vid]["measured"]
    assert m["grain_rate"] == 25.0 and m["bytes_per_second"] == 25 * 40 * 128 * 1080 and not m["stale"]
    assert m["last_write"] and len(m["history"]) == 1


def test_flows_state_and_measured_exposed(ctx, root, admin):
    client, _, _, queue = ctx
    h, _ = admin
    vid = make_flow(str(root), "Cam")
    queue.r.set(mxl.FLOWINFO_KEY, json.dumps({"path": str(root), "at": "2026-12-02T10:00:00+00:00",
                                              "flows": {vid: {"Head index": "5", "measured": {"grain_rate": 25.0, "bytes_per_second": 1000, "history": [], "stale": True}}}}))
    f = client.get("/mxl/flows", headers=h).json()["flows"][0]
    assert f["state"] == "stopped" and f["measured"]["bytes_per_second"] == 1000       # pas d'écrivain (verrou)
    assert f["live"] == {"Head index": "5"}


# --- Aperçu ------------------------------------------------------------------------------------------------------

# --- Enregistrement depuis la page MXL -----------------------------------------------------------------------------

def test_start_stop_restart_states_and_conflicts(ctx, root, admin):
    client, _, Session, queue = ctx
    h, folder = admin
    vid, aid = make_flow(str(root), "Cam"), make_flow(str(root), "Son", kind="audio")
    body = {"video_flow_id": vid, "audio_flow_id": aid, "folder_id": folder, "max_duration_seconds": 600}
    r = client.post("/mxl/recordings", headers=h, json=body)
    assert r.status_code == 201 and r.json()["state"] == "starting", r.text
    sid = r.json()["source_id"]
    with Session() as s:
        src = s.get(IngestSource, uuid.UUID(sid))
        assert src.protocol == "mxl" and src.enabled and src.config["video_flow_id"] == vid and src.config["domain"] == str(root)
    r = client.post("/mxl/recordings", headers=h, json=body)                             # double clic
    assert r.status_code == 409 and "déjà en cours" in r.json()["detail"]
    queue.r.set(f"mam:mxl:rec:lock:{vid}", "1", ex=15)                                    # demande concurrente
    assert client.post("/mxl/recordings", headers=h, json=body).status_code == 409
    queue.r.delete(f"mam:mxl:rec:lock:{vid}")
    with Session() as s:                                                                 # le service enregistre
        s.add(IngestRecording(source_id=uuid.UUID(sid), source_name="x", protocol="mxl", status="receiving",
                              bytes_received=1234, duration_seconds=3.0, live_status="live"))
        s.commit()
    rec = client.get("/mxl/recordings", headers=h).json()[0]
    assert rec["state"] == "recording" and rec["bytes_received"] == 1234 and rec["live_status"] == "live"
    r = client.post(f"/mxl/recordings/{sid}/stop", headers=h)
    assert r.status_code == 200 and r.json()["state"] == "recording"                     # en cours jusqu'à la fin réelle
    assert client.post(f"/mxl/recordings/{sid}/stop", headers=h).status_code == 409      # déjà arrêté
    with Session() as s:
        assert not s.get(IngestSource, uuid.UUID(sid)).enabled
        r_ = s.scalar(select(IngestRecording))
        r_.status = "finalizing"
        s.commit()
    assert client.get("/mxl/recordings", headers=h).json()[0]["state"] == "finalizing"
    with Session() as s:                                                                 # média créé et vérifié
        a = Asset(title="t", filename="f.ts", mime_type="video/mp2t", size_bytes=1, storage_key="k")
        s.add(a)
        s.flush()
        r_ = s.scalar(select(IngestRecording))
        r_.status, r_.asset_id = "completed", a.id
        s.commit()
        asset_id = str(a.id)
    done = client.get("/mxl/recordings", headers=h).json()[0]
    assert done["state"] == "done" and done["asset_id"] == asset_id
    r = client.post("/mxl/recordings", headers=h, json=body)                             # même flux : source réutilisée
    assert r.status_code == 201 and r.json()["source_id"] == sid and r.json()["state"] == "starting"
    with Session() as s:
        actions = [e.action for e in s.scalars(select(AuditEvent))]
        assert actions.count("mxl_recording_started") == 2 and "mxl_recording_stop_requested" in actions
        assert len(list(s.scalars(select(IngestSource)))) == 1


def test_start_validation_and_failed_state(ctx, root, admin):
    client, _, Session, _ = ctx
    h, folder = admin
    vid, aid = make_flow(str(root), "Cam"), make_flow(str(root), "Son", kind="audio")
    for body, field in (({"video_flow_id": aid, "folder_id": folder}, "video_flow_id"),            # audio ≠ vidéo
                        ({"video_flow_id": str(uuid.uuid4()), "folder_id": folder}, "video_flow_id"),
                        ({"video_flow_id": vid, "audio_flow_id": vid, "folder_id": folder}, "audio_flow_id"),
                        ({"video_flow_id": vid, "folder_id": str(uuid.uuid4())}, "folder_id")):
        r = client.post("/mxl/recordings", headers=h, json=body)
        assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == field, r.text
    sid = client.post("/mxl/recordings", headers=h, json={"video_flow_id": vid, "folder_id": folder}).json()["source_id"]
    with Session() as s:
        s.get(IngestSource, uuid.UUID(sid)).state, s.get(IngestSource, uuid.UUID(sid)).state_message = "error", "flux introuvable"
        s.commit()
    rec = client.get("/mxl/recordings", headers=h).json()[0]
    assert rec["state"] == "error" and rec["message"] == "flux introuvable"
    client.post(f"/mxl/recordings/{sid}/stop", headers=h)
    with Session() as s:
        s.add(IngestRecording(source_id=uuid.UUID(sid), source_name="x", protocol="mxl", status="failed", error="dépôt impossible"))
        s.commit()
    rec = client.get("/mxl/recordings", headers=h).json()[0]
    assert rec["state"] == "error" and rec["message"] == "dépôt impossible" and rec["asset_id"] is None


def test_recording_admin_only(ctx, root, admin):
    client, _, _, _ = ctx
    _, folder = admin
    tok = client.post("/auth/login", json={"username": "lecteur", "password": PW}).json()["access_token"]
    h = {"Authorization": f"Bearer {tok}"}
    vid = make_flow(str(root), "Cam")
    for method, path, kw in (("get", "/mxl/recordings", {}), ("post", "/mxl/recordings", {"json": {"video_flow_id": vid, "folder_id": folder}}),
                             ("post", f"/mxl/recordings/{uuid.uuid4()}/stop", {}), ("post", f"/mxl/flows/{vid}/live", {})):
        assert getattr(client, method)(path, headers=h, **kw).status_code == 403, path
        assert getattr(client, method)(path, **kw).status_code == 401, path


def test_ingest_page_filters_protocol(ctx, root, admin):
    client, _, Session, _ = ctx
    h, folder = admin
    with Session() as s:
        s.add(IngestSource(name="Plateau SRT", protocol="srt", folder_id=uuid.UUID(folder), enabled=False, listen_port=9001,
                           config={"port": 9001, "latency_ms": 200, "key_length": 16}, max_duration_seconds=60))
        s.add(IngestSource(name="MXL Cam", protocol="mxl", folder_id=uuid.UUID(folder), enabled=False, listen_port=None,
                           config={"domain": str(root)}, max_duration_seconds=60))
        s.add(IngestRecording(source_name="Plateau SRT", protocol="srt", status="completed"))
        s.add(IngestRecording(source_name="MXL Cam", protocol="mxl", status="completed"))
        s.commit()
    assert [x["name"] for x in client.get("/ingest/sources", headers=h, params={"protocol": "srt"}).json()["items"]] == ["Plateau SRT"]
    assert len(client.get("/ingest/sources", headers=h).json()["items"]) == 2                     # sans filtre : inchangé
    recs = client.get("/ingest/recordings", headers=h, params={"protocol": "srt"}).json()
    assert recs["total"] == 1 and recs["items"][0]["protocol"] == "srt" and recs["counts"]["completed"] == 1


# --- Essai réel ---------------------------------------------------------------------------------------------------------

def _real_ok() -> bool:
    return bool(shutil.which("docker") and shutil.which("ffmpeg")) and \
        subprocess.run(["docker", "image", "inspect", MXL_IMAGE], capture_output=True).returncode == 0


@pytest.mark.skipif(not _real_ok(), reason=f"image {MXL_IMAGE}, Docker ou FFmpeg absents")
def test_real_record_from_mxl_page(ctx, admin, tmp_path, monkeypatch):
    """Écrivain MXL réel (scripts/mxl-test-source.sh) dans le domaine « studio » alors que le domaine par défaut reste
    la racine → « Démarrer l'enregistrement » depuis « studio » (API MXL) → service d'enregistrement réel (GStreamer
    mxlsrc dans l'image MXL, FFmpeg) → « Arrêter » → média H.264/AAC vérifié."""
    client, storage, Session, queue = ctx
    h, folder = admin
    dom = tempfile.mkdtemp(prefix="mam-mxl-rec-", dir=str(tmp_path))
    os.chmod(dom, 0o777)
    monkeypatch.setenv("MXL_DOMAINS", dom)
    monkeypatch.setenv("INGEST_WORK_ROOT", str(tmp_path / "work"))
    monkeypatch.setenv("INGEST_MIN_FREE_BYTES", "1000")
    script = os.path.join(os.path.dirname(__file__), "..", "scripts", "mxl-test-source.sh")
    reader = f"mam-mxl-rec-r-{uuid.uuid4().hex[:6]}"
    subprocess.run([script, "stop"], capture_output=True)
    try:
        r = subprocess.run([script, "start", "--root", dom, "--domain", "studio", "--size", "1280x720", "--fps", "25",
                            "--duration", "120"], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        studio = os.path.join(dom, "studio")
        deadline = time.time() + 20
        while time.time() < deadline and (not os.path.isdir(studio) or sum(f["active"] for f in mxl.discover(studio)["flows"]) < 2):
            time.sleep(0.5)
        flows = {f["kind"]: f["id"] for f in mxl.discover(studio)["flows"]}
        queue.r.set(HEARTBEAT_KEY, str(time.time()))
        r = client.post("/mxl/recordings", headers=h, json={"domain": "studio", "video_flow_id": flows["video"],
                                                            "audio_flow_id": flows["audio"], "folder_id": folder,
                                                            "max_duration_seconds": 60})
        assert r.status_code == 201 and r.json()["domain"] == "studio", r.text
        sid = r.json()["source_id"]
        from mam.ingest.recorder import Process

        def factory(args, feeder=None):                     # GStreamer dans l'image MXL ; FFmpeg et le service ici
            return Process(args, feeder=["docker", "run", "--rm", "-i", "--name", reader, "-v", f"{dom}:{dom}:ro", MXL_IMAGE, *feeder])
        from mam.ingest.mxl import MxlConnector
        monkeypatch.setattr(MxlConnector, "availability", lambda self: (True, None))
        rec = Recorder(Session, storage, queue, get_settings(), process_factory=factory, free_bytes=lambda: 10 ** 12,
                       require_mount=False)
        rec.sync_workers()                                  # le service démarre l'enregistrement
        assert mxl.ACTIVE == [dom]                          # domaine par défaut appliqué : la racine, pas « studio »
        deadline = time.time() + 40
        while time.time() < deadline:
            st = client.get("/mxl/recordings", headers=h).json()[0]
            if st["state"] == "recording" and st["bytes_received"] > 200_000:
                break
            time.sleep(1)
        assert st["state"] == "recording", st
        time.sleep(4)
        assert client.post(f"/mxl/recordings/{sid}/stop", headers=h).status_code == 200
        rec.sync_workers()                                  # arrêt : fin de l'enregistrement
        assert rec.finalize_pending() == 1
        done = client.get("/mxl/recordings", headers=h).json()[0]
        assert done["state"] == "done" and done["asset_id"], done
        with Session() as s:
            r_ = s.scalar(select(IngestRecording))
            assert r_.end_reason == "stopped" and r_.status == "completed"
            path = r_.local_path
        info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width", "-of", "json", path],
                                         capture_output=True, text=True).stdout or "{}") if path and os.path.exists(path) else None
        if info:                                            # fichier local encore présent : vérifié aussi
            assert {x["codec_name"] for x in info["streams"]} == {"h264", "aac"}
    finally:
        subprocess.run([script, "stop"], capture_output=True)
        subprocess.run(["docker", "rm", "-f", reader], capture_output=True)
        subprocess.run(["docker", "run", "--rm", "--user", "0", "--entrypoint", "sh", "-v", f"{dom}:/d", MXL_IMAGE, "-c",
                        "rm -rf /d/*"], capture_output=True)                # flux écrits en root par le conteneur


def test_flows_of_other_domain_measured_and_recordable(ctx, root, admin, monkeypatch):
    """Domaine `test` (scripts/mxl-test-source.sh --domain test) alors que Theia utilise la racine : ses flux sont
    mesurés (débit, dernière écriture) et enregistrables depuis leur domaine, sans changer le domaine par défaut."""
    client, storage, Session, queue = ctx
    h, folder = admin
    (root / "test").mkdir()
    (root / "test" / "domain_def.json").write_text('{"label": "test"}')
    vid = make_flow(str(root / "test"), "Test-video")
    monkeypatch.setenv("INGEST_WORK_ROOT", str(root.parent / "work"))
    rec = Recorder(Session, storage, queue, get_settings(), free_bytes=lambda: 10 ** 12, require_mount=False)
    import itertools
    heads = itertools.count(1000, 50)                       # l'écrivain avance à chaque relevé
    monkeypatch.setattr(mxl, "flow_live_info", lambda path, ids, run=None: {
        i: {"Head index": str(next(heads)) if path.endswith("test") else "0", "Last write time": str(int(time.time() * 1e9))} for i in ids})
    rec.sync_workers()
    rec._mxl_info_at = 0
    time.sleep(0.05)
    rec.sync_workers()
    st = client.get("/mxl", headers=h).json()
    assert st["applied"] == "" and st["status"] == "applied"                     # Theia utilise la racine
    flows = client.get("/mxl/flows", headers=h, params={"domain": "test"}).json()
    assert flows["live_at"] and flows["flows"][0]["measured"]["last_write"]      # mesures d'un autre domaine
    assert flows["flows"][0]["measured"]["grain_rate"] is not None
    r = client.post("/mxl/recordings", headers=h, json={"video_flow_id": vid, "folder_id": folder})
    assert r.status_code == 422 and "« racine »" in r.json()["detail"][0]["msg"]       # domaine par défaut : pas ce flux
    r = client.post("/mxl/recordings", headers=h, json={"domain": "test", "video_flow_id": vid, "folder_id": folder})
    assert r.status_code == 201 and r.json()["domain"] == "test", r.text
    assert client.get("/mxl", headers=h).json()["requested"] == ""                   # domaine par défaut inchangé


def test_record_two_domains_at_once_each_with_its_own_domain(ctx, root, admin):
    """Chaque enregistrement lit son propre domaine (GStreamer domain=…), même si le service d'ingest a appliqué un
    autre domaine par défaut ; plusieurs domaines en même temps. Les anciennes sources (sans domaine propre) suivent
    toujours le domaine par défaut ; un domaine hors de la racine est refusé."""
    client, _, Session, _ = ctx
    h, folder = admin
    for d in ("regie_a", "regie_b"):
        (root / d).mkdir()
    va, vb = make_flow(str(root / "regie_a"), "Cam A"), make_flow(str(root / "regie_b"), "Cam B")
    son_b = make_flow(str(root / "regie_b"), "Son B", kind="audio")
    ra = client.post("/mxl/recordings", headers=h, json={"domain": "regie_a", "video_flow_id": va, "folder_id": folder})
    rb = client.post("/mxl/recordings", headers=h, json={"domain": "regie_b", "video_flow_id": vb, "audio_flow_id": son_b, "folder_id": folder})
    assert ra.status_code == rb.status_code == 201, ra.text + rb.text
    assert {r["domain"] for r in client.get("/mxl/recordings", headers=h).json()} == {"regie_a", "regie_b"}
    conn = get_connector("mxl")
    mxl.ACTIVE[:] = [str(root)]                                                        # domaine par défaut appliqué : racine
    with Session() as s:
        cfgs = {c["video_flow_id"]: c for c in (src.config for src in s.scalars(select(IngestSource)))}
    feed_a = conn.capture_args(None, cfgs[va], None, "/tmp/a.ts", 10, None).feeder
    feed_b = conn.capture_args(None, cfgs[vb], None, "/tmp/b.ts", 10, None).feeder
    assert f"domain={root / 'regie_a'}" in feed_a and f"domain={root}" not in feed_a
    assert feed_b.count(f"domain={root / 'regie_b'}") == 2                             # vidéo et audio du même domaine
    legacy = conn.validate({"domain": str(root / "regie_a"), "video_flow_id": va}, current=None, has_secret=False, ports_in_use=set()).config
    assert legacy == {"domain": str(root), "video_flow_id": va, "audio_flow_id": None}  # ancienne forme : suit le défaut
    assert f"domain={root}" in conn.capture_args(None, legacy, None, "/tmp/c.ts", 10, None).feeder
    # audio d'un autre domaine, domaine invalide ou hors racine : refusés
    r = client.post("/mxl/recordings", headers=h, json={"domain": "regie_a", "video_flow_id": make_flow(str(root / "regie_a"), "Cam A2"),
                                                       "audio_flow_id": son_b, "folder_id": folder})
    assert r.status_code == 422 and "même domaine" in r.json()["detail"][0]["msg"]
    for bad in ("../etc", "absent", "regie_a/../../x"):
        r = client.post("/mxl/recordings", headers=h, json={"domain": bad, "video_flow_id": va, "folder_id": folder})
        assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "domain", (bad, r.text)
    try:
        conn.validate({"domain": "/etc", "pinned": True, "video_flow_id": va}, current=None, has_secret=False, ports_in_use=set())
        raise AssertionError("domaine hors racine accepté")
    except Exception as exc:
        assert "non autorisé" in str(exc)




# --- Destination : stockage SMB/NFS (comme un ingest SRT) ----------------------------------------------------------

def _nas(Session, folder, access="rw", **kw):
    from mam.models import Storage
    with Session() as s:
        st = Storage(name=kw.pop("name", "NAS régie"), protocol="smb", host="nas", share=kw.pop("share", "video"),
                     options={"version": "3.1.1"}, read_only=kw.pop("read_only", False), folder_id=uuid.UUID(folder),
                     state="mounted", access=access, **kw)
        s.add(st)
        s.commit()
        return str(st.id)


def test_storage_target_validated_like_srt_and_default_kept(ctx, root, admin):
    client, _, Session, _ = ctx
    h, folder = admin
    vid = make_flow(str(root), "Cam")
    body = {"video_flow_id": vid, "folder_id": folder}
    unconfirmed = _nas(Session, folder, access=None, name="NAS non vérifié", share="a")
    ro = _nas(Session, folder, name="NAS ro", share="b", read_only=True)
    from mam.models import PLAYOUT_TAG
    ply = _nas(Session, folder, name="Playout", share="c", tags=[PLAYOUT_TAG])
    for sid, why in ((unconfirmed, "droits non confirmés"), (ro, "lecture seule"), (ply, "playout"), (str(uuid.uuid4()), "introuvable")):
        r = client.post("/mxl/recordings", headers=h, json={**body, "storage_id": sid})
        assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "storage_id" and why in r.text, r.text
    rw = _nas(Session, folder)
    r = client.post("/mxl/recordings", headers=h, json={**body, "storage_id": rw, "storage_subdir": "../x"})
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "storage_subdir"
    r = client.post("/mxl/recordings", headers=h, json={**body, "storage_subdir": "Direct"})          # sans stockage
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "storage_subdir"
    r = client.post("/mxl/recordings", headers=h, json={**body, "storage_id": rw, "storage_subdir": "Direct/MXL"})
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["storage_id"] == rw and out["storage_name"] == "NAS régie" and out["storage_subdir"] == "Direct/MXL"
    assert "password" not in r.text and "secret" not in r.text                         # identifiants jamais renvoyés
    with Session() as s:
        src = s.get(IngestSource, uuid.UUID(out["source_id"]))
        assert (str(src.storage_id), src.storage_subdir) == (rw, "Direct/MXL")
        ev = s.scalar(select(AuditEvent).where(AuditEvent.action == "mxl_recording_started"))
        assert ev.details["storage_id"] == rw and ev.details["storage_subdir"] == "Direct/MXL"
    client.post(f"/mxl/recordings/{out['source_id']}/stop", headers=h)
    r = client.post("/mxl/recordings", headers=h, json=body)                             # redémarrage sans stockage
    assert r.status_code == 201 and r.json()["storage_id"] is None                       # défaut : stockage objet
    with Session() as s:
        assert s.get(IngestSource, uuid.UUID(out["source_id"])).storage_id is None


def test_recording_finalized_on_storage_only_when_file_complete(ctx, root, admin, tmp_path, monkeypatch):
    """Enregistrement MXL vers un partage SMB : finalisation par le service d'ingest (mécanisme de l'ingest SRT).
    Partage non monté puis écriture refusée : reports visibles dans l'état (« finalizing » + raison), aucun média ;
    le fichier reçu est conservé ; une fois le partage disponible : fichier complet, média indexé en place."""
    client, storage, Session, queue = ctx
    h, folder = admin
    monkeypatch.setenv("STORAGE_MOUNT_ROOT", str(tmp_path / "storages"))
    vid = make_flow(str(root), "Cam")
    sid = _nas(Session, folder)
    src_id = client.post("/mxl/recordings", headers=h, json={"video_flow_id": vid, "folder_id": folder, "storage_id": sid,
                                                              "storage_subdir": "Direct/MXL"}).json()["source_id"]
    client.post(f"/mxl/recordings/{src_id}/stop", headers=h)
    part = tmp_path / "mxl.part"
    part.write_bytes(b"\x47" * 188 * 50)
    with Session() as s:                                    # enregistrement terminé par le service, à finaliser
        r = IngestRecording(source_id=uuid.UUID(src_id), source_name="MXL Cam", protocol="mxl", folder_id=uuid.UUID(folder),
                            status="finalizing", local_path=str(part), asset_id=uuid.uuid4(), storage_id=uuid.UUID(sid),
                            storage_subdir="Direct/MXL")
        s.add(r)
        s.commit()
        rid, aid = r.id, r.asset_id
    rec = Recorder(Session, storage, queue, get_settings(), free_bytes=lambda: 10 ** 12, require_mount=False)

    def again():                                            # ignore le délai entre deux tentatives
        with Session() as s:
            from datetime import timedelta

            from mam.auth import utcnow
            s.get(IngestRecording, rid).updated_at = utcnow() - timedelta(hours=1)
            s.commit()
        return rec.finalize(rid)

    assert rec.finalize(rid) is False                       # 1. partage non monté
    out = client.get("/mxl/recordings", headers=h).json()[0]
    assert out["state"] == "finalizing" and "stockage réseau non monté (tentative 1/5)" in out["message"]
    assert out["storage_name"] == "NAS régie" and out["asset_id"] is None
    mount = tmp_path / "storages" / sid
    mount.mkdir(parents=True)
    mount.chmod(0o555)                                      # 2. écriture refusée par le partage
    try:
        assert again() is False
    finally:
        mount.chmod(0o755)
    out = client.get("/mxl/recordings", headers=h).json()[0]
    assert out["state"] == "finalizing" and "écriture sur le stockage réseau impossible" in out["message"] and "2/5" in out["message"]
    with Session() as s:
        assert s.get(Asset, aid) is None                    # jamais « réussi » avant le fichier complet
    assert part.exists() and not list(mount.rglob("*.ts"))
    assert again() is True                                  # 3. partage disponible
    with Session() as s:
        a = s.get(Asset, aid)
        assert a.storage_id == uuid.UUID(sid) and a.location_path.startswith("Direct/MXL/mxl-cam-") and a.location_path.endswith(".ts")
        written = mount / a.location_path
    assert written.read_bytes() == b"\x47" * 188 * 50 and not part.exists() and storage.objects == {}
    assert not [p for p in written.parent.iterdir() if p.name.startswith(".")]          # pas de fichier partiel
    done = client.get("/mxl/recordings", headers=h).json()[0]
    assert done["state"] == "done" and done["asset_id"] == str(aid) and done["message"] is None
    assert str(aid) in queue.r.lindex("mam:q:index", 0)


def test_recording_storage_attempts_exhausted_is_error(ctx, root, admin, tmp_path, monkeypatch):
    client, storage, Session, queue = ctx
    h, folder = admin
    monkeypatch.setenv("STORAGE_MOUNT_ROOT", str(tmp_path / "storages"))
    vid = make_flow(str(root), "Cam")
    sid = _nas(Session, folder)
    src_id = client.post("/mxl/recordings", headers=h, json={"video_flow_id": vid, "folder_id": folder, "storage_id": sid}).json()["source_id"]
    client.post(f"/mxl/recordings/{src_id}/stop", headers=h)
    part = tmp_path / "mxl.part"
    part.write_bytes(b"\x47" * 188)
    with Session() as s:
        s.add(IngestRecording(source_id=uuid.UUID(src_id), source_name="MXL Cam", protocol="mxl", folder_id=uuid.UUID(folder),
                              status="finalizing", local_path=str(part), asset_id=uuid.uuid4(), storage_id=uuid.UUID(sid), attempts=4))
        s.commit()
        rid = s.scalar(select(IngestRecording.id))
        s.get(IngestRecording, rid).updated_at = s.get(IngestRecording, rid).started_at.replace(year=2000)
        s.commit()
    rec = Recorder(Session, storage, queue, get_settings(), free_bytes=lambda: 10 ** 12, require_mount=False)
    assert rec.finalize(rid) is False
    out = client.get("/mxl/recordings", headers=h).json()[0]
    assert out["state"] == "error" and "non monté (tentative 5/5)" in out["message"] and out["asset_id"] is None
    assert part.exists()                                    # fichier reçu conservé pour une reprise
