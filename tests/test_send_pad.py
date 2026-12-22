"""Profil PAD CST-RT-040 (mam.pad) et « Send to » avec les vrais outils (FFmpeg, bmx) :
- unités : affectation des 8 pistes (stéréo, mono, deux monos, 5.1, 8 monos), gain de sonie et refus, lecture des
  mesures (EBU R 128, EBU R 103, mxf2raw), conversion de cadence/balayage, rapport ;
- mesure EBU R 103 exacte : valeurs Y'CbCr connues aux bornes de la tolérance (980 accepté, 990 refusé) ;
- bout en bout (FFmpeg + bmx réels, ignorés s'ils sont absents) : transcodage direct vers le stockage ply (MXF AS-10
  HIGH_HD_2014 vérifié par mxf2raw), média déjà conforme copié à l'identique, non-conformité des niveaux vidéo
  détectée et fichier jamais publié."""
import hashlib
import json
import os
import shutil
import struct
import subprocess
import uuid

import pytest

from mam import pad

BMX_DIR = os.environ.get("BMX_BIN_DIR", "")
RAW2BMX = os.path.join(BMX_DIR, "raw2bmx") if BMX_DIR else shutil.which("raw2bmx")
HAVE_TOOLS = bool(shutil.which("ffmpeg") and RAW2BMX and os.path.exists(RAW2BMX))
needs_tools = pytest.mark.skipif(not HAVE_TOOLS, reason="FFmpeg et bmx (raw2bmx, mxf2raw) requis (BMX_BIN_DIR)")


def streams(*chans, fmt="mov,mp4"):
    return {"format": {"format_name": fmt, "duration": "10"},
            "streams": [{"codec_type": "video", "codec_name": "h264"}]
            + [{"codec_type": "audio", "codec_name": "aac", "channels": c} for c in chans]}


# --- Unités --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("chans, main, extra", [
    ((2,), "stéréo de la piste source 1", 0),
    ((1,), "mono de la piste source 1, dupliqué", 0),
    ((1, 1), "pistes source 1 (gauche) et 2 (droite)", 0),
    ((6,), "réduction Lo/Ro du 5.1", 6),
    ((1,) * 8, "pistes source 1 (gauche) et 2 (droite)", 6),
    ((2, 2, 2), "stéréo de la piste source 1", 4),
])
def test_eight_tracks_layout(chans, main, extra):
    plan = pad.audio_plan(streams(*chans))
    assert len(plan.layout) == 8 and main in plan.layout[0] and main in plan.layout[1]
    assert sum("piste source" in x and x[0] not in "12" for x in plan.layout) == extra
    assert sum(x.endswith("silence") for x in plan.layout) == 6 - extra
    for t in range(1, 9):
        assert f"[a{t}]" in plan.graph
    assert pad.audio_plan(streams()) is None                                     # aucun son


def test_loudness_gain_rules():
    long_, short = 600.0, 60.0
    assert pad.loudness_gain({"integrated": -23.6, "true_peak": -10, "lra": 8}, long_) == (0.0, None)   # dans ± 1 LU
    assert pad.loudness_gain({"integrated": -30.0, "true_peak": -12, "lra": 8}, long_) == (7.0, None)
    g, why = pad.loudness_gain({"integrated": -30.0, "true_peak": -5, "lra": 8}, long_)
    assert g == 7.0 and "limiteur" in why                                        # crêtes à +2 dBTP : refus
    g, why = pad.loudness_gain({"integrated": -18.0, "true_peak": -1, "lra": 25}, long_)
    assert "LRA" in why
    g, why = pad.loudness_gain({"integrated": -23.5, "true_peak": -9, "short_term_max": -19.0}, short)
    assert g == 0.5 and "court terme" in why                                     # programme court : −23,0 exact
    assert pad.loudness_gain({"integrated": None}, long_)[1].startswith("aucun son")


def test_parsers():
    r = pad.parse_r128("lavfi.r128.S=-25\nlavfi.r128.I=-24\nlavfi.r128.true_peak=0.5\nlavfi.r128.S=-21\n"
                       "lavfi.r128.I=-23.1\nlavfi.r128.LRA=6.5\nlavfi.r128.true_peak=0.25\n")
    assert r["integrated"] == -23.1 and r["lra"] == 6.5 and r["short_term_max"] == -21 and round(r["true_peak"], 1) == -6.0
    g = pad.parse_gamut("frame:0 pts:0 pts_time:0\nlavfi.signalstats.YAVG=0\nframe:1 pts:1 pts_time:2.5\n"
                        "lavfi.signalstats.YAVG=81.92\n", 1)
    assert g["fields"] == 2 and g["over"] == 1 and g["worst_time"] == 2.5 and round(g["max_ratio"], 3) == 0.02
    info = pad.parse_mxf_info("op_label : OP1A (x)\nframe_wrapped : true\nmaterial : 10:00:00:00\nfile_source : 10:00:00:00\n"
                              "essence_kind : Picture\n" + "essence_kind : Sound\n" * 8 + "essence_kind : Data\nshim_name : HIGH_HD_2014\n")
    assert info["op1a"] and info["frame_wrapped"] and info["shim"] == "HIGH_HD_2014" and info["others"] == 1
    assert pad.first_system_tc("# h\n00:00:00:00 10:00:00:00 10:00:00:00 a b c d e f 10:00:00:00 x\n") == "10:00:00:00"


@pytest.mark.parametrize("rate, order, expect", [
    ("50/1", "progressive", "tinterlace=mode=interleave_top"), ("25/1", "progressive", "setfield=tff"),
    ("25/1", "bb", "fieldorder=tff"), ("30000/1001", "progressive", "fps=25")])
def test_video_conversion_to_1080i25(rate, order, expect):
    vf, note = pad.video_filter({"r_frame_rate": rate, "field_order": order, "width": 1280, "height": 720})
    assert expect in vf and vf.endswith("format=yuv422p,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv")
    assert ("à vérifier" in note) == (rate == "30000/1001")


def test_report_lists_limits_and_conformity():
    checks = [pad._check("a", "A", "x", "x", True, "r"), pad._check("b", "B", "x", "y", False, "r")]
    rep = pad.report(checks, "transcodage", ["n"], ["c"])
    assert rep["conform"] is False and rep["profile"] == "pad_cst_rt040" and any("dialogues" in x for x in rep["limits"])


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg requis")
@pytest.mark.parametrize("ycbcr, out", [((512, 512, 512), False), ((64, 512, 512), False), ((940, 512, 512), False),
                                        ((980, 512, 512), False), ((990, 512, 512), True), ((10, 512, 512), True),
                                        ((502, 512, 800), False), ((502, 512, 830), True), ((300, 300, 960), True)])
def test_r103_measurement_exact_at_tolerance_bounds(tmp_path, ycbcr, out):
    """Image uniforme Y'CbCr 10 bits connue : RGB calculé = Y + 1,53966·(Cr−512)… ; hors 20–984 → 100 % de pixels."""
    y, cb, cr = ycbcr
    w, h = 64, 32
    raw = tmp_path / "in.yuv"
    raw.write_bytes(struct.pack(f"<{w * h}H", *[y] * (w * h)) + struct.pack(f"<{w * h // 2}H", *[cb] * (w * h // 2))
                    + struct.pack(f"<{w * h // 2}H", *[cr] * (w * h // 2)))
    graph = pad.gamut_filter(str(tmp_path / "g.txt"), 0)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "rawvideo", "-pix_fmt", "yuv422p10le", "-s", f"{w}x{h}", "-i", str(raw),
                    "-filter_complex", graph, "-f", "null", "-"], check=True)
    g = pad.parse_gamut((tmp_path / "g.txt").read_text(), 0)
    assert g["fields"] == 2 and (g["max_ratio"] > 0.99 if out else g["max_ratio"] == 0)


# --- Bout en bout avec FFmpeg et bmx ---------------------------------------------------------------------

def _ff(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    if not HAVE_TOOLS:
        pytest.skip("FFmpeg et bmx requis")
    d = tmp_path_factory.mktemp("pad-src")
    # 720p50 H.264, mire SMPTE (niveaux légaux), stéréo à −38 LUFS : transcodage + gain nécessaires
    _ff("-f", "lavfi", "-i", "smptehdbars=size=1280x720:rate=50:duration=4", "-f", "lavfi",
        "-i", "sine=f=1000:duration=4:sample_rate=48000,volume=-20dB", "-filter_complex", "[1:a]pan=stereo|c0=c0|c1=c0[a]",
        "-map", "0:v", "-map", "[a]", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-c:a", "aac", str(d / "low.mp4"))
    # chroma saturée (hors gamut RGB) : non conforme EBU R 103
    _ff("-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25:duration=3", "-f", "lavfi",
        "-i", "sine=f=1000:duration=3:sample_rate=48000,volume=-5dB", "-filter_complex", "[1:a]pan=stereo|c0=c0|c1=c0[a]",
        "-map", "0:v", "-map", "[a]", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-c:a", "aac", str(d / "hot.mp4"))
    return d


def _probe(path):
    return json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", path],
                                     capture_output=True, text=True, check=True).stdout)


class FileStore:
    def __init__(self, files):
        self.files = files

    def download(self, key, fileobj):
        with open(self.files[key], "rb") as fh:
            while chunk := fh.read(1 << 20):
                fileobj.write(chunk)


@pytest.fixture
def world(ctx, tmp_path):
    from mam.models import Asset, AssetStatus, Folder, SendJob, Storage
    from mam.permissions import create_folder
    _, _, Session, queue = ctx
    root = tmp_path / "storages"
    with Session() as s:
        folder = create_folder(s, "Playout", None)
        st = Storage(name="Playout", protocol="nfs", host="ply", share="/air", options={}, read_only=False, folder_id=folder.id,
                     state="mounted", tags=["ply"], scan_interval_minutes=0)
        s.add(st)
        s.commit()
        sid, fid = st.id, folder.id
    (root / str(sid)).mkdir(parents=True)

    def send(path, filename, kind="pad", opencl=None, clip=None):
        from mam.send import LocalTools, Sender
        size = os.path.getsize(path)
        with Session() as s:
            a = Asset(title="t", filename=os.path.basename(path), mime_type="video/mp4", size_bytes=size, storage_key=f"originals/{filename}",
                      folder_id=fid, status=AssetStatus.INDEXED, media_metadata={"detected_kind": "video"},
                      duration_seconds=pad.duration_of(_probe(str(path))))
            s.add(a)
            s.flush()
            j = SendJob(asset_id=a.id, storage_id=sid, filename=filename, status="pending", kind=kind,
                        clip_in=clip[0] if clip else None, clip_out=clip[1] if clip else None)
            s.add(j)
            s.commit()
            jid = j.id
        sender = Sender(Session, FileStore({f"originals/{filename}": str(path)}), queue, str(root), require_mount=False,
                        tools=LocalTools(BMX_DIR), probe=_probe, timeout=600, idle_timeout=120, opencl=opencl)
        assert sender.run_once() is True
        with Session() as s:
            return s.get(SendJob, jid), root / str(sid) / filename
    return send, root / str(sid)


def _leftovers(d):
    return [n for n in os.listdir(d) if n.startswith(".theia-send-")]


@needs_tools
def test_direct_transcode_to_ply_produces_as10_file_validated(world, media):
    send, ply = world
    job, dest = send(media / "low.mp4", "low.mxf")
    assert job.status == "done", (job.error, job.qc)
    assert job.mode == "transcode" and job.qc["conform"] is True
    assert any("+15.1 dB" in c for c in job.qc["corrections"])                   # −38 → −23 LUFS par gain linéaire
    assert any("50p" in n for n in job.qc["notes"])
    env = {**os.environ, "LD_LIBRARY_PATH": os.path.join(os.path.dirname(BMX_DIR.rstrip("/")), "lib")} if BMX_DIR else None
    info = subprocess.run([os.path.join(BMX_DIR, "mxf2raw") if BMX_DIR else "mxf2raw", "--info", "--as10", "--check-complete", str(dest)],
                          capture_output=True, text=True, env=env)
    assert info.returncode == 0 and "shim_name       : HIGH_HD_2014" in info.stdout and "OP1A" in info.stdout
    probe = _probe(str(dest))
    assert [s["codec_name"] for s in probe["streams"]] == ["mpeg2video"] + ["pcm_s24le"] * 8
    assert probe["streams"][0]["field_order"] == "tt" and probe["format"]["tags"]["timecode"] == "10:00:00:00"
    assert _leftovers(ply) == []                                                 # aucun fichier intermédiaire laissé


@needs_tools
def test_already_conform_media_copied_byte_for_byte(world, media):
    send, ply = world
    first, made = send(media / "low.mp4", "pad.mxf")                              # fichier PAD produit par Theia…
    assert first.status == "done"
    digest = hashlib.sha256(made.read_bytes()).hexdigest()
    again, dest = send(made, "copie.mxf")                                         # … renvoyé : déjà conforme
    assert again.status == "done", (again.error, again.qc)
    assert again.mode == "copy" and again.qc["conform"] is True
    assert hashlib.sha256(dest.read_bytes()).hexdigest() == digest                # copie à l'identique, sans transcodage
    assert _leftovers(ply) == []


@needs_tools
@needs_tools
def test_subclip_send_delivers_only_the_segment_as_pad_file(world, media):
    """Subclip [1 s ; 3 s[ d'une source de 4 s : seul le segment est livré, au profil PAD (AS-10 vérifié), 2 s."""
    send, ply = world
    job, dest = send(media / "low.mp4", "seg.mxf", clip=(1.0, 3.0))
    assert job.status == "done", (job.error, job.qc)
    assert job.qc["conform"] is True and job.mode == "transcode"
    probe = _probe(str(dest))
    assert abs(float(probe["format"]["duration"]) - 2.0) < 0.1
    assert [s["codec_name"] for s in probe["streams"]] == ["mpeg2video"] + ["pcm_s24le"] * 8
    assert _leftovers(ply) == []


@needs_tools
def test_out_of_gamut_detected_and_never_published(world, media):
    send, ply = world
    job, dest = send(media / "hot.mp4", "hot.mxf")
    assert job.status == "failed" and "Niveaux vidéo" in job.error
    levels = next(c for c in job.qc["checks"] if c["key"] == "levels")
    assert levels["ok"] is False and "trame(s) hors tolérance" in levels["actual"]
    assert not dest.exists() and _leftovers(ply) == []


@needs_tools
def test_gpu_analysis_gives_the_same_report_as_cpu(world, media):
    """Analyse EBU R 103 sur GPU (OpenCL) de bout en bout : même verdict et mêmes mesures que sur CPU, moteur indiqué
    dans le rapport. Ignoré sans GPU OpenCL réellement utilisable."""
    from mam.transcoder import opencl
    from mam.transcoder.nvenc import NvencDetector
    gpu = NvencDetector(opencl.detect_local, name="OpenCL")
    if not gpu.status().available:
        pytest.skip("pas de GPU NVIDIA avec OpenCL utilisable sur cette machine")
    send, _ = world
    on_gpu, _ = send(media / "hot.mp4", "hot-gpu.mxf", opencl=gpu)
    on_cpu, _ = send(media / "hot.mp4", "hot-cpu.mxf")
    assert on_gpu.qc["analysis"]["engine"] == "opencl" and on_cpu.qc["analysis"]["engine"] == "cpu"
    level = lambda job: next(c for c in job.qc["checks"] if c["key"] == "levels")  # noqa: E731
    assert level(on_gpu) == level(on_cpu) and level(on_gpu)["ok"] is False


# --- Contrat avec le lanceur de conteneurs (production : FFMPEG_RUNNER=docker) -----------------------------

@pytest.mark.parametrize("chans", [(2,), (1,), (1, 1), (6,), (1,) * 8, (2, 2, 2, 2)])
def test_every_pad_job_accepted_by_the_launcher(monkeypatch, chans):
    """Régression : le lanceur refusait les jobs de plus de 64 arguments (transcodage PAD : ~125, une sortie par
    piste audio) — HTTP 422, aucun fichier livré. Chaque job PAD passe la validation réelle du lanceur."""
    from mam.launcher.main import JobIn, Launcher, Settings
    from test_launcher import FakeBackend
    monkeypatch.setenv("LAUNCHER_TOKEN", "x")
    launcher = Launcher(FakeBackend(), Settings())
    launcher.s.storage_host_root = "/srv/mam/storages"
    info = {"format": {"format_name": "mov", "duration": "3600"},
            "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720, "r_frame_rate": "50/1",
                         "field_order": "progressive"}] + [{"codec_type": "audio", "channels": c} for c in chans]}
    out, sid, send = "/output", str(uuid.uuid4()), str(uuid.uuid4())
    jobs = {
        "ffmpeg (sonie)": ("ffmpeg", pad.loudness_args(f"{out}/source.mp4", out, info, "src_r128")),
        "ffmpeg (transcodage)": ("ffmpeg", pad.transcode_args(f"{out}/source.mp4", out, info, 3.5, False)[0]),
        "ffmpeg (vidéo copiée)": ("ffmpeg", pad.transcode_args(f"{out}/source.mp4", out, info, 0.0, True)[0]),
        "raw2bmx": ("raw2bmx", pad.wrap_args(out, f"{out}/pad.mxf")),
        "mxf2raw": ("mxf2raw", pad.inspect_args(out, f"{out}/pad.mxf")),
        "ffmpeg (contrôle)": ("ffmpeg", pad.qc_args(f"{out}/pad.mxf", out, info, 1)),
    }
    for name, (tool, args) in jobs.items():
        job = JobIn(job_id=uuid.uuid4(), tool=tool, args=args, timeout_s=600,
                    output_dir={"storage_id": sid, "path": f"Antenne/.theia-send-{send}"})
        launcher.validate(job)                                                   # lève HTTPException 422 sinon
        assert len(args) <= 256 and max(map(len, args)) <= 8192, name


@needs_tools
def test_force_pivot_produces_pivot_with_real_ffmpeg_and_delivers(ctx, world, media):
    """« Envoyer quand même » d'un média non conforme PAD (hors gamut) : le format pivot choisi (MXF XDCAM HD422) est
    produit pendant l'envoi et livré, sans blocage PAD."""
    from mam.models import AppSetting
    from mam.pivot import DEFAULT_PROFILE, SETTINGS_KEY
    send, ply = world
    with ctx[2]() as s:                                  # aucun format pivot par défaut
        s.merge(AppSetting(key=SETTINGS_KEY, value={"profile": DEFAULT_PROFILE, "auto": True}))
        s.commit()
    job, dest = send(media / "hot.mp4", "hot-pivot.mxf", kind="pivot")
    assert job.status == "done", job.error
    assert job.mode == "pivot" and "format pivot livré" in job.detail
    probe = _probe(str(dest))
    v = probe["streams"][0]
    assert probe["format"]["format_name"] == "mxf" and v["codec_name"] == "mpeg2video" and (v["width"], v["height"]) == (1920, 1080)
    assert _leftovers(ply) == []


def test_pivot_production_job_accepted_by_the_launcher(monkeypatch):
    from mam.launcher.main import JobIn, Launcher, Settings
    from mam.pivot import PROFILES
    from test_launcher import FakeBackend
    monkeypatch.setenv("LAUNCHER_TOKEN", "x")
    launcher = Launcher(FakeBackend(), Settings())
    launcher.s.storage_host_root = "/srv/mam/storages"
    for prof in PROFILES.values():
        args = prof.args("/output/source.mp4", f"/output/pivot.{prof.extension}", "25/1", 2, 20 * 1024 ** 3, interlaced=True)
        launcher.validate(JobIn(job_id=uuid.uuid4(), tool="ffmpeg", args=args, timeout_s=600,
                                output_dir={"storage_id": str(uuid.uuid4()), "path": f"A/.theia-send-{uuid.uuid4()}"}))
