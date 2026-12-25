"""Ingest MXL (mémoire partagée) : découverte des flux d'un domaine (sans SDK), validation, commande GStreamer → FFmpeg
sans shell, détection des capacités (SDK absent : indisponible, rien de simulé), enregistrement avec source locale et
fin sur flux arrêté, API (découverte, protocoles, sources, vérification)."""
import fcntl
import json
import os
import subprocess
import uuid

import pytest
from sqlalchemy import select

from mam.config import get_settings
from mam.ingest import CAPABILITIES_KEY, HEARTBEAT_KEY, mxl
from mam.ingest.connectors import ConfigError, get_connector
from mam.ingest.recorder import Recorder, SourceWorker
from mam.models import IngestRecording, IngestSource
from mam.permissions import create_folder

VIDEO, AUDIO, OTHER = (str(uuid.uuid4()) for _ in range(3))


def make_flow(domain, flow_id, definition, *, data=True):
    d = domain / f"{flow_id}.mxl-flow"
    d.mkdir(parents=True)
    (d / "flow_def.json").write_text(definition if isinstance(definition, str) else json.dumps(definition))
    if data:
        (d / "data").write_bytes(b"\0" * 64)
    return d


@pytest.fixture
def domain(tmp_path, monkeypatch):
    dom = tmp_path / "mxl"
    dom.mkdir()
    make_flow(dom, VIDEO, {"id": VIDEO, "label": "Caméra 1", "format": "urn:x-nmos:format:video", "media_type": "video/v210",
                           "grain_rate": {"numerator": 50, "denominator": 1}, "frame_width": 1920, "frame_height": 1080})
    make_flow(dom, AUDIO, {"id": AUDIO, "label": "Son plateau", "format": "urn:x-nmos:format:audio", "media_type": "audio/float32",
                           "sample_rate": {"numerator": 48000}, "channel_count": 8})
    make_flow(dom, OTHER, "{pas du json")
    (dom / "pas-un-uuid.mxl-flow").mkdir()
    (dom / "autre-fichier").write_text("x")
    monkeypatch.setenv("MXL_DOMAINS", str(dom))
    return dom


@pytest.fixture
def writer(domain):
    """Écrivain actif sur le flux vidéo : verrou partagé sur `data`, comme le SDK."""
    fd = os.open(domain / f"{VIDEO}.mxl-flow" / "data", os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_SH)
    yield
    os.close(fd)


# --- Découverte -----------------------------------------------------------------------------------------------

def test_discover_reads_nmos_definitions_and_activity(domain, writer):
    out = mxl.discover(str(domain))
    assert out["readable"] and out["error"] is None
    flows = {f["id"]: f for f in out["flows"]}
    assert set(flows) == {VIDEO, AUDIO, OTHER}                               # dossiers non-UUID et fichiers ignorés
    v, a, o = flows[VIDEO], flows[AUDIO], flows[OTHER]
    assert (v["kind"], v["label"], v["width"], v["height"], v["rate"], v["active"]) == ("video", "Caméra 1", 1920, 1080, "50", True)
    assert (a["kind"], a["rate"], a["channels"], a["active"]) == ("audio", "48000 Hz", 8, False)
    assert o["kind"] == "other" and "illisible" in o["error"]
    assert out["flows"][0]["id"] == VIDEO                                     # flux actifs d'abord
    assert not mxl.flow_active(str(domain), AUDIO)                            # aucun verrou gardé par la vérification


def test_discover_missing_domain(tmp_path):
    out = mxl.discover(str(tmp_path / "absent"))
    assert not out["readable"] and "absent" in out["error"] and out["flows"] == []


# --- Validation et commande -----------------------------------------------------------------------------------

def test_validation(domain, monkeypatch):
    c = get_connector("mxl")
    cfg = c.validate({"video_flow_id": VIDEO.upper(), "audio_flow_id": AUDIO}, current=None, has_secret=False, ports_in_use=set())
    assert cfg.listen_port is None and cfg.config == {"domain": str(domain), "video_flow_id": VIDEO, "audio_flow_id": AUDIO}
    for data, field in (({"video_flow_id": "x"}, "video_flow_id"), ({}, "video_flow_id"),
                        ({"video_flow_id": VIDEO, "audio_flow_id": VIDEO}, "audio_flow_id"),
                        ({"video_flow_id": VIDEO, "domain": "/etc"}, "domain"),
                        ({"video_flow_id": VIDEO, "domain": f"{domain} ! filesink location=/x"}, "domain")):
        with pytest.raises(ConfigError) as e:
            c.validate(data, current=None, has_secret=False, ports_in_use=set())
        assert e.value.field == field, data
    monkeypatch.setenv("MXL_DOMAINS", "")
    with pytest.raises(ConfigError, match="MXL non configuré"):
        c.validate({"video_flow_id": VIDEO}, current=None, has_secret=False, ports_in_use=set())


def test_capture_command_without_shell(domain):
    c = get_connector("mxl")
    cfg = {"domain": str(domain), "video_flow_id": VIDEO, "audio_flow_id": AUDIO}
    spec = c.capture_args(None, cfg, None, "/w/out.ts", 3600, None)
    assert spec.args[spec.args.index("-i") + 1] == "pipe:0" and spec.args[spec.args.index("-c") + 1] == "copy"
    assert spec.args[-1] == "/w/out.ts" and spec.stall_seconds == get_settings().mxl_stall_seconds
    f = spec.feeder
    assert f[0] == "gst-launch-1.0" and "-e" in f                               # fin de flux propre (SIGINT)
    assert f"video-flow-id={VIDEO}" in f and f"audio-flow-id={AUDIO}" in f and f"domain={domain}" in f
    assert "x264enc" in f and "avenc_aac" in f and "mpegtsmux" in f and "fd=1" in f
    assert all(" " not in a for a in f)                                         # gst-launch découpe sur les espaces
    no_audio = c.capture_args(None, {**cfg, "audio_flow_id": None}, None, "/w/o.ts", 60, 10 ** 9)
    assert "avenc_aac" not in no_audio.feeder and no_audio.args[no_audio.args.index("-fs") + 1] == str(10 ** 9)


def test_capabilities(domain, monkeypatch, tmp_path):
    monkeypatch.setenv("MXL_DOMAINS", "")
    assert mxl.capabilities()["reason"].startswith("MXL non configuré")
    monkeypatch.setenv("MXL_DOMAINS", str(domain))
    monkeypatch.setenv("MXL_GST_INSPECT", "gst-inspect-absent")
    assert "GStreamer absent" in mxl.capabilities()["reason"]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("gst-inspect-1.0", "gst-launch-1.0"):
        (bin_dir / name).write_text("#!/bin/sh\nexit 0\n")
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("MXL_GST_INSPECT", "gst-inspect-1.0")
    no_sdk = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1 if cmd[-1] == "mxlsrc" else 0)  # noqa: E731
    caps = mxl.capabilities(run=no_sdk)
    assert not caps["available"] and caps["missing"] == ["mxlsrc"] and "SDK MXL" in caps["reason"]
    ok = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0)  # noqa: E731
    assert mxl.capabilities(run=ok) == {"available": True, "reason": None, "missing": []}


# --- Enregistrement -------------------------------------------------------------------------------------------

class FeederProcess:
    """Simule FFmpeg alimenté par GStreamer : quelques blocs puis plus rien (écrivain arrêté) jusqu'à l'arrêt."""

    def __init__(self, args, feeder=None):
        self.args, self.feeder, self.output = args, feeder, args[-1]
        self.stopped = __import__("threading").Event()
        self.done = False

    def stdout_lines(self):
        with open(self.output, "wb") as fh:
            for i in range(2):
                fh.write(b"x" * 1000)
                fh.flush()
                yield f"total_size={(i + 1) * 1000}\n"
                yield f"out_time_us={(i + 1) * 1_000_000}\n"
                yield "progress=continue\n"
        self.stopped.wait(30)                       # plus rien ne sort : l'écrivain MXL s'est arrêté
        yield "progress=end\n"

    def stderr_lines(self):
        return iter(())

    def feeder_stderr_lines(self):
        yield "ERROR: from element /GstPipeline:pipeline0/GstMxlSrc:mxlsrc0: flow not found"

    def wait(self):
        self.done = True
        return 0

    def terminate(self):
        self.stopped.set()


@pytest.fixture
def mxl_env(ctx, file_sessions, tmp_path, monkeypatch, domain):
    monkeypatch.setenv("INGEST_WORK_ROOT", str(tmp_path / "work"))
    monkeypatch.setenv("INGEST_MIN_FREE_BYTES", "1000")
    monkeypatch.setenv("MXL_STALL_SECONDS", "2")
    _, storage, _, queue = ctx
    Session = file_sessions
    with Session() as s:
        folder = create_folder(s, "Direct", None)
        source = IngestSource(name="Régie MXL", protocol="mxl", folder_id=folder.id, enabled=True, listen_port=None,
                              config={"domain": str(domain), "video_flow_id": VIDEO, "audio_flow_id": AUDIO},
                              max_duration_seconds=3600)
        s.add(source)
        s.commit()
        sid = source.id
    procs = []

    def factory(args, feeder=None):
        p = FeederProcess(args, feeder)
        procs.append(p)
        return p
    rec = Recorder(Session, storage, queue, get_settings(), process_factory=factory, free_bytes=lambda: 10 ** 12)
    return rec, Session, sid, procs


def test_unavailable_sdk_reported_and_nothing_started(mxl_env, monkeypatch):
    rec, Session, sid, procs = mxl_env
    monkeypatch.setattr(mxl.MxlConnector, "availability", lambda self: (False, "SDK MXL (greffon GStreamer mxlsrc) absent : mxlsrc"))
    with Session() as s:
        w = SourceWorker(rec, s.get(IngestSource, sid))
    assert w.listen_once() == 60.0 and procs == []
    with Session() as s:
        src = s.get(IngestSource, sid)
        assert src.state == "error" and "indisponible" in src.state_message and "mxlsrc" in src.state_message


def test_recording_with_local_source_ends_when_flow_stalls(mxl_env, monkeypatch):
    rec, Session, sid, procs = mxl_env
    monkeypatch.setattr(mxl.MxlConnector, "availability", lambda self: (True, None))
    with Session() as s:
        w = SourceWorker(rec, s.get(IngestSource, sid))
    assert w.listen_once() == 0
    [p] = procs
    assert p.feeder and p.feeder[0] == "gst-launch-1.0" and p.args[p.args.index("-i") + 1] == "pipe:0"
    with Session() as s:
        [r] = s.scalars(select(IngestRecording))
        assert r.protocol == "mxl" and r.end_reason == "sender_closed" and r.bytes_received == 2000 and r.status == "finalizing"
    assert rec.capabilities()["mxl"]["available"] is True                     # publiées avec le battement de cœur


# --- API ------------------------------------------------------------------------------------------------------

def _admin(ctx):
    from mam.auth import hash_password
    from mam.models import User
    client, _, Session, _ = ctx
    with Session() as s:
        s.add(User(username="chef", password_hash=hash_password("mot de passe solide 26"), is_admin=True, is_active=True))
        s.add(User(username="lecteur", password_hash=hash_password("mot de passe solide 26"), is_active=True))
        s.commit()
    tok = lambda u: client.post("/auth/login", json={"username": u, "password": "mot de passe solide 26"}).json()["access_token"]  # noqa: E731
    return client, {"Authorization": f"Bearer {tok('chef')}"}, {"Authorization": f"Bearer {tok('lecteur')}"}


def test_api_discovery_protocols_and_source(ctx, domain, writer):
    client, admin, reader = _admin(ctx)
    _, _, Session, queue = ctx
    r = client.get("/ingest/mxl/flows", headers=admin)
    assert r.status_code == 200 and r.json()["configured"] is True
    [d] = r.json()["domains"]
    assert d["readable"] and {f["id"] for f in d["flows"] if f["active"]} == {VIDEO}
    assert client.get("/ingest/mxl/flows", headers=reader).status_code == 403        # administrateurs seulement
    # Service d'ingest en ligne, SDK absent : le protocole est signalé indisponible, avec la raison.
    queue.r.set(HEARTBEAT_KEY, str(__import__("time").time()))
    queue.r.set(CAPABILITIES_KEY, json.dumps({"mxl": {"available": False, "reason": "SDK MXL absent"}, "srt": {"available": True}}))
    protos = {p["protocol"]: p for p in client.get("/ingest/protocols", headers=reader).json()}
    assert protos["srt"]["network"] is True and protos["srt"]["available"] is True
    assert protos["mxl"]["network"] is False and protos["mxl"]["available"] is False and protos["mxl"]["unavailable_reason"] == "SDK MXL absent"
    with Session() as s:
        folder = create_folder(s, "Direct", None)
        s.commit()
        fid = str(folder.id)
    body = {"name": "Régie MXL", "protocol": "mxl", "folder_id": fid, "config": {"video_flow_id": VIDEO, "audio_flow_id": AUDIO}}
    t = client.post("/ingest/sources/test", headers=admin, json={k: v for k, v in body.items() if k != "name"}).json()
    checks = {c["key"]: c for c in t["checks"]}
    assert checks["mxl_video"]["status"] == "ok" and "Caméra 1" in checks["mxl_video"]["message"]
    assert checks["mxl_audio"]["status"] == "warning"                               # aucun écrivain actif
    assert checks["mxl_capture"]["status"] == "error" and not t["ok"]
    created = client.post("/ingest/sources", headers=admin, json=body)
    assert created.status_code == 201, created.text
    src = created.json()
    assert src["protocol"] == "mxl" and src["listen_port"] is None and src["address"] is None
    assert src["config"]["video_flow_id"] == VIDEO
    bad = client.post("/ingest/sources", headers=admin, json={**body, "name": "x", "config": {"video_flow_id": "nope"}})
    assert bad.status_code == 422


def test_api_mxl_not_configured(ctx, monkeypatch):
    monkeypatch.setenv("MXL_DOMAINS", "")
    client, admin, reader = _admin(ctx)
    assert client.get("/ingest/mxl/flows", headers=admin).json() == {"configured": False, "capture": None, "domains": []}
    mxl_proto = next(p for p in client.get("/ingest/protocols", headers=reader).json() if p["protocol"] == "mxl")
    assert mxl_proto["available"] is False and "MXL_DOMAINS" in mxl_proto["unavailable_reason"]


# --- Intégration réelle : SDK MXL, GStreamer, FFmpeg, service d'enregistrement ----------------------------------

MXL_IMAGE = os.environ.get("MAM_MXL_IMAGE", "mam-ingest-mxl")


def _mxl_image_ok() -> bool:
    import shutil as _sh
    if not (_sh.which("docker") and _sh.which("ffmpeg") and os.path.isdir("/dev/shm")):
        return False
    return subprocess.run(["docker", "image", "inspect", MXL_IMAGE], capture_output=True).returncode == 0


@pytest.mark.skipif(not _mxl_image_ok(), reason=f"image MXL {MXL_IMAGE} absente (MAM_MXL_IMAGE), ou Docker / FFmpeg absents")
def test_real_mxl_flows_recorded_then_published(ctx, tmp_path, monkeypatch):
    """Écrivain réel (mxlsink : 1080p25 v210 + audio float32) → découverte → service d'enregistrement réel (GStreamer
    mxlsrc dans un conteneur, domaine en lecture seule, FFmpeg) → arrêt de l'écrivain détecté → média H.264/AAC."""
    import shutil as _sh
    import tempfile
    import time
    dom = tempfile.mkdtemp(prefix="mam-mxl-test-", dir="/dev/shm")
    os.chmod(dom, 0o777)
    tag = uuid.uuid4().hex[:6]
    writer_name, reader_name = f"mam-mxl-w-{tag}", f"mam-mxl-r-{tag}"
    monkeypatch.setenv("MXL_DOMAINS", "/mxl")
    monkeypatch.setenv("MXL_STALL_SECONDS", "4")
    monkeypatch.setenv("INGEST_WORK_ROOT", str(tmp_path / "work"))
    monkeypatch.setenv("INGEST_MIN_FREE_BYTES", "1000")
    _, storage, Session, queue = ctx
    try:
        subprocess.run(["docker", "run", "-d", "--name", writer_name, "-v", f"{dom}:/mxl", MXL_IMAGE, "gst-launch-1.0", "-e",
                        "videotestsrc", "is-live=true", "pattern=smpte", "!",
                        "video/x-raw,format=v210,width=1920,height=1080,framerate=25/1", "!",
                        "mxlsink", f"flow-id={VIDEO}", "domain=/mxl", "label=Camera", "audiotestsrc", "is-live=true", "!",
                        "audio/x-raw,format=F32LE,layout=interleaved,rate=48000,channels=2", "!",
                        "mxlsink", f"flow-id={AUDIO}", "domain=/mxl", "label=Son"], check=True, capture_output=True)
        deadline = time.time() + 30
        while time.time() < deadline and sum(f["active"] for f in mxl.discover(dom)["flows"]) < 2:
            time.sleep(0.5)
        flows = {f["id"]: f for f in mxl.discover(dom)["flows"]}
        assert flows[VIDEO]["active"] and flows[VIDEO]["width"] == 1920 and flows[AUDIO]["kind"] == "audio"

        with Session() as s:
            folder = create_folder(s, "Direct", None)
            src = IngestSource(name="Régie MXL", protocol="mxl", folder_id=folder.id, enabled=True, listen_port=None,
                               config={"domain": "/mxl", "video_flow_id": VIDEO, "audio_flow_id": AUDIO}, max_duration_seconds=60)
            s.add(src)
            s.commit()
            sid = src.id
        from mam.ingest.recorder import Process

        def factory(args, feeder=None):      # GStreamer dans le conteneur MXL ; FFmpeg et le service, ici
            wrapped = ["docker", "run", "--rm", "-i", "--name", reader_name, "-v", f"{dom}:/mxl:ro", MXL_IMAGE, *feeder]
            return Process(args, feeder=wrapped)
        monkeypatch.setattr(mxl.MxlConnector, "availability", lambda self: (True, None))   # SDK dans le conteneur
        rec = Recorder(Session, storage, queue, get_settings(), process_factory=factory, free_bytes=lambda: 10 ** 12,
                       require_mount=False)
        with Session() as s:
            w = SourceWorker(rec, s.get(IngestSource, sid))
        import threading
        stopper = threading.Timer(8, lambda: subprocess.run(["docker", "stop", "-t", "2", writer_name], capture_output=True))
        stopper.start()
        t0 = time.time()
        assert w.listen_once() == 0
        elapsed = time.time() - t0
        assert elapsed < 40, f"fin non détectée ({elapsed:.0f} s)"                 # écrivain arrêté → fin (veille)
        with Session() as s:
            [r] = s.scalars(select(IngestRecording))
            assert r.end_reason == "sender_closed" and r.bytes_received > 100_000 and 5 <= r.duration_seconds <= 15, (r.end_reason, r.duration_seconds)
            path = r.local_path
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width,height,channels",
                                "-of", "json", path], capture_output=True, text=True, check=True)
        streams = json.loads(probe.stdout)["streams"]
        assert {s_["codec_name"] for s_ in streams} == {"h264", "aac"}
        assert any(s_.get("width") == 1920 for s_ in streams)
        assert rec.finalize_pending() == 1
        with Session() as s:
            [r] = s.scalars(select(IngestRecording))
            assert r.status == "completed" and r.asset_id is not None
    finally:
        subprocess.run(["docker", "rm", "-f", writer_name, reader_name], capture_output=True)
        subprocess.run(["docker", "run", "--rm", "-v", f"{dom}:/mxl", MXL_IMAGE, "sh", "-c", "rm -rf /mxl/*"], capture_output=True)
        _sh.rmtree(dom, ignore_errors=True)
