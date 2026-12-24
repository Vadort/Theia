"""Encodage NVIDIA (NVENC) des proxys, avec retour au mode actuel :
1. GPU NVIDIA accessible et NVENC fonctionnel : proxy encodé par NVENC, mêmes paramètres de sortie ;
2. absence de GPU NVIDIA : mode actuel (libx264), raison visible ;
3. GPU présent mais NVENC indisponible ou inaccessible (bibliothèque, conteneur, CUDA) : mode actuel ;
4. échec de NVENC (au démarrage ou en cours) : erreur consignée, bascule vers le mode actuel, fichier final vérifié.
Les tests « réels » utilisent la carte NVIDIA de la machine (ignorés sans NVENC réellement fonctionnel)."""
import json
import os
import shutil
import subprocess
import uuid

import fakeredis
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from mam.db import Base
from mam.indexer.probe import run_ffprobe
from mam.launcher.main import JobIn, Launcher, Settings
from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus
from mam.queue import TaskQueue
from mam.transcoder.ffmpeg import FFmpegError, Profile, proxy_args, run_ffmpeg, web_playback_problem
from mam.transcoder.nvenc import CPU_LABEL, NVENC_LABEL, NvencDetector, NvencStatus, detect_local, video_encoder_args
from mam.transcoder.worker import Transcoder
from test_launcher import FakeBackend
from web_mp4 import WEB_MP4

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
REAL_NVENC = HAS_FFMPEG and detect_local().available
real_gpu = pytest.mark.skipif(not REAL_NVENC, reason="pas de GPU NVIDIA avec NVENC fonctionnel sur cette machine")


# --- Outils --------------------------------------------------------------------------------------------

def run_result(code=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def fake_run(encoders=True, test_code=0, test_stderr=""):
    def run(cmd, **kw):
        if "-encoders" in cmd:
            return run_result(stdout=" V....D h264_nvenc  NVIDIA NVENC H.264 encoder\n" if encoders else " V..... libx264\n")
        return run_result(test_code, stderr=test_stderr)
    return run


GPU_NODES = lambda: ["/dev/nvidiactl", "/dev/nvidia0", "/dev/nvidia-uvm"]  # noqa: E731


def status(available, reason="test"):
    return NvencDetector(lambda: NvencStatus(available, reason, 0.0), ttl=300, clock=lambda: 1.0)


@pytest.fixture
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    return Session, TaskQueue(fakeredis.FakeRedis(decode_responses=True), 3, 60, 3600)


class Store:
    def __init__(self, data=b"src"):
        self.data, self.objects = data, {}

    def download(self, key, f):
        f.write(self.data)

    def put(self, key, f, ct):
        self.objects[key] = (f.read(), ct)


def add_asset(Session, duration=None):
    aid = uuid.uuid4()
    with Session() as s:
        s.add(Asset(id=aid, title="t", filename="f.mp4", mime_type="video/mp4", size_bytes=10, storage_key=f"originals/{aid}",
                    status=AssetStatus.INDEXED, duration_seconds=duration, media_metadata={"detected_kind": "video"}))
        s.commit()
    return aid


def proxy(Session, aid):
    with Session() as s:
        return s.scalar(select(Derivative).where(Derivative.asset_id == aid, Derivative.kind == DerivativeKind.PROXY))


def web_probe(path, timeout):
    return {"format": {"format_name": "mov,mp4"}, "streams": [
        {"codec_type": "video", "codec_name": "h264", "profile": "High", "pix_fmt": "yuv420p", "width": 640, "height": 360},
        {"codec_type": "audio", "codec_name": "aac"}]}


def recording_ffmpeg(calls, fail_gpu=None):
    def ffmpeg(args, timeout, on_progress=None, duration=None, idle_timeout=None, gpu=False, **kw):
        calls.append({"args": args, "gpu": gpu})
        if gpu and fail_gpu:
            with open(args[-1], "wb") as f:
                f.write(b"partiel")                                  # sortie partielle laissée par NVENC
            raise fail_gpu
        with open(args[-1], "wb") as f:
            f.write(WEB_MP4)
    return ffmpeg


def encoder_of(args):
    return args[args.index("-c:v") + 1]


# --- Paramètres de sortie conservés ---------------------------------------------------------------------

def test_nvenc_keeps_every_output_parameter_except_the_video_encoder():
    p = Profile()
    cpu, gpu = proxy_args("s", "d", p), proxy_args("s", "d", p, nvenc=True)
    common = lambda a: [x for x in a if x not in video_encoder_args(p.proxy_video_codec, p.proxy_crf, p.proxy_preset, False)  # noqa: E731
                        + video_encoder_args(p.proxy_video_codec, p.proxy_crf, p.proxy_preset, True)]
    assert common(cpu) == common(gpu)                                # filtres, audio, conteneur, limites identiques
    assert encoder_of(cpu) == "libx264" and encoder_of(gpu) == "h264_nvenc"
    for flag, value in (("-profile:v", "high"), ("-pix_fmt", "yuv420p")):
        assert gpu[gpu.index(flag) + 1] == value == cpu[cpu.index(flag) + 1]
    assert gpu[gpu.index("-cq") + 1] == str(p.proxy_crf) and gpu[gpu.index("-b:v") + 1] == "0"   # même qualité visée
    assert gpu[gpu.index("-preset") + 1] == "p1"                       # ultrafast → p1


# --- 1. GPU NVIDIA accessible et NVENC fonctionnel ---------------------------------------------------------

def test_detection_requires_encoder_devices_and_a_real_test_encode():
    s = detect_local(run=fake_run(), devices=GPU_NODES)
    assert s.available and "réussi" in s.reason


def test_proxy_encoded_with_nvenc_when_available(env):
    Session, queue = env
    aid, calls = add_asset(Session), []
    t = Transcoder(Session, Store(), queue, Profile(), ffmpeg=recording_ffmpeg(calls), probe=web_probe, nvenc=status(True))
    t.process(str(aid), DerivativeKind.PROXY)
    d = proxy(Session, aid)
    assert d.status is DerivativeStatus.READY and len(calls) == 1
    assert encoder_of(calls[0]["args"]) == "h264_nvenc" and calls[0]["gpu"] is True
    assert d.encoder == {"mode": "nvenc", "label": NVENC_LABEL, "reason": "test"}


def test_launcher_checks_nvenc_in_a_real_gpu_container_and_gives_the_gpu_to_jobs(monkeypatch):
    monkeypatch.setenv("FFMPEG_MAX_CONTAINERS", "2")
    backend = FakeBackend()
    launcher = Launcher(backend, Settings())
    st = launcher.nvenc_status()
    assert st == {"available": True, "reason": "encodage d'essai NVENC réussi dans un conteneur de job"}
    test_spec, warm = backend.specs                                       # essai, puis préparation des filtres CUDA
    assert "scale_cuda" in " ".join(warm["command"])
    assert test_spec["host_config"]["device_requests"][0]["capabilities"] == [["gpu", "video", "compute", "utility"]]
    assert test_spec["environment"]["NVIDIA_DRIVER_CAPABILITIES"] == "video,compute,utility"
    assert "h264_nvenc" in test_spec["command"] and test_spec["host_config"]["mounts"] == []
    assert test_spec["host_config"]["network_mode"] == "none" and test_spec["host_config"]["read_only"] is True
    assert backend.containers == {}                                       # conteneur d'essai supprimé
    n = len(backend.specs)
    assert launcher.nvenc_status() == st and len(backend.specs) == n    # résultat en cache
    jid = uuid.uuid4()
    gpu_job = JobIn(job_id=jid, args=["-i", f"/work/{jid}/s", f"/work/{jid}/p.mp4"], timeout_s=60, gpu=True)
    launcher.start(gpu_job)
    assert backend.specs[-1]["host_config"]["device_requests"] and backend.specs[-1]["host_config"]["nano_cpus"] == int(2e9)
    plain = JobIn(job_id=uuid.uuid4(), args=["-version"], timeout_s=60)
    assert "device_requests" not in launcher.spec(plain, ["-version"])["host_config"]


@real_gpu
def test_real_nvenc_proxy_has_the_same_output_parameters_as_the_current_mode(env, tmp_path):
    src = tmp_path / "source.mov"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=duration=3:size=1920x1080:rate=25",
                    "-f", "lavfi", "-i", "sine=duration=3:sample_rate=44100", "-shortest", "-c:v", "mpeg2video",
                    "-pix_fmt", "yuv422p", "-c:a", "pcm_s16le", str(src)], check=True, timeout=120)
    outs = {}
    for mode, det in (("nvenc", NvencDetector(detect_local)), ("cpu", status(False, "comparaison"))):
        Session, queue = env
        aid, store = add_asset(Session, duration=3.0), Store(src.read_bytes())
        Transcoder(Session, store, queue, Profile(), timeout=120, probe=run_ffprobe, nvenc=det).process(str(aid), DerivativeKind.PROXY)
        d = proxy(Session, aid)
        assert d.status is DerivativeStatus.READY and d.encoder["mode"] == mode, (d.error, d.encoder)
        out = tmp_path / f"{mode}.mp4"
        out.write_bytes(store.objects[f"derivatives/{aid}/proxy.mp4"][0])
        info = run_ffprobe(str(out), 30)
        assert web_playback_problem(info, str(out)) is None
        v = next(x for x in info["streams"] if x["codec_type"] == "video")
        a = next(x for x in info["streams"] if x["codec_type"] == "audio")
        outs[mode] = {"codec": v["codec_name"], "profile": v["profile"], "pix": v["pix_fmt"], "size": (v["width"], v["height"]),
                      "rate": v["r_frame_rate"], "audio": (a["codec_name"], a["sample_rate"], a["channels"]),
                      "duration": round(float(info["format"]["duration"]))}
    assert outs["nvenc"] == outs["cpu"] == {**outs["cpu"], "codec": "h264", "profile": "High", "pix": "yuv420p",
                                            "size": (1024, 576), "rate": "25/1", "audio": ("aac", "48000", 2)}


# --- 2. Absence de GPU NVIDIA ---------------------------------------------------------------------------

def test_no_nvidia_gpu_means_current_mode():
    assert detect_local(run=fake_run(), devices=lambda: []).reason == "aucun GPU NVIDIA accessible (périphériques /dev/nvidia* absents)"
    assert detect_local(run=fake_run(encoders=False), devices=GPU_NODES).reason == "FFmpeg compilé sans l'encodeur h264_nvenc"
    assert NvencDetector(lambda: NvencStatus(True, "x"), mode="off").status().reason == "NVENC désactivé (FFMPEG_NVENC=off)"


def test_proxy_in_current_mode_without_gpu(env):
    Session, queue = env
    aid, calls = add_asset(Session), []
    t = Transcoder(Session, Store(), queue, Profile(), ffmpeg=recording_ffmpeg(calls), probe=web_probe,
                   nvenc=status(False, "aucun GPU NVIDIA accessible (périphériques /dev/nvidia* absents)"))
    t.process(str(aid), DerivativeKind.PROXY)
    d = proxy(Session, aid)
    assert d.status is DerivativeStatus.READY and [encoder_of(c["args"]) for c in calls] == ["libx264"] and not calls[0]["gpu"]
    assert d.encoder["mode"] == "cpu" and d.encoder["label"] == CPU_LABEL and "absents" in d.encoder["reason"]


def test_launcher_without_nvidia_runtime(monkeypatch):
    backend = FakeBackend()

    def no_runtime(name, spec):
        if "device_requests" in spec["host_config"]:
            raise RuntimeError('500 Server Error: could not select device driver "nvidia" with capabilities: [[gpu video compute utility]]')
        return FakeBackend.run(backend, name, spec)
    backend.run = no_runtime
    launcher = Launcher(backend, Settings())
    st = launcher.nvenc_status()
    assert st["available"] is False and "runtime NVIDIA" in st["reason"]
    jid = uuid.uuid4()
    with pytest.raises(Exception) as e:
        launcher.start(JobIn(job_id=jid, args=["-i", f"/work/{jid}/s", f"/work/{jid}/p.mp4"], timeout_s=60, gpu=True))
    assert getattr(e.value, "status_code", None) == 409
    monkeypatch.setenv("FFMPEG_NVENC", "off")
    assert Launcher(FakeBackend(), Settings()).nvenc_status()["reason"] == "NVENC désactivé (FFMPEG_NVENC=off)"


def test_pivot_codecs_stay_in_current_mode_with_reason(env):
    from test_pivot import Store as PivotStore, XDCAM_PROBE, set_pivot  # noqa: F401
    from mam.pivot import DEFAULT_PROFILE
    Session, queue = env
    set_pivot(Session, DEFAULT_PROFILE)                   # aucun format pivot par défaut : MXF choisi
    aid, calls = add_asset(Session, duration=2.0), []
    h264 = json.loads(json.dumps(XDCAM_PROBE))
    h264["streams"][0]["codec_name"] = "h264"
    t = Transcoder(Session, PivotStore(), queue, Profile(), ffmpeg=recording_ffmpeg(calls), probe=lambda p, t: h264,
                   nvenc=status(True), pivot_min_free_bytes=0, free_bytes=lambda p: 10 ** 12)
    t.process(str(aid), DerivativeKind.PIVOT)
    with Session() as s:
        d = s.scalar(select(Derivative).where(Derivative.kind == DerivativeKind.PIVOT))
    assert d.status is DerivativeStatus.READY and not calls[0]["gpu"] and encoder_of(calls[0]["args"]) == "mpeg2video"
    assert d.encoder["label"] == CPU_LABEL and "non pris en charge par NVENC" in d.encoder["reason"]


# --- 3. GPU présent mais NVENC indisponible ou inaccessible ------------------------------------------------

def test_gpu_present_but_nvenc_library_missing():
    s = detect_local(run=fake_run(test_code=1, test_stderr="[h264_nvenc @ 0x1] Cannot load libnvidia-encode.so.1\nError"),
                     devices=GPU_NODES)
    assert not s.available and s.reason.startswith("GPU NVIDIA présent mais NVENC indisponible : bibliothèque NVENC du pilote absente")


def test_launcher_gpu_attached_but_nvenc_unusable_in_container():
    backend = FakeBackend()
    backend.exit_code = 1
    backend.stderr_tail = lambda cid: "[h264_nvenc @ 0x1] OpenEncodeSessionEx failed: unsupported device (2)"
    st = Launcher(backend, Settings()).nvenc_status()
    assert not st["available"] and "NVENC indisponible dans le conteneur" in st["reason"] and "session NVENC refusée" in st["reason"]
    assert backend.containers == {}


@real_gpu
def test_real_gpu_hidden_from_cuda_is_detected_as_unavailable():
    """Vraie carte présente (/dev/nvidia*) mais rendue inaccessible à CUDA : l'encodage d'essai échoue réellement."""
    s = detect_local(run=lambda c, **k: subprocess.run(c, env={**os.environ, "CUDA_VISIBLE_DEVICES": ""}, **k))
    assert not s.available and "CUDA_ERROR_NO_DEVICE" in s.reason


# --- 4. Échec de NVENC et bascule, intégrité du fichier final ----------------------------------------------

def test_nvenc_failure_falls_back_to_current_mode_and_is_logged(env, caplog):
    Session, queue = env
    aid, calls = add_asset(Session), []
    det = status(True)
    t = Transcoder(Session, Store(), queue, Profile(), probe=web_probe, nvenc=det,
                   ffmpeg=recording_ffmpeg(calls, fail_gpu=FFmpegError("OpenEncodeSessionEx failed: out of memory (10)")))
    with caplog.at_level("WARNING", logger="mam.transcoder.worker"):
        t.process(str(aid), DerivativeKind.PROXY)
    d = proxy(Session, aid)
    assert d.status is DerivativeStatus.READY and [c["gpu"] for c in calls] == [True, False]
    assert [encoder_of(c["args"]) for c in calls] == ["h264_nvenc", "libx264"]
    assert d.encoder["mode"] == "cpu" and "NVENC a échoué (OpenEncodeSessionEx failed" in d.encoder["fallback"]
    assert any("bascule vers le mode actuel" in r.getMessage() for r in caplog.records)
    assert det.status().available is False and "job récent" in det.status().reason      # pas de nouvel essai immédiat


def test_launcher_error_during_nvenc_is_retried_without_disabling_nvenc(env):
    """Lanceur injoignable pendant un proxy NVENC (« Connection reset by peer ») : passager, sans rapport avec le GPU.
    Ni bascule en mode actuel ni NVENC désactivé : la tâche est retentée telle quelle par la file."""
    from mam.transcoder.remote import LauncherError
    Session, queue = env
    aid, calls = add_asset(Session), []
    det = status(True)
    t = Transcoder(Session, Store(), queue, Profile(), probe=web_probe, nvenc=det,
                   ffmpeg=recording_ffmpeg(calls, fail_gpu=LauncherError("lanceur injoignable : Connection reset by peer")))
    with pytest.raises(LauncherError):
        t.process(str(aid), DerivativeKind.PROXY)
    assert [c["gpu"] for c in calls] == [True]                                # aucun second encodage sans NVIDIA
    assert det.status().available is True                                     # NVENC toujours utilisable


def test_invalid_nvenc_output_also_triggers_fallback(env):
    Session, queue = env
    aid, calls = add_asset(Session), []
    # 1er à 3e ffprobe : la source (durée attendue, présence de son, puis mode de décodage : durée inconnue, décodage CPU) ;
    # 4e : la sortie NVENC, illisible dans un navigateur.
    probes = iter([web_probe(None, None), web_probe(None, None), web_probe(None, None),
                   {"format": {"format_name": "mov,mp4"}, "streams": [{"codec_type": "video", "codec_name": "hevc"}]}])

    def probe(path, timeout):
        return next(probes, None) or web_probe(path, timeout)
    t = Transcoder(Session, Store(), queue, Profile(), probe=probe, nvenc=status(True), ffmpeg=recording_ffmpeg(calls))
    t.process(str(aid), DerivativeKind.PROXY)
    d = proxy(Session, aid)
    assert d.status is DerivativeStatus.READY and [c["gpu"] for c in calls] == [True, False] and "non lisible" in d.encoder["fallback"]


def test_fallback_failure_marks_the_job_failed_with_both_errors_and_retryable(env):
    Session, queue = env
    aid = add_asset(Session)

    def always_fails(args, timeout, gpu=False, **kw):
        raise FFmpegError("NVENC : erreur du pilote" if gpu else "Invalid data found when processing input")
    t = Transcoder(Session, Store(), queue, Profile(), probe=web_probe, nvenc=status(True), ffmpeg=always_fails)
    t.process(str(aid), DerivativeKind.PROXY)
    d = proxy(Session, aid)
    assert d.status is DerivativeStatus.FAILED and "Invalid data" in d.error
    assert d.encoder["mode"] == "cpu" and "NVENC : erreur du pilote" in d.encoder["fallback"]   # cause visible, relançable


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg absent")
@pytest.mark.parametrize("failure", ["au démarrage", "en cours"])
def test_real_fallback_produces_a_complete_valid_proxy(env, tmp_path, monkeypatch, failure):
    """Échec réel ou simulé de NVENC, puis vrai encodage en mode actuel : fichier final complet, lisible dans un
    navigateur et décodable de bout en bout ; aucune trace du fichier partiel."""
    src = tmp_path / "source.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=duration=4:size=1280x720:rate=25",
                    "-f", "lavfi", "-i", "sine=duration=4", "-shortest", "-pix_fmt", "yuv420p", str(src)], check=True, timeout=60)
    Session, queue = env
    aid, store, seen = add_asset(Session, duration=4.0), Store(src.read_bytes()), []

    def ffmpeg(args, timeout, gpu=False, **kw):
        seen.append(gpu)
        if gpu and failure == "au démarrage":                         # vrai FFmpeg NVENC, GPU rendu inaccessible
            monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
            try:
                return run_ffmpeg(args, timeout, **kw)
            finally:
                monkeypatch.delenv("CUDA_VISIBLE_DEVICES")
        if gpu:                                                         # arrêt en cours : sortie tronquée
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", args[args.index("-i") + 1], "-t", "1", "-c:v", "libx264",
                            args[-1]], check=True)
            raise FFmpegError("h264_nvenc : EncodePicture failed (périphérique perdu)")
        return run_ffmpeg(args, timeout, **kw)
    t = Transcoder(Session, store, queue, Profile(), timeout=120, probe=run_ffprobe, nvenc=status(True), ffmpeg=ffmpeg)
    t.process(str(aid), DerivativeKind.PROXY)
    d = proxy(Session, aid)
    # Décodage GPU (source H.264 de 4 s), puis NVENC avec décodage CPU, puis mode actuel.
    assert seen == [True, True, False] and d.status is DerivativeStatus.READY, d.error
    assert d.encoder["mode"] == "cpu" and d.encoder["fallback"]
    out = tmp_path / "final.mp4"
    out.write_bytes(store.objects[f"derivatives/{aid}/proxy.mp4"][0])
    info = run_ffprobe(str(out), 30)
    assert web_playback_problem(info, str(out)) is None and abs(float(info["format"]["duration"]) - 4.0) < 0.5
    decode = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-f", "null", "-"], capture_output=True, text=True)
    assert decode.returncode == 0 and decode.stderr.strip() == ""      # décodable de bout en bout, sans erreur


def test_container_refused_at_start_is_removed_immediately():
    """GPU demandé sur un hôte sans runtime NVIDIA : Docker crée le conteneur puis refuse de le démarrer. Il est
    supprimé aussitôt, sans occuper une des 8 places jusqu'au nettoyage périodique."""
    from mam.launcher.main import DockerBackend

    class Api:
        removed = []

        def create_host_config(self, **kw):
            return kw

        def create_container(self, *a, **kw):
            return {"Id": "c1"}

        def start(self, cid):
            raise RuntimeError('could not select device driver "nvidia" with capabilities: [[gpu]]')

        def remove_container(self, cid, force=False):
            self.removed.append((cid, force))
    backend = DockerBackend.__new__(DockerBackend)
    backend.api = Api()
    spec = {"image": "i", "command": [], "entrypoint": ["ffmpeg"], "user": "10001", "labels": {}, "host_config": {}}
    with pytest.raises(RuntimeError):
        backend.run("n", spec)
    assert backend.api.removed == [("c1", True)]


def test_nvenc_proxy_at_disk_cap_fails_without_cpu_retry(env):
    """Proxy NVENC arrêté au plafond d'espace disque : pas de bascule vers le mode actuel (même résultat, disque
    encore sollicité) ; échec clair, aucun fichier conservé."""
    from mam.models import DerivativeKind as K
    Session, queue = env
    aid, calls = add_asset(Session, duration=2.0), []
    room = len(WEB_MP4)
    t = Transcoder(Session, Store(), queue, Profile(), ffmpeg=recording_ffmpeg(calls), probe=web_probe,
                   nvenc=status(True), free_bytes=lambda p: 1024 ** 3 + room, proxy_min_free_bytes=1024 ** 3)
    t.process(str(aid), K.PROXY)
    with Session() as s:
        d = s.scalar(select(Derivative).where(Derivative.kind == K.PROXY))
    assert d.status is DerivativeStatus.FAILED and "espace disque" in d.error
    assert [c["gpu"] for c in calls] == [True]


def test_proxy_decoded_and_scaled_on_gpu_when_the_source_allows_it(env):
    """Source H.264 4:2:0 de 30 s, GPU détecté : décodage NVDEC, yadif_cuda et scale_cuda, NVENC (un seul passage)."""
    from mam.transcoder import gpu
    Session, queue = env
    aid, calls = add_asset(Session), []

    def long_probe(path, timeout):
        return {**web_probe(path, timeout), "format": {"format_name": "mov,mp4", "duration": "30"}}
    t = Transcoder(Session, Store(), queue, Profile(), ffmpeg=recording_ffmpeg(calls), probe=long_probe, nvenc=status(True))
    t.process(str(aid), DerivativeKind.PROXY)
    d = proxy(Session, aid)
    assert d.status is DerivativeStatus.READY and len(calls) == 1 and calls[0]["gpu"] is True
    args = calls[0]["args"]
    assert args[:4] == ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"] and "scale_cuda" in args[args.index("-vf") + 1]
    assert d.encoder["label"] == gpu.LABELS["full"]


def test_gpu_decode_failure_keeps_nvenc_then_cpu(env):
    """Échec du décodage GPU : NVENC avec décodage CPU (sans désactiver le GPU) ; puis, s'il échoue aussi, CPU."""
    Session, queue = env
    aid, calls = add_asset(Session), []

    def long_probe(path, timeout):
        return {**web_probe(path, timeout), "format": {"format_name": "mov,mp4", "duration": "30"}}

    def ffmpeg(args, timeout, gpu=False, **kw):
        calls.append(("-hwaccel" in args, gpu))
        if "-hwaccel" in args:
            raise FFmpegError("cuvidCreateDecoder failed")
        with open(args[-1], "wb") as f:
            f.write(WEB_MP4)
    det = status(True)
    t = Transcoder(Session, Store(), queue, Profile(), ffmpeg=ffmpeg, probe=long_probe, nvenc=det)
    t.process(str(aid), DerivativeKind.PROXY)
    d = proxy(Session, aid)
    assert d.status is DerivativeStatus.READY and calls == [(True, True), (False, True)]
    assert d.encoder["mode"] == "nvenc" and det.status().available                # GPU toujours utilisé


def test_transcoder_adds_gpu_places_only_when_nvenc_really_works():
    from mam.transcoder.nvenc import NvencStatus
    from mam.transcoder.worker import gpu_slots
    cap = {"effective_limit": 4, "gpu_limit": 4}
    assert gpu_slots(cap, lambda: NvencStatus(True, "ok", 0)) == 4
    assert gpu_slots(cap, lambda: NvencStatus(False, "pas de GPU", 0)) == 0
    assert gpu_slots(cap, None) == 0                                         # FFMPEG_NVENC=off
    assert gpu_slots({"effective_limit": 4}, lambda: NvencStatus(True, "ok", 0)) == 0   # ancien lanceur

    def broken():
        raise RuntimeError("lanceur muet")
    assert gpu_slots(cap, broken) == 0


def test_ultrafast_on_cpu_keeps_the_high_profile_announced_to_the_player():
    fast = video_encoder_args("libx264", 28, "ultrafast", False)
    assert fast[fast.index("-x264-params") + 1] == "8x8dct=1" and fast[fast.index("-profile:v") + 1] == "high"
    assert "-x264-params" not in video_encoder_args("libx264", 28, "veryfast", False)
    assert "-x264-params" not in video_encoder_args("libx264", 28, "ultrafast", True)
