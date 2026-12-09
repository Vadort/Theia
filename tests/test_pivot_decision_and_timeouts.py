"""Transcodage intelligent du format pivot et durée de vie des conteneurs FFmpeg :
1. fichier déjà conforme : aucun transcodage, aucune copie, l'original enregistré comme pivot, décision visible ;
2. codec ou caractéristiques non conformes (conteneur, codec, cadence, balayage, audio, débit…) : transcodage lancé,
   critères en cause dans le job ;
3. traitement plus long que 600 s : pas de durée fixe, arrêt seulement si FFmpeg ne progresse plus (ou au plafond) ;
4. job en erreur ou interrompu : statut, message (logs), conteneur supprimé, relance possible depuis l'API."""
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

from mam.auth import hash_password
from mam.db import Base
from mam.indexer.probe import run_ffprobe
from mam.launcher.main import Launcher, Settings
from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, User
from mam.permissions import default_folder
from mam.pivot import DEFAULT_PROFILE, PROFILES
from mam.queue import TaskQueue
from mam.transcoder.ffmpeg import FFmpegError, FFmpegTimeout, Profile, Watchdog, run_ffmpeg
from mam.transcoder.worker import Transcoder
from test_launcher import FakeBackend
from test_pivot import XDCAM_PROBE, set_pivot

GB = 1024 ** 3
HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


class Store:
    """Stockage objet simulé ; `probe_source` permet l'analyse sur place, `download` compte les copies."""

    def __init__(self, path: str | None = None, data: bytes = b"src"):
        self.path, self.data, self.objects, self.downloads = path, data, {}, 0

    def probe_source(self, key):
        if self.path is None:
            raise OSError("pas de lecture directe")
        return self.path

    def download(self, key, f):
        self.downloads += 1
        f.write(open(self.path, "rb").read() if self.path and os.path.exists(self.path) else self.data)

    def put(self, key, f, ct):
        self.objects[key] = (f.read(), ct)

    def delete(self, key):
        self.objects.pop(key, None)


@pytest.fixture
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    set_pivot(Session, DEFAULT_PROFILE)                   # aucun format pivot par défaut : MXF choisi pour ces tests
    return Session, TaskQueue(fakeredis.FakeRedis(decode_responses=True), 2, 60, 3600)


def add_asset(Session, duration=60.0, folder_id=None):
    aid = uuid.uuid4()
    with Session() as s:
        s.add(Asset(id=aid, title="t", filename="rush.mxf", mime_type="application/mxf", size_bytes=100, folder_id=folder_id,
                    storage_key=f"originals/{aid}", duration_seconds=duration, status=AssetStatus.INDEXED,
                    media_metadata={"detected_kind": "video"}))
        s.commit()
    return aid


def derivative(Session, aid, kind=DerivativeKind.PIVOT):
    with Session() as s:
        return s.scalar(select(Derivative).where(Derivative.asset_id == aid, Derivative.kind == kind))


def make(env, store, calls, probe=None, timeout=600, ffmpeg=None):
    Session, queue = env

    def fake_ffmpeg(args, timeout, on_progress=None, duration=None, idle_timeout=None, **kw):
        calls.append({"args": args, "timeout": timeout, "idle": idle_timeout})
        with open(args[-1], "wb") as f:
            f.write(b"MXF" * 100)
    return Transcoder(Session, store, queue, Profile(threads=1), timeout=timeout, ffmpeg=ffmpeg or fake_ffmpeg,
                      probe=probe or run_ffprobe, long_timeout=86400, idle_timeout=300, pivot_max_bytes=20 * GB,
                      pivot_min_free_bytes=0, free_bytes=lambda p: 1000 * GB)


def variant(**changes):
    """Copie de XDCAM_PROBE avec des caractéristiques modifiées (vidéo, audio ou format)."""
    p = json.loads(json.dumps(XDCAM_PROBE))
    for key, value in changes.items():
        where, _, field = key.partition("__")
        target = p["format"] if where == "format" else p["format"]["tags"] if where == "tags" \
            else p["streams"][0] if where == "video" else p["streams"][1]
        target[field] = value
    return p


# --- 1. Déjà conforme : aucun transcodage -----------------------------------------------------------

def test_conform_file_registered_as_pivot_without_transcoding_or_copy(env):
    Session, _ = env
    aid, calls, store = add_asset(Session), [], Store(path="/stockage/rush.mxf")
    make(env, store, calls, probe=lambda src, t: XDCAM_PROBE).process(str(aid), DerivativeKind.PIVOT)
    d = derivative(Session, aid)
    assert d.status is DerivativeStatus.READY and d.uses_original and d.profile == DEFAULT_PROFILE
    assert calls == [] and store.downloads == 0 and store.objects == {}          # ni transcodage, ni copie
    assert d.decision["outcome"] == "conform" and d.decision["summary"] == "conforme — transcodage ignoré"
    assert all(c["ok"] for c in d.decision["criteria"]) and "aucune" in d.decision["copy"]
    assert {c["key"] for c in d.decision["criteria"]} >= {"container", "codec", "pix_fmt", "resolution", "frame_rate",
                                                          "scan", "bitrate", "audio", "readable"}
    with Session() as s:                                                       # original et métadonnées intacts
        a = s.get(Asset, aid)
        assert a.storage_key == f"originals/{aid}" and a.media_metadata == {"detected_kind": "video"}


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg absent")
@pytest.mark.parametrize("pid", list(PROFILES))
def test_real_file_already_in_each_pivot_format_is_not_transcoded(env, tmp_path, pid):
    """Vrai fichier dans le format pivot (produit par le profil lui-même), analysé par le vrai ffprobe."""
    from test_pivot import set_pivot
    src = tmp_path / "source.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=duration=2:size=640x360:rate=25",
                    "-f", "lavfi", "-i", "sine=duration=2", "-shortest", "-pix_fmt", "yuv420p", str(src)], check=True, timeout=60)
    prof = PROFILES[pid]
    pivot = tmp_path / f"deja.{prof.extension}"
    subprocess.run(["ffmpeg", "-v", "error", "-y", *prof.args(str(src), str(pivot), "25/1", 2, 10 * GB)], check=True, timeout=180)
    Session, _ = env
    set_pivot(Session, pid)
    aid, calls, store = add_asset(Session, duration=2.0), [], Store(path=str(pivot))
    make(env, store, calls).process(str(aid), DerivativeKind.PIVOT)
    d = derivative(Session, aid)
    assert d.status is DerivativeStatus.READY and d.uses_original, d.decision
    assert calls == [] and store.downloads == 0 and d.decision["outcome"] == "conform"


# --- 2. Non conforme : transcodage ------------------------------------------------------------------

@pytest.mark.parametrize("probe,failed", [
    ({"format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "60", "tags": {"major_brand": "isom"}},
      "streams": [{"codec_type": "video", "codec_name": "h264", "profile": "High", "pix_fmt": "yuv420p", "width": 1920,
                   "height": 1080, "r_frame_rate": "25/1", "field_order": "progressive", "bit_rate": "8000000"},
                  {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2}]},
     {"container", "codec", "pix_fmt", "bitrate", "audio"}),
    (variant(video__field_order="tt"), {"scan"}),                              # proche du format : désentrelacement
    (variant(video__r_frame_rate="30/1"), {"frame_rate"}),                     # cadence hors diffusion → 25 i/s
    (variant(audio__codec_name="pcm_s16le"), {"audio"}),                       # normalisation audio 24 bits
    (variant(audio__sample_rate="44100"), {"audio"}),
    (variant(video__width=1280, video__height=720), {"resolution"}),
    (variant(video__bit_rate="35000000"), {"bitrate"}),                        # XDCAM HD 35, pas HD422 50
    (variant(video__profile="Main"), {"codec"}),                               # MPEG-2 4:2:0 au lieu de 4:2:2
    (variant(tags__operational_pattern_ul="060e2b34.04010101.0d010201.10000000"), {"container"}),   # OP-Atom
], ids=["h264-mp4", "entrelace", "30ips", "audio-16bits", "audio-44k", "720p", "35mbits", "mpeg2-420", "op-atom"])
def test_non_conform_source_is_transcoded_with_reasons(env, probe, failed):
    Session, _ = env
    aid, calls, store = add_asset(Session), [], Store(path="/stockage/rush.mxf")
    make(env, store, calls, probe=lambda src, t: probe).process(str(aid), DerivativeKind.PIVOT)
    d = derivative(Session, aid)
    assert d.status is DerivativeStatus.READY and not d.uses_original and len(calls) == 1
    assert d.decision["outcome"] == "convert" and d.decision["summary"].startswith("conversion nécessaire : ")
    assert {c["key"] for c in d.decision["criteria"] if not c["ok"]} == failed
    assert "ce n'est pas un transcodage" in d.decision["copy"] and store.downloads == 1     # copie signalée, une seule
    vf = calls[0]["args"][calls[0]["args"].index("-vf") + 1]
    assert vf.startswith("bwdif=") == ("scan" in failed)                         # désentrelacement si entrelacé
    assert store.objects[f"derivatives/{aid}/pivot.mxf"][1] == "application/mxf"


def test_extension_is_never_trusted(env):
    """Un « .mxf » qui contient du H.264 n'est pas conforme ; un fichier sans extension XDCAM l'est."""
    p = PROFILES[DEFAULT_PROFILE]
    fake_mxf = variant(video__codec_name="h264", video__profile="High", video__pix_fmt="yuv420p")
    assert not p.conformance(fake_mxf).conform
    assert p.conformance(XDCAM_PROBE).conform                                    # le nom du fichier n'intervient pas


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg absent")
def test_real_interlaced_source_transcoded_then_conform(env, tmp_path):
    """Source entrelacée réelle (1080i) : conversion, puis le pivot produit est lui-même conforme."""
    src = tmp_path / "interlace.mov"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=duration=1:size=1920x1080:rate=25",
                    "-f", "lavfi", "-i", "sine=duration=1:sample_rate=48000", "-shortest", "-c:v", "mpeg2video",
                    "-flags", "+ilme+ildct", "-field_order", "tt", "-pix_fmt", "yuv422p", "-c:a", "pcm_s24le", str(src)], check=True, timeout=120)
    Session, queue = env
    aid, store = add_asset(Session, duration=1.0), Store(path=str(src))
    t = Transcoder(Session, store, queue, Profile(threads=2), timeout=60, probe=run_ffprobe, long_timeout=600, idle_timeout=60,
                   pivot_max_bytes=GB, pivot_min_free_bytes=0, free_bytes=lambda p: 1000 * GB)
    t.process(str(aid), DerivativeKind.PIVOT)
    d = derivative(Session, aid)
    assert d.status is DerivativeStatus.READY and d.decision["outcome"] == "convert", d.error
    assert "scan" in {c["key"] for c in d.decision["criteria"] if not c["ok"]}
    out = tmp_path / "pivot.mxf"
    out.write_bytes(store.objects[f"derivatives/{aid}/pivot.mxf"][0])
    assert PROFILES[DEFAULT_PROFILE].conformance(run_ffprobe(str(out), 30)).conform


# --- 3. Plus de 600 s : pas de durée fixe ---------------------------------------------------------------

def test_proxy_and_pivot_use_inactivity_not_ffmpeg_timeout(env):
    """FFMPEG_TIMEOUT_SECONDS (600) ne concerne que les vignettes : proxy et pivot reçoivent le plafond de sécurité
    (24 h) et le délai d'inactivité."""
    Session, queue = env
    aid, calls, store = add_asset(Session), [], Store(path="/stockage/rush.mxf")
    t = make(env, store, calls, probe=lambda src, t: variant(video__codec_name="h264"), timeout=600)
    t.process(str(aid), DerivativeKind.PIVOT)
    with Session() as s:
        s.add(Derivative(asset_id=aid, kind=DerivativeKind.PROXY, format="mp4", storage_key=f"derivatives/{aid}/proxy.mp4"))
        s.commit()

    def proxy_ffmpeg(args, timeout, on_progress=None, duration=None, idle_timeout=None, **kw):
        calls.append({"args": args, "timeout": timeout, "idle": idle_timeout})
        raise FFmpegError("arrêt du test après l'appel")
    t.ffmpeg = proxy_ffmpeg
    t.process(str(aid), DerivativeKind.PROXY)
    assert [(c["timeout"], c["idle"]) for c in calls] == [(86400, 300), (86400, 300)]


def test_watchdog_never_kills_a_progressing_job_and_stops_a_stalled_one():
    """Horloge simulée : 2 h de travail qui progresse (bien au-delà de 600 s) sans arrêt ; puis plus aucune
    progression pendant le délai d'inactivité → arrêt « idle » ; et le plafond de sécurité reste appliqué."""
    now = [0.0]
    killed = []
    dog = Watchdog(86400, 300, lambda: killed.append(now[0]), clock=lambda: now[0])
    for second in range(0, 7200, 10):
        now[0] = float(second)
        dog.feed(f"out_time_us={second * 1_000_000}")
        assert not dog.check()
    assert killed == [] and dog.reason is None
    now[0] += 299
    assert not dog.check()
    now[0] += 2
    assert dog.check() and dog.reason == "idle" and killed == [7491.0]
    assert "ne progresse plus depuis 300 s" in dog.message()
    capped = Watchdog(3600, 300, lambda: None, clock=lambda: now[0])
    now[0] += 3600
    capped.feed("frame=1")
    assert capped.check() and capped.reason == "max" and "FFMPEG_MAX_JOB_SECONDS" in capped.message()


class SlowBackend(FakeBackend):
    """Conteneur qui progresse régulièrement pendant `seconds`, ou qui se bloque (`stall`)."""

    def __init__(self, seconds=2.5, stall=False):
        super().__init__()
        self.seconds, self.stall = seconds, stall

    def stdout_lines(self, cid):
        if self.stall:
            self.block = threading.Event()
            yield "frame=1"
            self.block.wait(10)                        # FFmpeg figé : plus aucune progression
            return
        start = time.monotonic()
        n = 0
        while time.monotonic() - start < self.seconds:
            n += 1
            yield f"out_time_us={n * 100_000}"
            time.sleep(0.1)
        yield "progress=end"


def test_launcher_keeps_a_long_progressing_container_beyond_the_short_timeout(monkeypatch):
    monkeypatch.setenv("FFMPEG_TIMEOUT_SECONDS", "1")                        # ancienne limite courte
    backend = SlowBackend(seconds=2.5)
    launcher = Launcher(backend, Settings())
    launcher.tick = 0.1
    from mam.launcher.main import JobIn
    jid = uuid.uuid4()
    job = JobIn(job_id=jid, args=["-i", f"/work/{jid}/s", f"/work/{jid}/proxy.mp4"], timeout_s=86400, idle_timeout_s=1)
    cid = launcher.start(job)
    events = [json.loads(x) for x in launcher.stream(job, cid)]
    done = events[-1]
    assert done == {"event": "done", "exit_code": 0, "timed_out": False, "timeout_reason": None, "error": None}
    assert backend.killed == [] and backend.removed == [cid] and len(events) > 20  # avancement transmis tout du long


# --- 4. Erreur ou interruption : statut, logs, nettoyage, relance -----------------------------------------

def test_launcher_stalled_container_stopped_reported_and_removed():
    backend = SlowBackend(stall=True)
    launcher = Launcher(backend, Settings())
    launcher.tick = 0.1
    from mam.launcher.main import JobIn
    jid = uuid.uuid4()
    job = JobIn(job_id=jid, args=["-i", f"/work/{jid}/s", f"/work/{jid}/proxy.mp4"], timeout_s=86400, idle_timeout_s=1)
    cid = launcher.start(job)
    done = [json.loads(x) for x in launcher.stream(job, cid)][-1]
    assert done["timed_out"] is True and done["timeout_reason"] == "idle" and "ne progresse plus depuis 1 s" in done["error"]
    assert backend.killed == [cid] and backend.removed == [cid] and backend.containers == {} and launcher.active == {}


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg absent")
def test_real_ffmpeg_without_progress_stopped_by_inactivity(tmp_path):
    """Vrai FFmpeg bloqué (entrée qui n'arrive jamais : tube nommé sans écrivain) : arrêté par l'inactivité, bien
    avant le plafond, avec un message explicite."""
    fifo = tmp_path / "entree"
    os.mkfifo(fifo)
    started = time.monotonic()
    with pytest.raises(FFmpegTimeout, match="ne progresse plus depuis 2 s"):
        run_ffmpeg(["-f", "mpegts", "-i", str(fifo), "-c", "copy", str(tmp_path / "out.ts")], timeout=86400, idle_timeout=2)
    assert time.monotonic() - started < 15


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg absent")
def test_real_ffmpeg_long_job_with_progress_completes(tmp_path):
    """Vrai FFmpeg cadencé en temps réel (-re) : 5 s de travail, plus du double du délai d'inactivité (2 s), sans
    arrêt tant qu'il progresse. Encodeur sans file d'attente d'images (MPEG-4) : la progression est continue ; avec
    x264, ~40 images de retard initial — d'où un délai d'inactivité par défaut large (300 s)."""
    out = tmp_path / "proxy.mp4"
    seen = []
    run_ffmpeg(["-re", "-f", "lavfi", "-i", "testsrc=duration=5:size=160x120:rate=10", "-c:v", "mpeg4", str(out)],
               timeout=86400, idle_timeout=2, on_progress=seen.append, duration=5)
    assert out.stat().st_size > 0 and seen and max(seen) > 0.8


@pytest.fixture
def api(ctx):
    client, storage, Session, queue = ctx
    set_pivot(Session, DEFAULT_PROFILE)
    with Session() as s:
        s.add(User(email="admin@example.org", password_hash=hash_password("mot de passe solide"), is_active=True, is_admin=True))
        folder = default_folder(s)
        s.commit()
        fid = folder.id
    r = client.post("/auth/login", json={"email": "admin@example.org", "password": "mot de passe solide"})
    return client, Session, queue, fid, {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_failed_or_stalled_jobs_keep_status_and_logs_and_can_be_retried(api):
    client, Session, queue, fid, h = api
    aid = add_asset(Session, folder_id=fid)
    with Session() as s:
        s.add(Derivative(asset_id=aid, kind=DerivativeKind.PROXY, format="mp4", storage_key=f"derivatives/{aid}/proxy.mp4"))
        s.commit()

    def stalled(args, timeout, on_progress=None, duration=None, idle_timeout=None, **kw):
        raise FFmpegTimeout("FFmpeg ne progresse plus depuis 300 s : job arrêté (relance possible)")
    t = Transcoder(Session, Store(path="/x"), queue, Profile(threads=1), ffmpeg=stalled, probe=lambda p, t: XDCAM_PROBE)
    queue.enqueue("derive", "proxy", str(aid))
    for _ in range(queue.max_retries):                          # tentatives limitées, puis échec définitif
        t.handle(queue.reserve("derive", 0.1))
    d = derivative(Session, aid, DerivativeKind.PROXY)
    assert d.status is DerivativeStatus.FAILED and "ne progresse plus depuis 300 s" in d.error and d.attempts >= 2
    job = next(j for j in client.get("/jobs", headers=h).json()["items"] if j["id"] == str(d.id))
    assert job["status"] == "failed" and job["can_retry"] is True and "ne progresse plus" in job["error"]
    r = client.post(f"/jobs/{d.id}/retry", headers=h)                       # relance depuis l'interface (API)
    assert r.status_code == 202 and r.json()["status"] == "pending" and r.json()["error"] is None
    assert queue.stats("derive")["pending"] == 1

    # FFmpeg en erreur sur le pivot : échec immédiat, message de FFmpeg conservé, décision conservée
    def broken(args, timeout, on_progress=None, duration=None, idle_timeout=None, **kw):
        raise FFmpegError("Invalid data found when processing input")
    t2 = Transcoder(Session, Store(path="/x"), queue, Profile(threads=1), ffmpeg=broken, long_timeout=86400,
                    probe=lambda p, t: variant(video__codec_name="h264"), pivot_min_free_bytes=0, free_bytes=lambda p: 1000 * GB)
    t2.process(str(aid), DerivativeKind.PIVOT)
    p = derivative(Session, aid)
    assert p.status is DerivativeStatus.FAILED and "Invalid data" in p.error and p.decision["outcome"] == "convert"
    pj = next(j for j in client.get("/jobs", headers=h).json()["items"] if j["id"] == str(p.id))
    assert pj["decision"]["summary"].startswith("conversion nécessaire") and pj["can_retry"] is True
    assert client.post(f"/jobs/{p.id}/retry", headers=h).status_code == 202
