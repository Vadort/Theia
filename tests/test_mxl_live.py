"""MXL (bêta) : « Regarder en direct » — vraie vidéo d'un flux produite à la demande par le service d'ingest
(GStreamer mxlsrc → aperçu H.264 288 lignes 12,5 i/s → HLS fMP4), servie au lecteur du proxy en direct. Démarrage, partage, arrêt
(lecteur fermé, plus de spectateur, durée maximale), erreurs (SDK absent, écrivain arrêté), limite de 2 lectures,
droits ; puis un essai réel avec le SDK."""
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid

import pytest

from mam import live
from mam.auth import hash_password
from mam.config import get_settings
from mam.ingest import mxl
from mam.ingest.recorder import Recorder
from mam.models import User
from test_mxl_domains import make_flow

PW = "mot de passe administrateur 1"
MXL_IMAGE = os.environ.get("MAM_MXL_IMAGE", "mam-ingest-mxl")


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "mxl"
    r.mkdir()
    monkeypatch.setenv("MXL_DOMAINS", str(r))
    monkeypatch.setenv("INGEST_WORK_ROOT", str(tmp_path / "work"))
    os.makedirs(tmp_path / "work")
    return r


@pytest.fixture
def users(ctx):
    client, _, Session, _ = ctx
    with Session() as s:
        s.add(User(username="admin", password_hash=hash_password(PW), is_admin=True, is_active=True))
        s.add(User(username="lecteur", password_hash=hash_password(PW), is_active=True))
        s.commit()
    tok = lambda u: client.post("/auth/login", json={"username": u, "password": PW}).json()["access_token"]  # noqa: E731
    return {"Authorization": f"Bearer {tok('admin')}"}, {"Authorization": f"Bearer {tok('lecteur')}"}


def active_flow(domain, label="Cam", kind="video"):
    """Flux avec un écrivain présent (verrou tenu, comme le SDK) : renvoie (id, fichier ouvert à garder)."""
    import fcntl
    fid = make_flow(str(domain), label, kind=kind)
    f = open(os.path.join(domain, f"{fid}.mxl-flow", "data"), "rb")
    fcntl.flock(f, fcntl.LOCK_SH)
    return fid, f


def test_args_without_shell():
    a = mxl.live_feeder_args("/mxl/test", "5b0b5b0b-0000-4000-8000-000000000000")
    assert a[0].endswith("gst-launch-1.0") and "mxlsrc" in a and "domain=/mxl/test" in a and "x264enc" in a
    assert "video/x-raw,format=I420,height=288,pixel-aspect-ratio=1/1" in a and all(" " not in x for x in a)
    assert "video/x-h264,profile=constrained-baseline" in a          # lisible par les navigateurs (jamais High 4:2:2)
    assert "video/x-raw,framerate=25/2" in a and "leaky=downstream" in a and "key-int-max=13" in a   # aperçu léger
    assert a.index("videorate") < a.index("videoconvert")             # images abandonnées avant la conversion coûteuse
    h = mxl.live_hls_args("/w/s")
    assert h[h.index("-hls_segment_type") + 1] == "fmp4" and h[-1] == "/w/s/live.m3u8" and "-an" not in h
    assert h[h.index("-hls_time") + 1] == "1"                          # segments de 1 s : premières images plus tôt


# --- API ---------------------------------------------------------------------------------------------------------------

def test_start_shared_stop_and_errors(ctx, root, users):
    client, _, _, queue = ctx
    admin, _ = users
    vid, keep = active_flow(root)
    stopped = make_flow(str(root), "Arrêtée")
    son, keep2 = active_flow(root, "Son", kind="audio")
    r = client.post(f"/mxl/flows/{vid}/live", headers=admin)
    assert r.status_code == 201 and r.json()["state"] == "starting", r.text
    sid = r.json()["session_id"]
    want = json.loads(queue.r.get(mxl.LIVE_WANT + vid))
    assert want["session"] == sid and want["path"] == str(root) and 0 < queue.r.ttl(mxl.LIVE_WANT + vid) <= mxl.LIVE_KEEPALIVE
    assert client.post(f"/mxl/flows/{vid}/live", headers=admin).json()["session_id"] == sid      # même lecture partagée
    assert client.post(f"/mxl/flows/{stopped}/live", headers=admin).status_code == 409            # aucun écrivain
    assert client.post(f"/mxl/flows/{son}/live", headers=admin).status_code == 404                # pas une vidéo
    assert client.post("/mxl/flows/pas-un-uuid/live", headers=admin).status_code == 404
    assert client.get(f"/mxl/live/{sid}", headers=admin).json()["state"] == "starting"
    assert client.delete(f"/mxl/live/{sid}", headers=admin).status_code == 204
    assert not queue.r.exists(mxl.LIVE_WANT + vid)                                               # lecteur fermé
    keep.close(), keep2.close()


def test_at_most_two_live_sessions(ctx, root, users):
    client, _, _, _ = ctx
    admin, _ = users
    flows = [active_flow(root, f"Cam{i}") for i in range(3)]
    assert client.post(f"/mxl/flows/{flows[0][0]}/live", headers=admin).status_code == 201
    assert client.post(f"/mxl/flows/{flows[1][0]}/live", headers=admin).status_code == 201
    r = client.post(f"/mxl/flows/{flows[2][0]}/live", headers=admin)
    assert r.status_code == 409 and "2 lectures" in r.json()["detail"]
    for _, f in flows:
        f.close()


def test_playlist_segments_rights_and_keepalive(ctx, root, users):
    client, storage, _, queue = ctx
    admin, reader = users
    vid, keep = active_flow(root)
    sid = client.post(f"/mxl/flows/{vid}/live", headers=admin).json()["session_id"]
    pl = client.get(f"/mxl/live/{sid}/index.m3u8", headers=admin)
    assert pl.status_code == 200 and "#EXTINF" not in pl.text and "#EXT-X-ENDLIST" not in pl.text   # démarrage
    queue.r.set(mxl.LIVE_STATE + sid, json.dumps({"flow_id": vid, "state": "live", "durations": [2.0, 2.0]}))
    import io
    storage.put(mxl.live_key(sid, live.INIT), io.BytesIO(b"init"), "video/mp4")
    storage.put(mxl.live_key(sid, "seg_00001.m4s"), io.BytesIO(b"seg1"), "video/iso.segment")
    queue.r.expire(mxl.LIVE_WANT + vid, 3)
    pl = client.get(f"/mxl/live/{sid}/index.m3u8", headers=admin)
    assert pl.text.count("#EXTINF:") == 2 and queue.r.ttl(mxl.LIVE_WANT + vid) > 3                   # spectateur : maintenue
    assert client.get(f"/mxl/live/{sid}/init.mp4", headers=admin).content == b"init"
    assert client.get(f"/mxl/live/{sid}/seg_00001.m4s", headers=admin).content == b"seg1"
    assert client.get(f"/mxl/live/{sid}/seg_00002.m4s", headers=admin).status_code == 404
    assert client.get(f"/mxl/live/{sid}/../../etc", headers=admin).status_code == 404
    token = client.post("/auth/media-token", headers=admin).json()["token"]                              # lecteur <video>
    assert f"?access=" in client.get(f"/mxl/live/{sid}/index.m3u8", params={"access": token}).text
    assert client.get(f"/mxl/live/{sid}/index.m3u8", headers=reader).status_code == 403            # pas administrateur
    assert client.get(f"/mxl/live/{sid}/seg_00001.m4s", headers=reader).status_code == 403
    assert client.get(f"/mxl/live/{sid}/index.m3u8").status_code == 401
    queue.r.set(mxl.LIVE_STATE + sid, json.dumps({"flow_id": vid, "state": "ended", "durations": []}))
    assert "#EXT-X-ENDLIST" in client.get(f"/mxl/live/{sid}/index.m3u8", headers=admin).text
    for method, path in (("post", f"/mxl/flows/{vid}/live"), ("get", f"/mxl/live/{sid}"), ("delete", f"/mxl/live/{sid}")):
        assert getattr(client, method)(path, headers=reader).status_code == 403
    keep.close()


# --- Service d'ingest ------------------------------------------------------------------------------------------------

class FakeProc:
    def __init__(self, args, out_dir=None, fail=False):
        self.args, self.returncode, self.stdout = args, None, None
        if out_dir:                                                    # « FFmpeg » : init + 2 segments + liste
            with open(os.path.join(out_dir, "init.mp4"), "wb") as f:
                f.write(b"init")
            lines = ["#EXTM3U", '#EXT-X-MAP:URI="init.mp4"']
            for i in range(2):
                with open(os.path.join(out_dir, f"seg_{i:05d}.m4s"), "wb") as f:
                    f.write(b"seg%d" % i)
                lines += ["#EXTINF:2.000000,", f"seg_{i:05d}.m4s"]
            with open(os.path.join(out_dir, "live.m3u8"), "w") as f:
                f.write("\n".join(lines) + "\n")
        if fail:
            self.returncode = 1

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


def make_recorder(ctx, monkeypatch, fail=False, available=True):
    _, storage, Session, queue = ctx
    rec = Recorder(Session, storage, queue, get_settings(), free_bytes=lambda: 10 ** 12, require_mount=False)
    procs = []

    def spawn(args, stdout=None, stdin=None, stderr=None):
        p = FakeProc(args, out_dir=os.path.dirname(args[-1]) if args[0] == "ffmpeg" else None, fail=fail and args[0] != "ffmpeg")
        if stderr is not None and fail and args[0] != "ffmpeg":
            stderr.write(b"ERROR: flow not found")
            stderr.flush()
        procs.append(p)
        return p
    rec._mxl_live_spawn = spawn
    monkeypatch.setattr(mxl, "capabilities", lambda *a, **k: {"available": available, "reason": None if available else "SDK MXL absent"})
    return rec, procs


def test_ingest_publishes_then_stops_without_viewer(ctx, root, monkeypatch):
    _, storage, _, queue = ctx
    rec, procs = make_recorder(ctx, monkeypatch)
    vid, sid = str(uuid.uuid4()), uuid.uuid4().hex
    queue.r.set(mxl.LIVE_STATE + sid, json.dumps({"flow_id": vid, "state": "starting", "durations": []}))
    queue.r.set(mxl.LIVE_WANT + vid, json.dumps({"session": sid, "path": str(root)}), ex=30)
    rec._mxl_live_tick(mxl)                                            # démarrage
    assert [p.args[0].split("/")[-1] for p in procs] == ["gst-launch-1.0", "ffmpeg"]
    rec._mxl_live_tick(mxl)                                            # publication
    st = json.loads(queue.r.get(mxl.LIVE_STATE + sid))
    assert st["state"] == "live" and st["durations"] == [2.0, 2.0]
    keys = [k for k in storage.objects if k.startswith(f"live/mxl-{sid}/")]
    assert sorted(keys) == sorted([mxl.live_key(sid, n) for n in ("init.mp4", "seg_00000.m4s", "seg_00001.m4s")])
    queue.r.delete(mxl.LIVE_WANT + vid)                                # plus de spectateur
    rec._mxl_live_tick(mxl)
    assert json.loads(queue.r.get(mxl.LIVE_STATE + sid))["state"] == "ended"
    assert all(p.returncode is not None for p in procs)                # encodage arrêté
    assert not [k for k in storage.objects if k.startswith(f"live/mxl-{sid}/")]   # segments supprimés
    assert not [f for f in os.listdir(get_settings().ingest_work_root) if f.startswith(".mxl-live")]
    queue.r.set(mxl.LIVE_WANT + vid, json.dumps({"session": sid, "path": str(root)}), ex=30)
    rec._mxl_live_tick(mxl)
    assert len(procs) == 2                                             # session terminée : jamais relancée


def test_ingest_max_duration_error_and_sdk_absent(ctx, root, monkeypatch):
    _, _, _, queue = ctx
    rec, procs = make_recorder(ctx, monkeypatch)
    vid, sid = str(uuid.uuid4()), uuid.uuid4().hex
    queue.r.set(mxl.LIVE_WANT + vid, json.dumps({"session": sid, "path": str(root)}), ex=30)
    rec._mxl_live_tick(mxl)
    rec._mxl_live[sid]["started"] -= mxl.LIVE_MAX_SECONDS + 1          # 10 min écoulées
    rec._mxl_live_tick(mxl)
    st = json.loads(queue.r.get(mxl.LIVE_STATE + sid))
    assert st["state"] == "ended" and "durée maximale" in st["error"] and not queue.r.exists(mxl.LIVE_WANT + vid)
    rec2, _ = make_recorder(ctx, monkeypatch, fail=True)                # écrivain arrêté : GStreamer en erreur
    vid2, sid2 = str(uuid.uuid4()), uuid.uuid4().hex
    queue.r.set(mxl.LIVE_WANT + vid2, json.dumps({"session": sid2, "path": str(root)}), ex=30)
    rec2._mxl_live_tick(mxl)
    rec2._mxl_live_tick(mxl)
    st = json.loads(queue.r.get(mxl.LIVE_STATE + sid2))
    assert st["state"] == "error" and "flow not found" in st["error"]
    rec3, procs3 = make_recorder(ctx, monkeypatch, available=False)     # SDK absent
    vid3, sid3 = str(uuid.uuid4()), uuid.uuid4().hex
    queue.r.set(mxl.LIVE_WANT + vid3, json.dumps({"session": sid3, "path": str(root)}), ex=30)
    rec3._mxl_live_tick(mxl)
    st = json.loads(queue.r.get(mxl.LIVE_STATE + sid3))
    assert st["state"] == "error" and "SDK MXL absent" in st["error"] and procs3 == []
    vid4, sid4 = str(uuid.uuid4()), uuid.uuid4().hex                   # domaine hors de la racine : refusé
    queue.r.set(mxl.LIVE_WANT + vid4, json.dumps({"session": sid4, "path": "/etc"}), ex=30)
    rec._mxl_live_tick(mxl)
    assert json.loads(queue.r.get(mxl.LIVE_STATE + sid4))["error"] == "domaine invalide"


# --- Essai réel ------------------------------------------------------------------------------------------------------------

def _real_ok() -> bool:
    return bool(shutil.which("docker") and shutil.which("ffmpeg")) and \
        subprocess.run(["docker", "image", "inspect", MXL_IMAGE], capture_output=True).returncode == 0


@pytest.mark.skipif(not _real_ok(), reason=f"image {MXL_IMAGE}, Docker ou FFmpeg absents")
def test_real_live_preview_is_h264_video(ctx, tmp_path, monkeypatch):
    """Écrivain réel (mxl-test-source, 1080p25) → lecture en direct (GStreamer mxlsrc dans l'image MXL, FFmpeg) →
    segments publiés : vidéo H.264 288 lignes, 12,5 i/s, plusieurs secondes continues, premiers segments rapides."""
    client, storage, Session, queue = ctx
    dom = tempfile.mkdtemp(prefix="mam-mxl-live-", dir=str(tmp_path))
    os.chmod(dom, 0o777)
    monkeypatch.setenv("MXL_DOMAINS", dom)
    monkeypatch.setenv("INGEST_WORK_ROOT", str(tmp_path / "work"))
    os.makedirs(tmp_path / "work")
    script = os.path.join(os.path.dirname(__file__), "..", "scripts", "mxl-test-source.sh")
    name = f"mam-mxl-live-r-{uuid.uuid4().hex[:6]}"
    subprocess.run([script, "stop"], capture_output=True)
    rec = Recorder(Session, storage, queue, get_settings(), free_bytes=lambda: 10 ** 12, require_mount=False)
    try:
        assert subprocess.run([script, "start", "--root", dom, "--duration", "60", "--pattern", "ball"], capture_output=True).returncode == 0
        time.sleep(3)
        vid = next(f["id"] for f in mxl.discover(dom)["flows"] if f["kind"] == "video")

        def spawn(args, stdout=None, stdin=None, stderr=None):
            if args[0] != "ffmpeg":                                    # GStreamer + SDK : dans l'image MXL
                args = ["docker", "run", "--rm", "-i", "--name", name, "-v", f"{dom}:{dom}:ro", MXL_IMAGE, *args]
            return subprocess.Popen(args, stdout=stdout, stdin=stdin, stderr=stderr)
        rec._mxl_live_spawn = spawn
        monkeypatch.setattr(mxl, "capabilities", lambda *a, **k: {"available": True, "reason": None})
        sid = uuid.uuid4().hex
        queue.r.set(mxl.LIVE_WANT + vid, json.dumps({"session": sid, "path": dom}), ex=60)
        t0 = time.time()
        deadline = t0 + 40
        st, first = {}, None
        while time.time() < deadline:
            rec._mxl_live_tick(mxl)
            st = json.loads(queue.r.get(mxl.LIVE_STATE + sid) or "{}")
            if first is None and st.get("durations"):
                first = time.time() - t0
            if len(st.get("durations") or []) >= 4:
                break
            time.sleep(1)
        assert st.get("state") == "live" and len(st["durations"]) >= 4, st
        print(f"premier segment publié {first:.1f} s après la demande")
        assert first is not None and first <= 8, first             # premières images en quelques secondes
        whole = tmp_path / "whole.mp4"
        whole.write_bytes(storage.objects[mxl.live_key(sid, live.INIT)][0]
                          + b"".join(storage.objects[mxl.live_key(sid, f"seg_{i:05d}.m4s")][0] for i in range(len(st["durations"]))))
        info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,profile,pix_fmt,height,r_frame_rate:format=duration",
                                          "-of", "json", str(whole)], capture_output=True, text=True).stdout)
        v = info["streams"][0]
        assert (v["codec_name"], v["height"], v["r_frame_rate"]) == ("h264", 288, "25/2") and float(info["format"]["duration"]) >= 3.5
        assert (v["profile"], v["pix_fmt"]) == ("Constrained Baseline", "yuv420p"), v      # décodable par les navigateurs (MSE)
        queue.r.delete(mxl.LIVE_WANT + vid)
        rec._mxl_live_tick(mxl)
        assert json.loads(queue.r.get(mxl.LIVE_STATE + sid))["state"] == "ended"
        assert not [k for k in storage.objects if k.startswith(f"live/mxl-{sid}/")]
    finally:
        subprocess.run([script, "stop"], capture_output=True)
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        # flux écrits par le conteneur (root) : supprimés par Docker, sinon pytest ne peut pas nettoyer tmp_path
        subprocess.run(["docker", "run", "--rm", "--user", "0", "--entrypoint", "sh", "-v", f"{dom}:/d", MXL_IMAGE, "-c",
                        "rm -rf /d/*"], capture_output=True)


def test_live_sessions_handled_every_half_second_between_supervisions(monkeypatch):
    """Entre deux supervisions (3 s), les lectures en direct sont traitées toutes les 0,5 s (premières images plus tôt),
    seulement si la racine MXL est utilisable ; une erreur n'arrête pas l'attente."""
    import threading
    r = Recorder.__new__(Recorder)
    calls = []

    def tick(m):
        calls.append(time.monotonic())
        if len(calls) == 2:
            raise RuntimeError("Redis coupé")
    r._mxl_live_tick = tick
    monkeypatch.setattr(Recorder, "LIVE_TICK_SECONDS", 0.05)
    r._mxl_root_ok = True
    t = time.monotonic()
    r._wait_with_live(threading.Event(), 0.5)
    assert 0.45 <= time.monotonic() - t < 0.8 and len(calls) >= 6
    calls.clear()
    r._mxl_root_ok = False                                              # MXL indisponible : rien n'est lancé
    r._wait_with_live(threading.Event(), 0.2)
    assert calls == []
    stop = threading.Event(); stop.set()                                # arrêt du service : retour immédiat
    t = time.monotonic(); r._wait_with_live(stop, 5)
    assert time.monotonic() - t < 0.1
