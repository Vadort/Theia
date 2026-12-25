"""Proxy en cours de création des ingests en direct (mam.live) : arguments FFmpeg, listes HLS, priorité
dans la file et échéance des tâches longues, enregistreur, publication progressive des segments par le
transcoder, API (droits, jeton média), lanceur (montage en lecture seule), nettoyage ; puis un vrai
fichier MPEG-TS qui grossit, suivi par FFmpeg."""
import json
import os
import shutil
import subprocess
import threading
import time
import uuid

import fakeredis
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from mam import live
from mam.auth import hash_password
from mam.db import Base
from mam.models import (Asset, Derivative, DerivativeKind, DerivativeStatus, FolderGrant, FolderRole, IngestRecording,
                        User)
from mam.permissions import create_folder
from mam.queue import TaskQueue
from mam.runner import _keep_visible
from mam.transcoder.ffmpeg import Profile
from mam.transcoder.worker import Transcoder
from test_ingest_recorder import env, recordings, worker  # noqa: F401  (fixture de l'enregistreur)

PASSWORD = "mot de passe solide"


# --- mam.live : arguments et listes de lecture ----------------------------------------------------------

def test_live_args_follow_growing_file_and_produce_browser_hls():
    args = live.live_args("/input/stream.ts", "/work/j", Profile(threads=2, proxy_max_height=720), 20)
    assert args[:6] == ["-follow", "1", "-rw_timeout", "20000000", "-i", "/input/stream.ts"]
    assert args[args.index("-c:v") + 1] == "libx264" and args[args.index("-profile:v") + 1] == "high"
    assert args[args.index("-pix_fmt") + 1] == "yuv420p" and args[args.index("-c:a") + 1] == "aac"
    assert args[args.index("-force_key_frames") + 1] == "expr:gte(t,n_forced*2)"     # segments de 2 s indépendants
    assert args[args.index("-hls_segment_type") + 1] == "fmp4" and args[args.index("-hls_playlist_type") + 1] == "event"
    assert args[-1] == "/work/j/live.m3u8" and args[args.index("-hls_segment_filename") + 1] == "/work/j/seg_%05d.m4s"
    assert all(isinstance(a, str) for a in args) and len(args) <= 64                  # limite du lanceur


def test_live_args_nvenc_same_hls_with_gpu_encoder():
    args = live.live_args("/input/stream.ts", "/work/j", Profile(threads=2, proxy_max_height=720), 20, nvenc=True)
    assert args[args.index("-c:v") + 1] == "h264_nvenc" and args[args.index("-profile:v") + 1] == "high"
    assert args[args.index("-pix_fmt") + 1] == "yuv420p" and "-crf" not in args and "-sc_threshold" not in args
    assert args[args.index("-forced-idr") + 1] == "1" and args[args.index("-no-scenecut") + 1] == "1"
    assert args[args.index("-force_key_frames") + 1] == "expr:gte(t,n_forced*2)"
    assert args[args.index("-hls_segment_type") + 1] == "fmp4" and args[-1] == "/work/j/live.m3u8"
    assert all(isinstance(a, str) for a in args) and len(args) <= 64                  # limite du lanceur


def test_live_args_whole_chain_on_the_card():
    args = live.live_args("/input/stream.ts", "/work/j", Profile(threads=2, proxy_max_height=720), 20, nvenc=True, cuda=True)
    assert args[:6] == ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-follow", "1"] and "-pix_fmt" not in args
    vf = args[args.index("-vf") + 1]
    assert vf.startswith("yadif_cuda=deint=interlaced,scale_cuda=-2:") and vf.endswith(":format=nv12")
    assert len(args) <= 64                                                            # limite du lanceur


def test_parse_ffmpeg_playlist_keeps_only_ordered_known_segments():
    text = ("#EXTM3U\n#EXT-X-MAP:URI=\"init.mp4\"\n#EXTINF:2.000000,\nseg_00000.m4s\n#EXTINF:1.960000,\nseg_00001.m4s\n"
            "#EXTINF:2.0,\nseg_00003.m4s\n#EXTINF:2.0,\nseg_00004.m4s\n")
    assert live.parse_ffmpeg_playlist(text) == [(0, 2.0), (1, 1.96)]                  # s'arrête au trou
    assert live.parse_ffmpeg_playlist("#EXTINF:2,\n../../etc/passwd\n") == []
    assert live.parse_ffmpeg_playlist("") == []


def test_build_playlist_event_then_endlist():
    growing = live.build_playlist([2.0, 2.04], ended=False)
    assert "#EXT-X-PLAYLIST-TYPE:EVENT" in growing and "#EXT-X-ENDLIST" not in growing
    assert '#EXT-X-MAP:URI="init.mp4"' in growing and "#EXT-X-TARGETDURATION:3" in growing
    assert growing.count("#EXTINF:") == 2 and "seg_00001.m4s" in growing
    assert live.build_playlist([2.0], ended=True).rstrip().endswith("#EXT-X-ENDLIST")


# --- File : priorité et tâches longues ------------------------------------------------------------------

def test_priority_task_taken_before_waiting_ones():
    q = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 3, 60, 3600)
    q.enqueue("derive", "proxy", "a")
    q.enqueue("derive", "pivot", "b")
    assert q.enqueue("derive", "live", "r", priority=True)
    assert not q.enqueue("derive", "live", "r", priority=True)                       # anti-doublon conservé
    assert [q.reserve("derive", 0.1).type for _ in range(3)] == ["live", "proxy", "pivot"]


def test_long_task_kept_visible_while_worker_alive():
    q = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 3, 3, 3600)
    q.enqueue("derive", "live", "r")
    task = q.reserve("derive", 0.1)
    with _keep_visible(q, task):
        time.sleep(4.5)                                     # plus long que le délai de visibilité (3 s)
        assert q.recover_stale("derive") == 0               # pas repris en double : l'échéance est repoussée
    q.ack(task)
    assert q.stats("derive") == {"pending": 0, "processing": 0, "failed": 0}
    assert not q.touch(task)                                # tâche terminée : plus rien à repousser


# --- Enregistreur ----------------------------------------------------------------------------------------

def test_recorder_writes_per_recording_dir_and_requests_priority_live_proxy(env):  # noqa: F811
    rec, Session, storage, queue, ids, procs, _, _ = env
    queue.enqueue("derive", "proxy", "deja-en-file")
    worker(rec, Session, ids["source"]).listen_once()
    [r] = recordings(Session)
    root = rec.settings.ingest_work_root
    assert r.local_path == os.path.join(root, str(r.id), "stream.ts")                # dossier propre (monté seul)
    assert r.live_status == "pending"
    # file dédiée aux proxys en direct (quota de places : ils ne bloquent jamais les autres traitements)
    assert json.loads(queue.r.lindex("mam:q:derive-live", -1)) == {"type": "live", "asset_id": str(r.id), "attempts": 0}
    assert queue.r.llen("mam:q:derive") == 1                                           # la tâche ordinaire reste seule
    rec.finalize_pending()
    assert not os.listdir(root)                                                       # fichier et dossier supprimés


def test_empty_recording_dirs_swept_but_never_active_or_recent_ones(env):  # noqa: F811
    rec, Session, _, _, _, _, _, _ = env
    root = rec.settings.ingest_work_root
    old_empty, active, full, recent = (str(uuid.uuid4()) for _ in range(4))
    for d in (old_empty, active, full, recent, "pas-un-enregistrement"):
        os.makedirs(os.path.join(root, d))
    open(os.path.join(root, full, "stream.ts"), "wb").write(b"x")
    with Session() as s:
        s.add(IngestRecording(id=uuid.UUID(active), source_name="P", protocol="srt", status="receiving"))
        s.commit()
    past = time.time() - 120
    for d in (old_empty, active, full, "pas-un-enregistrement"):
        os.utime(os.path.join(root, d), (past, past))
    assert rec.sweep_empty_dirs() == 1
    assert sorted(os.listdir(root)) == sorted([active, full, recent, "pas-un-enregistrement"])


def test_live_proxy_can_be_disabled(env, monkeypatch):  # noqa: F811
    rec, Session, _, queue, ids, _, _, _ = env
    monkeypatch.setenv("LIVE_PROXY_ENABLED", "false")
    from mam.config import Settings
    rec.settings = Settings()
    worker(rec, Session, ids["source"]).listen_once()
    [r] = recordings(Session)
    assert r.live_status is None and queue.stats("derive")["pending"] == 0


# --- Transcoder : publication progressive ----------------------------------------------------------------

class Store:
    def __init__(self):
        self.objects, self.deleted = {}, []

    def put(self, key, f, ct):
        self.objects[key] = (f.read(), ct)

    def download(self, key, f):
        f.write(b"src")

    def delete(self, key):
        self.deleted.append(key)
        self.objects.pop(key, None)


@pytest.fixture
def tx():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    queue = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 3, 60, 3600)
    return Session, queue, Store()


def add_recording(Session, status="receiving", live_status="pending", path="/ingest/x/stream.ts", received=10 ** 6):
    rid, aid = uuid.uuid4(), uuid.uuid4()
    with Session() as s:
        s.add(IngestRecording(id=rid, source_name="Plateau", protocol="srt", status=status, local_path=path,
                              asset_id=aid, live_status=live_status, bytes_received=received))
        s.commit()
    return rid, aid


def get(Session, rid):
    with Session() as s:
        return s.get(IngestRecording, rid)


def fake_live_ffmpeg(Session, rid, seen, segments=3, error=None, end_reception=False):
    """Écrit init + segments un par un, avec la liste de FFmpeg, comme le muxer HLS. `end_reception` : la
    réception se termine pendant le job (cas normal : FFmpeg s'arrête après la fin du flux)."""
    def run(args, timeout, on_progress=None, duration=None, **extra):
        seen["args"], seen["extra"], seen["during"] = args, extra, []
        out = os.path.dirname(args[-1])
        with open(os.path.join(out, "init.mp4"), "wb") as f:
            f.write(b"init")
        lines = ["#EXTM3U", '#EXT-X-MAP:URI="init.mp4"']
        for i in range(segments):
            with open(os.path.join(out, f"seg_{i:05d}.m4s"), "wb") as f:
                f.write(b"seg%d" % i)
            lines += ["#EXTINF:2.000000,", f"seg_{i:05d}.m4s"]
            with open(args[-1] + ".tmp", "w") as f:
                f.write("\n".join(lines) + "\n")
            os.replace(args[-1] + ".tmp", args[-1])
            time.sleep(0.25)
            seen["during"].append(len(get(Session, rid).live_segments))
        if end_reception:
            with Session() as s:
                s.get(IngestRecording, rid).status = "finalizing"
                s.commit()
        if error:
            raise error
    return run


def make(tx, ffmpeg):
    Session, queue, store = tx
    return Transcoder(Session, store, queue, Profile(threads=1), timeout=5, ffmpeg=ffmpeg, live_poll_seconds=0.05,
                      live_idle_seconds=3)


def test_segments_published_while_recording_then_complete(tx):
    Session, queue, store = tx
    rid, _ = add_recording(Session)
    seen = {}
    t = make(tx, fake_live_ffmpeg(Session, rid, seen, end_reception=True))
    queue.enqueue("derive", "live", str(rid), priority=True)
    t.handle(queue.reserve("derive", 0.1))
    r = get(Session, rid)
    assert r.live_status == "complete" and r.live_error is None and r.live_segments == [2.0, 2.0, 2.0]
    assert max(seen["during"]) >= 1                         # publiés pendant que FFmpeg tournait encore
    assert store.objects[live.init_key(rid)] == (b"init", "video/mp4")
    assert store.objects[live.segment_key(rid, 2)] == (b"seg2", "video/iso.segment")
    assert seen["args"][5] == "/ingest/x/stream.ts" and seen["extra"] == {}            # mode local : vrai chemin
    assert queue.stats("derive") == {"pending": 0, "processing": 0, "failed": 0}


def test_dedicated_container_reads_recording_from_read_only_input(tx):
    Session, queue, store = tx
    rid, _ = add_recording(Session)
    seen = {}
    runner = fake_live_ffmpeg(Session, rid, seen, segments=1)

    class Launcher:
        input_root = "/input"

        def __call__(self, *a, **k):
            return runner(*a, **k)
    make(tx, Launcher()).process_live(str(rid))
    assert seen["args"][5] == "/input/stream.ts" and seen["extra"] == {"input_dir": str(rid)}


def test_ffmpeg_error_keeps_published_segments_and_is_not_retried(tx):
    from mam.transcoder.ffmpeg import FFmpegError
    Session, queue, store = tx
    rid, _ = add_recording(Session)
    t = make(tx, fake_live_ffmpeg(Session, rid, {}, segments=2, error=FFmpegError("flux illisible")))
    queue.enqueue("derive", "live", str(rid), priority=True)
    t.handle(queue.reserve("derive", 0.1))
    r = get(Session, rid)
    assert r.live_status == "failed" and "flux illisible" in r.live_error and r.live_segments == [2.0, 2.0]
    assert queue.stats("derive") == {"pending": 0, "processing": 0, "failed": 0}       # pas de nouvelle tentative


def test_started_after_reception_ended_is_skipped(tx):
    Session, queue, store = tx
    rid, _ = add_recording(Session, status="finalizing")
    called = []
    make(tx, lambda *a, **k: called.append(a)).process_live(str(rid))
    r = get(Session, rid)
    assert r.live_status == "skipped" and "après l'enregistrement" in r.live_error and not called
    rid2, _ = add_recording(Session, status="completed", live_status="live")           # reprise après redémarrage
    make(tx, lambda *a, **k: called.append(a)).process_live(str(rid2))
    assert get(Session, rid2).live_status == "failed" and not called


def test_live_stopped_on_silence_while_still_receiving_is_reported(tx):
    Session, queue, store = tx
    rid, _ = add_recording(Session)

    def ffmpeg(args, timeout, **extra):                 # FFmpeg finit (rw_timeout) alors que la réception continue
        fake_live_ffmpeg(Session, rid, {}, segments=1)(args, timeout)
    make(tx, ffmpeg).process_live(str(rid))
    r = get(Session, rid)
    assert r.live_status == "failed" and "l'enregistrement continue" in r.live_error and r.live_segments == [2.0]


def test_ffmpeg_waits_for_first_received_bytes(tx):
    Session, queue, store = tx
    rid, _ = add_recording(Session, received=0)
    seen = {}

    def recorder_writes_later():
        time.sleep(0.6)
        with Session() as s:
            s.get(IngestRecording, rid).bytes_received = 500_000
            s.commit()
    threading.Thread(target=recorder_writes_later).start()
    started = time.monotonic()
    run = fake_live_ffmpeg(Session, rid, seen, segments=1, end_reception=True)
    make(tx, lambda *a, **k: (seen.setdefault("at", time.monotonic() - started), run(*a, **k))).process_live(str(rid))
    assert seen["at"] >= 0.5 and get(Session, rid).live_status == "complete"
    rid2, _ = add_recording(Session, received=0)                       # rien ne vient : abandon, FFmpeg jamais lancé
    t = make(tx, lambda *a, **k: pytest.fail("FFmpeg lancé sans données"))
    t.live_start_timeout = 0.3
    t.process_live(str(rid2))
    r = get(Session, rid2)
    assert r.live_status == "failed" and "aucune donnée" in r.live_error


def test_final_proxy_replaces_live_segments(tx):
    from web_mp4 import WEB_MP4, web_probe
    Session, queue, store = tx
    rid, aid = add_recording(Session, status="completed", live_status="complete")
    with Session() as s:
        r = s.get(IngestRecording, rid)
        r.live_segments = [2.0, 2.0]
        s.add(Asset(id=aid, title="t", filename="f.ts", mime_type="video/mp2t", size_bytes=3, storage_key="o",
                    duration_seconds=4.0, media_metadata={"detected_kind": "video"}))
        s.commit()
    for key in (live.init_key(rid), live.segment_key(rid, 0), live.segment_key(rid, 1)):
        store.objects[key] = (b"x", "video/mp4")

    def ffmpeg(args, timeout, on_progress=None, duration=None, idle_timeout=None):
        with open(args[-1], "wb") as f:
            f.write(WEB_MP4)
    t = Transcoder(Session, store, queue, Profile(max_output_bytes=10_000), timeout=5, ffmpeg=ffmpeg, probe=web_probe)
    t.process(str(aid), DerivativeKind.PROXY)
    r = get(Session, rid)
    assert r.live_status == "replaced" and r.live_segments == []
    assert not [k for k in store.objects if k.startswith("live/")]


def test_live_ending_after_final_proxy_drops_segments(tx):
    Session, queue, store = tx
    rid, aid = add_recording(Session)
    with Session() as s:
        s.add(Asset(id=aid, title="t", filename="f.ts", mime_type="video/mp2t", size_bytes=3, storage_key="o"))
        s.flush()
        s.add(Derivative(asset_id=aid, kind=DerivativeKind.PROXY, format="mp4", status=DerivativeStatus.READY,
                         storage_key="d", attempts=1))
        s.commit()
    make(tx, fake_live_ffmpeg(Session, rid, {}, segments=1, end_reception=True)).process_live(str(rid))
    r = get(Session, rid)
    assert r.live_status == "replaced" and not [k for k in store.objects if k.startswith("live/")]


# --- API ---------------------------------------------------------------------------------------------------

@pytest.fixture
def world(ctx):
    client, storage, Session, queue = ctx
    with Session() as s:
        people = {}
        for name in ("lecteur", "autre"):
            people[name] = User(email=f"{name}@example.org", password_hash=hash_password(PASSWORD))
            s.add(people[name])
        s.flush()
        direct = create_folder(s, "Direct", None)
        s.add(FolderGrant(folder_id=direct.id, user_id=people["lecteur"].id, role=FolderRole.READER))
        rid, aid = uuid.uuid4(), uuid.uuid4()
        s.add(IngestRecording(id=rid, source_name="Plateau", protocol="srt", status="receiving", folder_id=direct.id,
                              asset_id=aid, live_status="live", live_segments=[2.0, 2.0]))
        s.commit()
    for key in (live.init_key(rid), live.segment_key(rid, 0), live.segment_key(rid, 1)):
        storage.objects[key] = (b"donnees-" + key.encode(), "video/mp4")

    def login(name):
        r = client.post("/auth/login", json={"email": f"{name}@example.org", "password": PASSWORD})
        return {"Authorization": f"Bearer {r.json()['access_token']}"}
    return client, Session, storage, rid, aid, direct.id, login


def test_live_playlist_and_segments_follow_folder_rights(world):
    client, Session, storage, rid, aid, fid, login = world
    reader, other = login("lecteur"), login("autre")
    r = client.get(f"/ingest/recordings/{rid}/live/index.m3u8", headers=reader)
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    assert r.headers["cache-control"] == "no-store" and "#EXT-X-ENDLIST" not in r.text and "seg_00001.m4s" in r.text
    seg = client.get(f"/ingest/recordings/{rid}/live/seg_00001.m4s", headers=reader)
    assert seg.status_code == 200 and seg.content == b"donnees-" + live.segment_key(rid, 1).encode()
    assert client.get(f"/ingest/recordings/{rid}/live/init.mp4", headers=reader).status_code == 200
    part = client.get(f"/ingest/recordings/{rid}/live/seg_00000.m4s", headers={**reader, "Range": "bytes=0-3"})
    assert part.status_code == 206
    for name in ("seg_00002.m4s", "seg_1.m4s", "..%2F..%2Fsecret", "live.m3u8"):         # non publié ou inconnu
        assert client.get(f"/ingest/recordings/{rid}/live/{name}", headers=reader).status_code == 404
    for path in ("index.m3u8", "init.mp4", "seg_00000.m4s"):                              # sans droit : introuvable
        assert client.get(f"/ingest/recordings/{rid}/live/{path}", headers=other).status_code == 404
    assert client.get(f"/ingest/recordings/{rid}/live/index.m3u8").status_code == 401


def test_live_playlist_with_media_token_and_end(world):
    client, Session, storage, rid, aid, fid, login = world
    reader = login("lecteur")
    token = client.post("/auth/media-token", headers=reader).json()["token"]
    text = client.get(f"/ingest/recordings/{rid}/live/index.m3u8", params={"access": token}).text
    assert f"seg_00000.m4s?access={token}" in text and f'URI="init.mp4?access={token}"' in text
    assert client.get(f"/ingest/recordings/{rid}/live/seg_00000.m4s", params={"access": token}).status_code == 200
    with Session() as s:
        s.get(IngestRecording, rid).live_status = "complete"
        s.commit()
    assert client.get(f"/ingest/recordings/{rid}/live/index.m3u8", headers=reader).text.rstrip().endswith("#EXT-X-ENDLIST")


def test_recordings_list_and_asset_detail_expose_live_proxy(world):
    client, Session, storage, rid, aid, fid, login = world
    reader = login("lecteur")
    [item] = client.get("/ingest/recordings", headers=reader).json()["items"]
    assert (item["live_status"], item["live_segments"], item["live_duration_seconds"]) == ("live", 2, 4.0)
    with Session() as s:
        s.add(Asset(id=aid, title="t", filename="f.ts", mime_type="video/mp2t", size_bytes=3, storage_key="o", folder_id=fid))
        s.commit()
    detail = client.get(f"/assets/{aid}", headers=reader).json()
    assert detail["live_proxy"] == {"recording_id": str(rid), "status": "live", "segments": 2, "duration_seconds": 4.0,
                                    "playlist": f"/ingest/recordings/{rid}/live/index.m3u8"}
    with Session() as s:
        s.add(Derivative(asset_id=aid, kind=DerivativeKind.PROXY, format="mp4", status=DerivativeStatus.READY,
                         storage_key="d", attempts=1))
        s.commit()
    assert client.get(f"/assets/{aid}", headers=reader).json()["live_proxy"] is None   # proxy définitif prêt


def test_asset_deletion_removes_live_segments(world):
    client, Session, storage, rid, aid, fid, login = world
    with Session() as s:
        s.add(Asset(id=aid, title="t", filename="f.ts", mime_type="video/mp2t", size_bytes=3, storage_key="o", folder_id=fid))
        s.commit()
    admin = login_admin(client, Session)
    assert client.delete(f"/assets/{aid}", headers=admin).status_code == 204
    assert not [k for k in storage.objects if k.startswith("live/")]
    assert get(Session, rid).live_status == "replaced"


def login_admin(client, Session):
    with Session() as s:
        s.add(User(email="admin@example.org", password_hash=hash_password(PASSWORD), is_admin=True))
        s.commit()
    r = client.post("/auth/login", json={"email": "admin@example.org", "password": PASSWORD})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


# --- Lanceur : enregistrement monté en lecture seule -----------------------------------------------------

def test_launcher_mounts_recording_read_only_and_checks_paths(monkeypatch):
    from fastapi.testclient import TestClient

    from mam.launcher import main as launcher_main
    from mam.launcher.main import Launcher, Settings
    from test_launcher import TOKEN, FakeBackend
    monkeypatch.setenv("LAUNCHER_TOKEN", TOKEN)
    monkeypatch.setenv("INGEST_MAX_DURATION_SECONDS", "14400")
    backend = FakeBackend()
    launcher = Launcher(backend, Settings())
    assert launcher.s.max_timeout >= 14400 + 600                        # un direct de 4 h n'est pas coupé
    launcher_main.app.dependency_overrides[launcher_main.get_launcher] = lambda: launcher
    client, auth = TestClient(launcher_main.app), {"Authorization": f"Bearer {TOKEN}"}
    try:
        jid, rid = str(uuid.uuid4()), str(uuid.uuid4())
        args = ["-follow", "1", "-i", "/input/stream.ts", f"/work/{jid}/live.m3u8"]
        assert client.post("/jobs", json={"job_id": jid, "args": args, "timeout_s": 30}, headers=auth).status_code == 422
        assert client.post("/jobs", json={"job_id": jid, "args": args, "timeout_s": 30, "input_dir": "../etc"},
                           headers=auth).status_code == 422
        r = client.post("/jobs", json={"job_id": jid, "args": args, "timeout_s": 30, "input_dir": rid}, headers=auth)
        assert r.status_code == 200
        mounts = backend.specs[-1]["host_config"]["mounts"]
        assert mounts[1] == {"Type": "volume", "Source": "mam_ingestwork", "Target": "/input", "ReadOnly": True,
                             "VolumeOptions": {"Subpath": rid}}
        assert mounts[0]["ReadOnly"] is False and len(mounts) == 2
    finally:
        launcher_main.app.dependency_overrides.clear()


# --- Vrai FFmpeg : fichier MPEG-TS qui grossit -------------------------------------------------------------

@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg absent")
def test_real_growing_ts_is_followed_and_published_as_h264_hls(tx, tmp_path):
    from mam.indexer.probe import run_ffprobe
    from mam.transcoder.ffmpeg import web_playback_problem
    Session, queue, store = tx
    src = tmp_path / "rec" / "stream.ts"
    src.parent.mkdir()
    rid, _ = add_recording(Session, path=str(src), received=0)
    # « émetteur » : 8 s de flux 1080i MPEG-2 écrits en temps réel, comme l'enregistreur SRT
    writer = subprocess.Popen(["ffmpeg", "-nostdin", "-v", "error", "-re", "-f", "lavfi", "-i", "testsrc=duration=8:size=1920x1080:rate=25",
                               "-f", "lavfi", "-i", "sine=duration=8:sample_rate=48000", "-c:v", "mpeg2video", "-flags", "+ilme+ildct",
                               "-b:v", "8M", "-c:a", "mp2", "-f", "mpegts", "-flush_packets", "1", str(src)])
    t = Transcoder(Session, store, queue, Profile(threads=2, proxy_max_height=360), timeout=60,
                   live_poll_seconds=0.3, live_idle_seconds=3)
    during = []

    def watch():                                   # comme l'enregistreur : octets reçus mis à jour en base
        while writer.poll() is None:
            with Session() as s:
                s.get(IngestRecording, rid).bytes_received = src.stat().st_size if src.exists() else 0
                s.commit()
            during.append(len(get(Session, rid).live_segments))
            time.sleep(0.5)
    def end():                                     # comme l'enregistreur : fin de réception quand le flux s'arrête
        writer.wait()
        with Session() as s:
            s.get(IngestRecording, rid).status = "finalizing"
            s.commit()
    w, e = threading.Thread(target=watch), threading.Thread(target=end)
    w.start()
    e.start()
    t.process_live(str(rid))
    w.join()
    e.join()
    r = get(Session, rid)
    assert r.live_status == "complete", r.live_error
    assert max(during) >= 1                                          # lisible avant la fin de l'enregistrement
    assert 6.0 <= sum(r.live_segments) <= 9.0 and all(d <= 2.6 for d in r.live_segments[:-1])
    # init + segments concaténés : un MP4 fragmenté H.264/AAC lisible dans un navigateur
    whole = tmp_path / "whole.mp4"
    whole.write_bytes(store.objects[live.init_key(rid)][0]
                      + b"".join(store.objects[live.segment_key(rid, i)][0] for i in range(len(r.live_segments))))
    info = run_ffprobe(str(whole), 30)
    assert web_playback_problem(info, str(whole)) is None
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (v["codec_name"], v["profile"], v["height"], v.get("field_order", "progressive")) == ("h264", "High", 360, "progressive")
    assert not [f for f in os.listdir(tmp_path) if f.endswith(".m4s")]


def _gpu(available=True):
    from mam.transcoder.nvenc import NvencDetector, NvencStatus
    return NvencDetector(lambda: NvencStatus(available, "essai", time.time()))


def test_live_proxy_uses_nvenc_when_gpu_available(tx):
    Session, queue, store = tx
    rid, _ = add_recording(Session)
    seen = {}
    t = make(tx, fake_live_ffmpeg(Session, rid, seen, segments=2, end_reception=True))
    t.nvenc = _gpu()
    t.process_live(str(rid))
    assert seen["extra"] == {"gpu": True} and "h264_nvenc" in seen["args"]
    assert get(Session, rid).live_status == "complete"


def test_live_nvenc_refused_at_start_is_rerun_on_cpu(tx):
    from mam.transcoder.ffmpeg import FFmpegError
    Session, queue, store = tx
    rid, _ = add_recording(Session)
    calls, seen = [], {}
    ok = fake_live_ffmpeg(Session, rid, seen, segments=2, end_reception=True)

    def ffmpeg(args, timeout, **extra):
        calls.append((args[args.index("-c:v") + 1], extra))
        if len(calls) <= 2:
            with open(os.path.join(os.path.dirname(args[-1]), "init.mp4"), "wb") as f:
                f.write(b"partiel")
            raise FFmpegError("OpenEncodeSessionEx failed: out of memory")
        ok(args, timeout, **extra)
    t = make(tx, ffmpeg)
    t.nvenc = _gpu()
    t.process_live(str(rid))
    assert calls == [("h264_nvenc", {"gpu": True})] * 2 + [("libx264", {})]            # avec, puis sans décodage par la carte
    r = get(Session, rid)
    assert r.live_status == "complete" and r.live_segments == [2.0, 2.0]
    assert store.objects[live.init_key(rid)] == (b"init", "video/mp4")                # rien du premier essai
    assert not t.nvenc.status().available                                             # NVENC invalidé


def test_live_stream_the_card_cannot_decode_keeps_nvenc(tx):
    """Flux 4:2:2 : décodage par le processeur, encodage toujours par la carte, qui n'est pas écartée."""
    from mam.transcoder.ffmpeg import FFmpegError
    Session, queue, store = tx
    rid, _ = add_recording(Session)
    calls = []
    ok = fake_live_ffmpeg(Session, rid, {}, segments=2, end_reception=True)

    def ffmpeg(args, timeout, **extra):
        calls.append("-hwaccel" in args)
        if calls[-1]:
            raise FFmpegError("Impossible to convert between the formats supported by the filter")
        ok(args, timeout, **extra)
    t = make(tx, ffmpeg)
    t.nvenc = _gpu()
    t.process_live(str(rid))
    assert calls == [True, False] and t.nvenc.status().available
    assert get(Session, rid).live_status == "complete"


def test_live_nvenc_failure_after_segments_is_not_restarted(tx):
    from mam.transcoder.ffmpeg import FFmpegError
    Session, queue, store = tx
    rid, _ = add_recording(Session)
    calls = []
    run = fake_live_ffmpeg(Session, rid, {}, segments=2, error=FFmpegError("GPU perdu"))
    t = make(tx, lambda args, timeout, **k: (calls.append(1), run(args, timeout, **k)))
    t.nvenc = _gpu()
    t.process_live(str(rid))
    r = get(Session, rid)
    assert len(calls) == 1 and r.live_status == "failed" and "GPU perdu" in r.live_error and r.live_segments == [2.0, 2.0]


def test_live_objects_cleared_from_storage_listing_not_from_the_db_counter():
    """Test de charge (2 h) : proxy en direct relancé après l'arrêt brutal du transcoder, compteur remis à zéro en
    base, segments déjà publiés laissés dans MinIO. La suppression lit désormais le dossier live/<id>/ du stockage."""
    rid = uuid.uuid4()

    class Listing(Store):
        def delete_prefix(self, prefix):
            gone = [k for k in self.objects if k.startswith(prefix)]
            for k in gone:
                self.objects.pop(k)
            return len(gone)
    st = Listing()
    for k in [live.init_key(rid), *[live.segment_key(rid, i) for i in range(5)], "live/autre/init.mp4"]:
        st.objects[k] = (b"x", "video/mp4")
    rec = IngestRecording(id=rid, live_segments=[], live_status="failed")      # base : 0 segment connu
    live.drop_live(st, rec)
    assert sorted(st.objects) == ["live/autre/init.mp4"] and rec.live_status == "replaced"
    # Stockage sans listage : repli sur les segments connus en base.
    plain = Store()
    rec2 = IngestRecording(id=uuid.uuid4(), live_segments=[2.0, 2.0], live_status="complete")
    live.drop_live(plain, rec2)
    assert plain.deleted == [live.init_key(rec2.id), live.segment_key(rec2.id, 0), live.segment_key(rec2.id, 1)]


def test_s3_delete_prefix_pages_through_the_listing():
    from mam.storage import S3Storage
    calls = []

    class Client:
        def list_objects_v2(self, **kw):
            calls.append(("list", kw.get("ContinuationToken")))
            if kw.get("ContinuationToken") is None:
                return {"Contents": [{"Key": "live/r/a"}, {"Key": "live/r/b"}], "IsTruncated": True, "NextContinuationToken": "t2"}
            return {"Contents": [{"Key": "live/r/c"}], "IsTruncated": False}

        def delete_objects(self, Bucket, Delete):
            calls.append(("delete", [o["Key"] for o in Delete["Objects"]]))
    st = S3Storage.__new__(S3Storage)
    st.client, st.bucket = Client(), "b"
    assert st.delete_prefix("live/r/") == 3
    assert calls == [("list", None), ("delete", ["live/r/a", "live/r/b"]), ("list", "t2"), ("delete", ["live/r/c"])]
    with pytest.raises(ValueError):
        st.delete_prefix("live/r")                      # jamais un préfixe partiel (live/r… effacerait live/r2/)
