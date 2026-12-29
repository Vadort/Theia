"""Contrôle PAD « Send to » : analyse EBU R 103 accélérée (CPU plus rapide et exact, GPU OpenCL), échantillonnage,
choix du moteur et retour au CPU, réglage des Paramètres, état publié pour l'interface.

- exactitude : la part de pixels hors gamut est exacte (masque 0/4096, réduction par blocs exacte) — l'ancien masque
  valait 65280 au lieu de 65535 et sous-estimait la part de 0,4 % relatifs ;
- GPU (si un GPU OpenCL est réellement utilisable sur la machine de test, sinon ignorés) : même résultat que le CPU
  au pixel près, aux bornes de tolérance et sur une vidéo 1080i ;
- détection (essai réel, résultat vérifié), lanceur (/opencl, GPU attribué au job), Sender (moteur, bascule CPU,
  rapport), API (/settings/pad-qc : droits, validation, audit ; état des accélérations).
"""
import json
import os
import shutil
import struct
import subprocess
import uuid

import pytest
from sqlalchemy import select

from mam import pad
from mam.transcoder import accel, opencl
from mam.transcoder.nvenc import NvencDetector, NvencStatus

HAVE_FFMPEG = bool(shutil.which("ffmpeg"))
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="FFmpeg requis")
REAL_OPENCL = HAVE_FFMPEG and opencl.detect_local().available
real_gpu = pytest.mark.skipif(not REAL_OPENCL, reason="pas de GPU NVIDIA avec OpenCL utilisable sur cette machine")
GPU_NODES = lambda: ["/dev/nvidiactl", "/dev/nvidia0"]  # noqa: E731


def _run(args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True)


def _uniform(tmp_path, ycbcr, w=64, h=32):
    y, cb, cr = ycbcr
    raw = tmp_path / "in.yuv"
    raw.write_bytes(struct.pack(f"<{w * h}H", *[y] * (w * h)) + struct.pack(f"<{w * h // 2}H", *[cb] * (w * h // 2))
                    + struct.pack(f"<{w * h // 2}H", *[cr] * (w * h // 2)))
    return ["-f", "rawvideo", "-pix_fmt", "yuv422p10le", "-s", f"{w}x{h}", "-i", str(raw)]


def _measure(tmp_path, inputs, engine, size, fps=0, name="g"):
    out = tmp_path / f"{name}-{engine}.txt"
    pre = ["-init_hw_device", pad.OPENCL_DEVICE, "-filter_hw_device", "r103"] if engine == "opencl" else []
    _run([*pre, "-threads", "1", *inputs, "-filter_complex", pad.gamut_filter(str(out), fps, engine, None, size),
          "-f", "null", "-"])
    text = out.read_text()
    return pad.parse_gamut(text, fps), [float(ln.split("=")[1]) / pad.MASK for ln in text.splitlines()
                                        if ln.startswith("lavfi.signalstats.YAVG=")]


@pytest.fixture(scope="module")
def clip_1080i(tmp_path_factory):
    """Vidéo 1080i 4:2:2 MPEG-2 (GOP 12 comme le XDCAM HD422), couleurs saturées : en partie hors gamut."""
    if not HAVE_FFMPEG:
        pytest.skip("FFmpeg requis")
    path = tmp_path_factory.mktemp("r103") / "hot.mxf"
    _run(["-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=25:d=3,format=yuv422p,eq=saturation=1.4,setfield=tff",
          "-c:v", "mpeg2video", "-pix_fmt", "yuv422p", "-b:v", "50M", "-g", "12", "-flags", "+ildct+ilme", str(path)])
    return path


# --- Mesure : exactitude et moteurs ------------------------------------------------------------------------------

ENGINES = ["cpu", pytest.param("opencl", marks=real_gpu)]


@needs_ffmpeg
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("ycbcr, out", [((512, 512, 512), False), ((980, 512, 512), False), ((990, 512, 512), True),
                                        ((10, 512, 512), True), ((502, 512, 800), False), ((502, 512, 830), True)])
def test_bounds_exact_with_both_engines_and_full_frame_counts_100_percent(tmp_path, engine, ycbcr, out):
    """Bornes de tolérance (980 accepté, 990 refusé) ; une image entièrement hors gamut vaut exactement 100 % (et non
    99,6 % comme avec l'ancien masque 65280/65535)."""
    g, vals = _measure(tmp_path, _uniform(tmp_path, ycbcr), engine, (64, 32))
    assert g["fields"] == 2
    assert all(v == 1.0 for v in vals) if out else all(v == 0.0 for v in vals)


@needs_ffmpeg
def test_block_reduction_is_exact(tmp_path, clip_1080i):
    """Réduction 4×2 du masque (8 fois moins de pixels pour signalstats) : mêmes valeurs qu'en pleine résolution."""
    inputs = ["-i", str(clip_1080i)]
    _, full = _measure(tmp_path, inputs, "cpu", None, name="full")
    _, reduced = _measure(tmp_path, inputs, "cpu", (1920, 1080), name="reduced")
    assert len(full) == len(reduced) == 150 and max(abs(a - b) for a, b in zip(full, reduced)) < 1e-5
    assert 0.05 < max(reduced) < 1                                            # vidéo en partie hors gamut


@real_gpu
def test_gpu_gives_the_cpu_result_on_1080i_video(tmp_path, clip_1080i):
    inputs = ["-i", str(clip_1080i)]
    _, cpu = _measure(tmp_path, inputs, "cpu", (1920, 1080))
    _, gpu = _measure(tmp_path, inputs, "opencl", (1920, 1080))
    assert len(cpu) == len(gpu) == 150 and max(abs(a - b) for a, b in zip(cpu, gpu)) < 1e-5


@needs_ffmpeg
def test_sampling_decodes_keyframes_only_without_duplicates(tmp_path, clip_1080i):
    """1 image/s au plus parmi les images clés (GOP 12 : une toutes les 0,48 s) : 3 images pour 3 s, 6 trames, aucune
    image dupliquée (fps= en dupliquait quand les images clés sont plus espacées)."""
    info = {"streams": [{"codec_type": "video", "width": 1920, "height": 1080}, {"codec_type": "audio", "channels": 2}]}
    args = pad.qc_args(str(clip_1080i), str(tmp_path), info, 1)
    assert args[:2] == ["-skip_frame:v", "nokey"] and "select=" in args[args.index("-filter_complex") + 1]
    # vidéo sans audio : graphe vidéo seul
    out = tmp_path / "s.txt"
    _run(["-skip_frame:v", "nokey", "-i", str(clip_1080i), "-filter_complex", pad.gamut_filter(str(out), 1, "cpu", None, (1920, 1080)),
          "-f", "null", "-"])
    g = pad.parse_gamut(out.read_text(), 1)
    times = sorted({ln.split("pts_time:")[1].split()[0] for ln in out.read_text().splitlines() if "pts_time:" in ln})
    assert g["fields"] == 6 and len(times) == 6                                # 2 trames par image, instants distincts


def test_qc_args_engine_threads_and_full_analysis():
    info = {"streams": [{"codec_type": "video", "width": 1920, "height": 1080}, {"codec_type": "audio", "channels": 2}]}
    cpu = pad.qc_args("/output/pad.mxf", "/output", info, 0, threads=2)
    assert cpu[:4] == ["-filter_complex_threads", "2", "-threads", "2"] and "-skip_frame:v" not in cpu
    graph = cpu[cpu.index("-filter_complex") + 1]
    assert "select=" not in graph and "scale=iw/4:ih/2:flags=area" in graph and f",{pad.MASK},0)" in graph
    gpu = pad.qc_args("/output/pad.mxf", "/output", info, 1, engine="opencl", kernel="/k/r103.cl")
    assert gpu[gpu.index("-init_hw_device") + 1] == pad.OPENCL_DEVICE and gpu[gpu.index("-filter_hw_device") + 1] == "r103"
    graph = gpu[gpu.index("-filter_complex") + 1]
    assert "program_opencl=source=/k/r103.cl:kernel=r103:inputs=3" in graph and "setparams=range=pc" in graph
    assert "ebur128" in graph                                                  # sonie toujours dans la même passe


def test_kernel_is_packaged_and_safe_in_a_filtergraph():
    path = pad.kernel_path()
    assert os.path.isfile(path) and "__kernel void r103" in open(path).read()


def test_qc_settings_validation_and_sampling_rule():
    assert pad.qc_settings(None, 1.0) == {"engine": "auto", "fps": 1.0, "short_all": False}
    assert pad.qc_settings({"engine": "gpu", "fps": "x", "short_all": 1}, 2.0) == {"engine": "auto", "fps": 2.0, "short_all": True}
    assert pad.qc_settings({"engine": "cpu", "fps": 99}, 1.0)["fps"] == 1.0
    s = {"engine": "auto", "fps": 1.0, "short_all": True}
    assert pad.sample_rate(s, 60) == 0 and pad.sample_rate(s, 600) == 1.0
    assert pad.sample_rate({**s, "short_all": False}, 60) == 1.0 and pad.sample_rate({**s, "fps": 0}, 600) == 0


# --- Détection (essai réel, résultat vérifié) -------------------------------------------------------------------

def fake_run(filters=True, code=0, stderr="", result=None):
    def run(cmd, **kw):
        if "-filters" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=" ... program_opencl  VVV->V  Filter video using an OpenCL program\n" if filters else " V->V scale\n", stderr="")
        out = cmd[cmd.index("-filter_complex") + 1].split("file=")[1]
        if result is not None:
            with open(out, "w") as fh:
                fh.write("frame:0 pts:0 pts_time:0\n" + f"lavfi.signalstats.YAVG={result * pad.MASK}\n")
        return subprocess.CompletedProcess(cmd, code, stdout="", stderr=stderr)
    return run


def test_detection_requires_filter_device_and_a_correct_test_result():
    assert "program_opencl absent" in opencl.detect_local(run=fake_run(filters=False), devices=GPU_NODES).reason
    assert "/dev/nvidia* absents" in opencl.detect_local(run=fake_run(), devices=lambda: []).reason
    s = opencl.detect_local(run=fake_run(code=1, stderr="Device creation failed: -19.\nNo such device"), devices=GPU_NODES)
    assert not s.available and "aucun GPU OpenCL accessible" in s.reason
    s = opencl.detect_local(run=fake_run(result=0.2), devices=GPU_NODES)
    assert not s.available and "incorrecte" in s.reason                       # le GPU calcule faux : jamais utilisé
    assert opencl.detect_local(run=fake_run(result=opencl.TEST_EXPECTED), devices=GPU_NODES).available


@real_gpu
def test_real_detection_and_hidden_gpu():
    assert opencl.detect_local().available
    s = opencl.detect_local(run=lambda c, **k: subprocess.run(c, env={**os.environ, "OCL_ICD_VENDORS": "/nonexistent"}, **k))
    assert not s.available


def test_detector_publishes_each_new_status_and_never_fails_on_publication():
    seen = []
    det = NvencDetector(lambda: NvencStatus(True, "ok", 1.0), ttl=300, clock=lambda: 1.0, name="OpenCL",
                        off_reason="off", on_status=seen.append)
    det.status(), det.status()
    assert [s.available for s in seen] == [True]                               # cache : une seule publication
    det.invalidate("noyau refusé")
    assert seen[-1].available is False and seen[-1].reason.startswith("OpenCL en échec")
    boom = NvencDetector(lambda: NvencStatus(True, "ok", 1.0), on_status=lambda s: 1 / 0)
    assert boom.status().available
    assert NvencDetector(lambda: NvencStatus(True, "x"), mode="off", off_reason="désactivé").status().reason == "désactivé"


def test_restarting_launcher_is_not_a_missing_gpu():
    """Mise à jour : le lanceur redémarre pendant la vérification. Rien n'est affiché, nouvel essai 15 s plus tard."""
    now, seen, answers = [100.0], [], [ConnectionRefusedError("refusé"), NvencStatus(False, "occupés", 115.0, False), NvencStatus(True, "ok", 130.0)]

    def probe():
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a
    det = NvencDetector(probe, ttl=300, clock=lambda: now[0], name="OpenCL", on_status=seen.append)
    assert not det.status().available and not det.status().available and len(answers) == 2     # un seul essai par délai
    now[0] = 115.0
    assert not det.status().available and seen == []
    now[0] = 130.0
    assert det.status().available and [x.available for x in seen] == [True]
    # Au démarrage : recommencée jusqu'à une réponse.
    import threading
    done, tries = threading.Event(), []

    def later():
        tries.append(1)
        if len(tries) < 3:
            raise ConnectionRefusedError("refusé")
        return NvencStatus(True, "ok", now[0])

    def sleep(seconds):
        now[0] += seconds
    NvencDetector(later, ttl=300, clock=lambda: now[0], on_status=lambda s: done.set()).check_at_startup(sleep=sleep)
    assert done.wait(5) and len(tries) == 3


def test_refresh_asked_from_the_interface():
    """Bouton « Revérifier » : essai recommencé tant qu'il ne peut pas conclure ; le dernier résultat connu est gardé."""
    import threading

    import fakeredis
    r = fakeredis.FakeRedis(decode_responses=True)
    answers = [ConnectionRefusedError("refusé"), NvencStatus(False, "occupés", 5.0, False), NvencStatus(True, "ok", 9.0)]

    def probe():
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a
    det = NvencDetector(lambda: NvencStatus(False, "ancien", 1.0), ttl=300, clock=lambda: 2.0, name="OpenCL",
                        on_status=accel.publisher(r, "opencl"))
    det.status()
    assert det.refresh(probe) is False and accel.read(r)["opencl"]["reason"] == "ancien"
    token = accel.request_refresh(r)
    assert accel.request_refresh(r) == token                                    # demande en cours : partagée
    stop = threading.Event()
    thread = threading.Thread(target=accel.serve_refresh, args=(r, [lambda: det.refresh(probe)], stop, 0.01, 0.01))
    thread.start()
    for _ in range(300):
        if accel.read(r)["refresh"]:
            break
        stop.wait(0.02)
    stop.set()
    thread.join(5)
    data = accel.read(r)
    assert data["refresh"] == {"id": token, "done": True} and data["opencl"]["available"] is True and answers == []
    assert det.status().available and accel.request_refresh(r) != token
    assert NvencDetector(probe, mode="off").refresh() is True


def test_each_worker_shows_its_own_card_and_refresh_waits_for_all():
    """Deux workers : chacun garde ses résultats ; « Revérifier » n'est terminé que lorsque les deux ont répondu."""
    import threading

    import fakeredis
    r = fakeredis.FakeRedis(decode_responses=True)
    accel.publisher(r, "nvenc", "w1")(NvencStatus(True, "carte 1", 1.0))
    accel.publisher(r, "nvenc", "w2")(NvencStatus(False, "carte 2", 2.0))
    accel.publisher(r, "nvenc", "arrete")(NvencStatus(True, "ancien", 0.5))
    accel.beat(r, "w1")
    accel.beat(r, "w2")
    assert [(n["node"], n["online"], n["nvenc"]["reason"]) for n in accel.read(r)["nodes"]] == [
        ("arrete", False, "ancien"), ("w1", True, "carte 1"), ("w2", True, "carte 2")]
    token, stop, gate, calls = accel.request_refresh(r), threading.Event(), threading.Event(), []

    def slow():
        return gate.wait(5) and (calls.append("w2") or True)
    threads = [threading.Thread(target=accel.serve_refresh, args=(r, [check], stop, 0.01, 0.01, node))
               for node, check in (("w1", lambda: calls.append("w1") or True), ("w2", slow))]
    for t in threads:
        t.start()
    for _ in range(300):
        if (accel.read(r)["nodes"][1]["refresh"] or {}).get("id") == token:
            break
        stop.wait(0.01)
    assert accel.read(r)["refresh"] is None and r.get(accel.REFRESH_KEY) == token       # w2 n'a pas répondu
    gate.set()
    for _ in range(300):
        if accel.read(r)["refresh"]:
            break
        stop.wait(0.01)
    stop.set()
    for t in threads:
        t.join(5)
    assert accel.read(r)["refresh"] == {"id": token, "done": True} and r.get(accel.REFRESH_KEY) is None
    assert sorted(calls) == ["w1", "w2"]                                                 # un seul essai chacun


def test_gpu_model_read_from_the_driver(tmp_path):
    assert accel.detect_gpu(str(tmp_path)) == {"models": [], "driver": None}
    card = tmp_path / "gpus" / "0000:0f:00.0"
    card.mkdir(parents=True)
    (card / "information").write_text("Model: \t\t NVIDIA GeForce GTX 1050 Ti\nIRQ:   \t\t 32\n")
    (tmp_path / "version").write_text("NVRM version: NVIDIA UNIX x86_64 Kernel Module  580.196.07  Wed Oct  7 19:57:28 UTC 2026\n")
    assert accel.detect_gpu(str(tmp_path)) == {"models": ["NVIDIA GeForce GTX 1050 Ti"], "driver": "580.196.07"}


def test_card_that_fell_off_the_bus_is_not_shown_as_working():
    """Le pilote liste encore une carte décrochée : seuls les essais réels disent si elle répond."""
    from mam.transcoder.nvenc import explain_failure
    from mam.transcoder import opencl
    lost = [{"available": False, "reason": explain_failure("cuInit(0) failed -> CUDA_ERROR_NO_DEVICE")},
            {"available": False, "reason": opencl.explain_failure("Failed to get number of OpenCL platforms: -1001")}]
    assert accel.gpu_responding({"nvenc": lost[0], "opencl": lost[1]}) is False
    assert accel.gpu_responding({"nvenc": lost[0], "opencl": {"available": True, "reason": "essai réussi"}}) is True
    assert accel.gpu_responding({"nvenc": {"available": False, "reason": "NVENC désactivé"}, "opencl": None}) is True
    assert accel.gpu_responding({}) is True


def test_status_published_for_the_interface():
    import fakeredis
    r = fakeredis.FakeRedis(decode_responses=True)
    accel.publisher(r, "opencl")(NvencStatus(False, "aucun GPU", 12.0))
    accel.publish_resources(r, runner="docker", container_cpus=1.5, qc_threads=2, effective_limit=4, host_cpus=6)
    data = accel.read(r)
    assert data["opencl"] == {"available": False, "reason": "aucun GPU", "checked_at": 12.0}
    assert data["resources"]["container_cpus"] == 1.5 and data["nvenc"] is None
    assert set(data["gpu"]) == {"models", "driver"}


# --- Lanceur : essai dans un conteneur de job muni du GPU ------------------------------------------------------

def test_launcher_checks_opencl_in_a_gpu_container_and_verifies_the_result(monkeypatch):
    from mam.launcher.main import JobIn, Launcher, Settings
    from test_launcher import FakeBackend
    monkeypatch.setenv("LAUNCHER_TOKEN", "x")
    backend = FakeBackend()
    backend.stdout_tail = lambda cid: f"frame:0 pts:0 pts_time:0\nlavfi.signalstats.YAVG={opencl.TEST_EXPECTED * pad.MASK}\n"
    launcher = Launcher(backend, Settings())
    st = launcher.opencl_status()
    assert st["available"] is True and "résultat vérifié" in st["reason"]
    spec = backend.specs[-1]
    assert spec["host_config"]["device_requests"][0]["capabilities"] == [["gpu", "video", "compute", "utility"]]
    assert spec["host_config"]["mounts"] == [] and "program_opencl" in " ".join(spec["command"])
    assert backend.containers == {}                                             # conteneur d'essai supprimé
    jid = uuid.uuid4()
    launcher.start(JobIn(job_id=jid, args=["-i", f"/work/{jid}/s", "-f", "null", "-"], timeout_s=60, gpu=True,
                         gpu_api="opencl"))
    assert "device_requests" in backend.specs[-1]["host_config"]


def test_launcher_refuses_opencl_jobs_when_the_test_result_is_wrong(monkeypatch):
    from mam.launcher.main import JobIn, Launcher, Settings
    from test_launcher import FakeBackend
    monkeypatch.setenv("LAUNCHER_TOKEN", "x")
    backend = FakeBackend()
    backend.stdout_tail = lambda cid: "frame:0 pts:0 pts_time:0\nlavfi.signalstats.YAVG=0\n"
    launcher = Launcher(backend, Settings())
    assert launcher.opencl_status()["available"] is False
    jid = uuid.uuid4()
    with pytest.raises(Exception) as e:
        launcher.start(JobIn(job_id=jid, args=["-i", f"/work/{jid}/s", "-f", "null", "-"], timeout_s=60, gpu=True,
                             gpu_api="opencl"))
    assert getattr(e.value, "status_code", None) == 409 and "OpenCL" in e.value.detail
    monkeypatch.setenv("FFMPEG_OPENCL", "off")
    assert Launcher(FakeBackend(), Settings()).opencl_status()["reason"] == "OpenCL désactivé (FFMPEG_OPENCL=off)"


# --- Sender : moteur choisi, retour au CPU, rapport ----------------------------------------------------------

class QcTools:
    """Outils factices : écrivent les mesures attendues ; le GPU peut échouer."""

    def __init__(self, gpu_error=None):
        self.calls, self.gpu_error = [], gpu_error

    def prefix(self, work):
        return work

    def run(self, tool, args, work, timeout, on_progress=None, duration=None, idle_timeout=None, gpu=None):
        from mam.send import ToolError
        self.calls.append({"tool": tool, "args": args, "gpu": gpu})
        if tool == "mxf2raw":
            open(os.path.join(work, "qc_info.txt"), "w").write("op_label : OP1A\nframe_wrapped : true\n")
            open(os.path.join(work, "qc_tc.txt"), "w").write("")
            return
        if gpu and self.gpu_error:
            open(os.path.join(work, "qc_gamut.txt"), "w").write("partiel")          # sortie partielle jetée
            raise ToolError(self.gpu_error)
        open(os.path.join(work, "qc_gamut.txt"), "w").write("frame:0 pts:0 pts_time:0\nlavfi.signalstats.YAVG=0\n")
        open(os.path.join(work, "qc_r128.txt"), "w").write("lavfi.r128.I=-23\nlavfi.r128.LRA=4\nlavfi.r128.true_peak=0.1\n")


PROBE = {"format": {"format_name": "mxf", "duration": "600"},
         "streams": [{"codec_type": "video", "codec_name": "mpeg2video", "width": 1920, "height": 1080}]
         + [{"codec_type": "audio", "codec_name": "pcm_s24le", "channels": 1, "sample_rate": "48000"}] * 8}


@pytest.fixture
def qc(ctx, tmp_path):
    from mam.models import Asset, AssetStatus, SendJob, Storage
    from mam.permissions import create_folder
    from mam.send import Sender
    _, _, Session, queue = ctx
    with Session() as s:
        folder = create_folder(s, "Playout", None)
        st = Storage(name="P", protocol="nfs", host="h", share="/s", options={}, read_only=False, folder_id=folder.id,
                     state="mounted", tags=["ply"], scan_interval_minutes=0)
        a = Asset(title="t", filename="t.mxf", mime_type="application/mxf", size_bytes=1, storage_key="k", folder_id=folder.id,
                  status=AssetStatus.INDEXED)
        s.add_all([st, a])
        s.flush()
        j = SendJob(asset_id=a.id, storage_id=st.id, filename="t.mxf", status="processing", kind="pad")
        s.add(j)
        s.commit()
        jid = j.id

    def run(gpu=None, tools=None, settings=None, threads=2, duration=600):
        from mam.models import AppSetting
        if settings is not None:
            with Session() as s:
                s.merge(AppSetting(key=pad.QC_SETTINGS_KEY, value=settings))
                s.commit()
        tools = tools or QcTools()
        sender = Sender(Session, None, queue, str(tmp_path), require_mount=False, tools=tools, probe=lambda p: PROBE,
                        opencl=gpu, qc_threads=threads)
        checks, analysis = sender._qc(jid, str(tmp_path), str(tmp_path), "/x/t.mxf", "/x/t.mxf", duration, 75, 97)
        return checks, analysis, [c for c in tools.calls if c["tool"] == "ffmpeg"]
    return run


def det(available, reason="essai"):
    return NvencDetector(lambda: NvencStatus(available, reason, 1.0), clock=lambda: 1.0, name="OpenCL")


def test_gpu_used_when_available(qc):
    checks, analysis, calls = qc(gpu=det(True, "analyse d'essai OpenCL réussie"))
    assert [c["gpu"] for c in calls] == ["opencl"] and "-init_hw_device" in calls[0]["args"]
    assert analysis == {"engine": "opencl", "label": "GPU OpenCL (NVIDIA)", "reason": "analyse d'essai OpenCL réussie"}
    args = calls[0]["args"]
    assert args[args.index("-threads") + 1] == "2" and next(c for c in checks if c["key"] == "levels")["ok"]


def test_cpu_without_gpu_and_when_forced_in_settings(qc):
    _, analysis, calls = qc(gpu=det(False, "aucun GPU NVIDIA accessible"))
    assert [c["gpu"] for c in calls] == [None] and "-init_hw_device" not in calls[0]["args"]
    assert analysis["engine"] == "cpu" and analysis["reason"] == "aucun GPU NVIDIA accessible"
    _, analysis, calls = qc(gpu=det(True), settings={"engine": "cpu", "fps": 1})
    assert [c["gpu"] for c in calls] == [None] and "imposé" in analysis["reason"]


def test_gpu_failure_falls_back_to_cpu_and_is_reported(qc, caplog):
    gpu = det(True)
    with caplog.at_level("WARNING", logger="mam.send"):
        checks, analysis, calls = qc(gpu=gpu, tools=QcTools(gpu_error="ffmpeg : clBuildProgram failed: out of resources"))
    assert [c["gpu"] for c in calls] == ["opencl", None]
    assert analysis["engine"] == "cpu" and "refaite entièrement sur CPU" in analysis["fallback"]
    assert gpu.status().available is False                                      # écarté jusqu'à la prochaine vérification
    assert any(r.__dict__.get("event") == "opencl_fallback" for r in caplog.records)
    levels = next(c for c in checks if c["key"] == "levels")
    assert levels["ok"] and "trame(s) hors tolérance sur 1" in levels["actual"]   # mesures du CPU, pas la sortie partielle


def test_sampling_follows_settings(qc):
    _, _, calls = qc(settings={"engine": "auto", "fps": 2, "short_all": True}, duration=60)
    assert "-skip_frame:v" not in calls[0]["args"]                              # programme court : toutes les images
    _, _, calls = qc(settings={"engine": "auto", "fps": 2, "short_all": False}, duration=60)
    graph = calls[0]["args"][calls[0]["args"].index("-filter_complex") + 1]
    assert "-skip_frame:v" in calls[0]["args"] and "gte(t-prev_selected_t,0.5)" in graph


# --- API : Paramètres → Contrôle PAD ---------------------------------------------------------------------------

def test_pad_qc_settings_api(ctx):
    from mam.auth import hash_password
    from mam.models import AuditEvent, User
    client, _, Session, queue = ctx
    with Session() as s:
        s.add(User(email="adm@example.org", password_hash=hash_password("mot de passe admin"), is_active=True, is_admin=True))
        s.commit()
    h = {"Authorization": "Bearer " + client.post("/auth/login", json={"email": "adm@example.org", "password": "mot de passe admin"}).json()["access_token"]}
    accel.publisher(queue.r, "opencl")(NvencStatus(True, "analyse d'essai OpenCL réussie", 5.0))
    r = client.get("/settings/pad-qc", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["engine"] == "auto" and body["short_all"] is False and body["state"]["opencl"]["available"] is True
    assert body["state"]["nvenc"] is None and body["state"]["opencl_enabled"] is True
    check = client.post("/settings/pad-qc/gpu-check", headers=h)
    assert check.status_code == 202 and check.json()["id"] == client.post("/settings/pad-qc/gpu-check", headers=h).json()["id"]
    assert client.put("/settings/pad-qc", headers=h, json={"engine": "gpu", "fps": 1}).status_code == 422
    assert client.put("/settings/pad-qc", headers=h, json={"engine": "cpu", "fps": 30}).status_code == 422
    r = client.put("/settings/pad-qc", headers=h, json={"engine": "cpu", "fps": 0.5, "short_all": True})
    assert r.status_code == 200 and r.json()["engine"] == "cpu" and r.json()["fps"] == 0.5
    with Session() as s:
        ev = s.scalars(select(AuditEvent).where(AuditEvent.action == "settings_updated")).all()[-1]
        assert ev.target_id == pad.QC_SETTINGS_KEY and ev.details["after"]["engine"] == "cpu"
        assert pad.get_qc_settings(s, 1.0) == {"engine": "cpu", "fps": 0.5, "short_all": True}
    workers = client.get("/system/workers", headers=h).json()
    assert workers["ffmpeg"]["accel"]["opencl"]["reason"] == "analyse d'essai OpenCL réussie"
    assert json.dumps(workers).count("Bearer") == 0
