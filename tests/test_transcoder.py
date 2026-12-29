import os
import contextlib
import shutil
import subprocess
import uuid
from datetime import datetime, timezone

import fakeredis
import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from mam.db import Base
from mam.models import Asset, Derivative, DerivativeKind, DerivativeStatus
from mam.queue import TaskQueue
from mam.storage import StorageError
from mam.transcoder.ffmpeg import FFmpegError, FFmpegTimeout, Profile, proxy_args, run_ffmpeg, thumbnail_args
from mam.transcoder.worker import Transcoder, derivative_key
from web_mp4 import WEB_MP4, web_probe

PROFILE = Profile(max_output_bytes=10_000)


class FakeStorage:
    def __init__(self, source=b"video", fail_put=False):
        self.source, self.fail_put, self.objects = source, fail_put, {}

    def download(self, key, fileobj):
        fileobj.write(self.source)

    def put(self, key, fileobj, content_type):
        if self.fail_put:
            raise StorageError("down")
        self.objects[key] = (fileobj.read(), content_type)


def fake_ffmpeg(output=WEB_MP4, calls=None, error=None, progress=None):
    def run(args, timeout, on_progress=None, duration=None, idle_timeout=None):
        if calls is not None:
            calls.append(args)
        if on_progress is not None and progress is not None:
            for fraction in progress:
                on_progress(fraction)
        if error:
            raise error
        with open(args[-1], "wb") as f:
            f.write(output)
    return run


def fake_probe(path, timeout):
    return web_probe(path, timeout)


@pytest.fixture
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    queue = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 2, 60, 3600)
    return Session, queue


def add_asset(Session, kind="video", duration=20.0):
    asset_id = uuid.uuid4()
    with Session() as s:
        s.add(Asset(id=asset_id, title="t", filename="f", mime_type="video/mp4", size_bytes=5,
                    storage_key=f"originals/{asset_id}", duration_seconds=duration,
                    media_metadata={"detected_kind": kind}))
        s.commit()
    return str(asset_id)


def make(env, storage=None, ffmpeg=None):
    Session, queue = env
    return Transcoder(Session, storage or FakeStorage(), queue, PROFILE, timeout=5,
                      ffmpeg=ffmpeg or fake_ffmpeg(), probe=fake_probe)


def run_one(t, queue, task_type, asset_id):
    queue.enqueue("derive", task_type, asset_id)
    t.handle(queue.reserve("derive", 0.1))


def derivatives(Session):
    with Session() as s:
        return s.query(Derivative).all()


def test_thumbnail_ready(env):
    Session, queue = env
    asset_id = add_asset(Session)
    storage, calls = FakeStorage(), []
    run_one(make(env, storage, fake_ffmpeg(calls=calls)), queue, "thumbnail", asset_id)
    [d] = derivatives(Session)
    assert d.kind is DerivativeKind.THUMBNAIL and d.status is DerivativeStatus.READY
    assert (d.format, d.width, d.height, d.size_bytes, d.attempts) == ("jpeg", 320, 180, len(WEB_MP4), 1)
    assert d.storage_key == f"derivatives/{asset_id}/thumbnail.jpg"
    assert storage.objects[d.storage_key][1] == "image/jpeg"
    assert calls[0][:2] == ["-ss", "2.000"]  # 10 % de 20 s
    assert queue.stats("derive") == {"pending": 0, "processing": 0, "failed": 0}


def test_proxy_ready(env):
    Session, queue = env
    asset_id = add_asset(Session)
    storage = FakeStorage()
    run_one(make(env, storage), queue, "proxy", asset_id)
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.READY and d.format == "mp4"
    assert storage.objects[derivative_key(uuid.UUID(asset_id), DerivativeKind.PROXY)][1] == "video/mp4"


def test_rerun_is_idempotent(env):
    Session, queue = env
    asset_id = add_asset(Session)
    storage = FakeStorage()
    t = make(env, storage)
    run_one(t, queue, "thumbnail", asset_id)
    run_one(t, queue, "thumbnail", asset_id)
    [d] = derivatives(Session)
    assert d.attempts == 2 and len(storage.objects) == 1


def test_proxy_not_made_for_image(env):
    Session, queue = env
    asset_id = add_asset(Session, kind="image", duration=None)
    run_one(make(env), queue, "proxy", asset_id)
    assert derivatives(Session) == []
    assert queue.stats("derive") == {"pending": 0, "processing": 0, "failed": 0}


def test_image_thumbnail_has_no_seek(env):
    Session, queue = env
    asset_id = add_asset(Session, kind="image", duration=None)
    calls = []
    run_one(make(env, ffmpeg=fake_ffmpeg(calls=calls)), queue, "thumbnail", asset_id)
    assert calls[0][0] == "-i"


def test_ffmpeg_error_fails_without_retry(env):
    Session, queue = env
    asset_id = add_asset(Session)
    run_one(make(env, ffmpeg=fake_ffmpeg(error=FFmpegError("Invalid data"))), queue, "proxy", asset_id)
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.FAILED and "Invalid data" in d.error
    assert queue.stats("derive") == {"pending": 0, "processing": 0, "failed": 0}


def test_thumbnail_over_limit_fails(env):
    Session, queue = env
    asset_id = add_asset(Session)
    run_one(make(env, ffmpeg=fake_ffmpeg(output=b"x" * PROFILE.max_output_bytes)), queue, "thumbnail", asset_id)
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.FAILED and "MAX_DERIVATIVE_BYTES" in d.error


def test_proxy_has_no_fixed_size_limit(env):
    """MAX_DERIVATIVE_BYTES ne s'applique plus aux proxys : un proxy plus gros que la limite des vignettes réussit ;
    seul plafond passé à FFmpeg (-fs) : l'espace disque libre moins PROXY_MIN_FREE_BYTES."""
    Session, queue = env
    asset_id = add_asset(Session)
    calls = []
    big = WEB_MP4 + b"\0" * PROFILE.max_output_bytes
    t = Transcoder(Session, FakeStorage(), queue, PROFILE, timeout=5, ffmpeg=fake_ffmpeg(output=big, calls=calls),
                   probe=fake_probe, free_bytes=lambda p: 50 * 1024 ** 3, proxy_min_free_bytes=1024 ** 3)
    run_one(t, queue, "proxy", asset_id)
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.READY and d.size_bytes > PROFILE.max_output_bytes
    args = calls[-1]
    assert args[args.index("-fs") + 1] == str(49 * 1024 ** 3)


def test_proxy_refused_when_disk_nearly_full(env):
    """Moins de PROXY_MIN_FREE_BYTES libres : échec clair avant FFmpeg (le disque n'est jamais rempli)."""
    Session, queue = env
    asset_id = add_asset(Session)
    calls = []
    t = Transcoder(Session, FakeStorage(), queue, PROFILE, timeout=5, ffmpeg=fake_ffmpeg(calls=calls), probe=fake_probe,
                   free_bytes=lambda p: 512 * 1024 ** 2, proxy_min_free_bytes=1024 ** 3)
    run_one(t, queue, "proxy", asset_id)
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.FAILED and "espace disque insuffisant" in d.error and not calls


def test_proxy_truncated_at_disk_cap_fails_without_keeping_file(env):
    """FFmpeg s'arrête sans erreur au plafond -fs : le proxy tronqué n'est jamais publié."""
    Session, queue = env
    asset_id = add_asset(Session)
    storage = FakeStorage()
    room = 2048
    t = Transcoder(Session, storage, queue, PROFILE, timeout=5, ffmpeg=fake_ffmpeg(output=b"x" * room), probe=fake_probe,
                   free_bytes=lambda p: 1024 ** 3 + room, proxy_min_free_bytes=1024 ** 3)
    run_one(t, queue, "proxy", asset_id)
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.FAILED and "espace disque" in d.error and not storage.objects


def test_proxy_args_without_disk_cap_have_no_fs():
    assert "-fs" not in proxy_args("/w/source", "/w/proxy.mp4", Profile(max_output_bytes=99))


def test_timeout_retried_then_failed(env):
    Session, queue = env
    asset_id = add_asset(Session)
    t = make(env, ffmpeg=fake_ffmpeg(error=FFmpegTimeout("trop long")))
    run_one(t, queue, "proxy", asset_id)
    assert derivatives(Session)[0].status is DerivativeStatus.PENDING
    t.handle(queue.reserve("derive", 0.1))
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.FAILED and "abandon après 2" in d.error
    assert queue.stats("derive")["failed"] == 1


def test_storage_error_is_retried(env):
    Session, queue = env
    asset_id = add_asset(Session)
    run_one(make(env, storage=FakeStorage(fail_put=True)), queue, "thumbnail", asset_id)
    assert derivatives(Session)[0].status is DerivativeStatus.PENDING
    assert queue.stats("derive")["pending"] == 1


def test_args_are_lists_with_limits():
    args = proxy_args("/w/source", "/w/proxy.mp4", Profile(threads=3, proxy_max_height=480, proxy_max_bytes=99))
    assert "yadif=deint=interlaced,scale=-2:'trunc(min(480,ih)/2)*2'" in args
    assert args[args.index("-c:v") + 1] == "libx264" and args[args.index("-profile:v") + 1] == "high"
    assert args[args.index("-pix_fmt") + 1] == "yuv420p" and args[args.index("-c:a") + 1] == "aac"
    assert args[args.index("-movflags") + 1] == "+faststart" and args[-3:-1] == ["-f", "mp4"]
    assert args[args.index("-threads") + 1] == "3" and args[args.index("-fs") + 1] == "99"
    assert args[-1] == "/w/proxy.mp4"
    assert all(isinstance(a, str) for a in thumbnail_args("/w/source", "/w/t.jpg", Profile(), 1.5))


def test_run_ffmpeg_timeout(monkeypatch):
    def fake_run(cmd, **kw):
        assert "shell" not in kw
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr("mam.transcoder.ffmpeg.subprocess.run", fake_run)
    with pytest.raises(FFmpegTimeout):
        run_ffmpeg(["-i", "x", "y"], 1)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg absent")
def test_real_ffmpeg_thumbnail_and_proxy(env, tmp_path):
    from mam.indexer.probe import run_ffprobe

    src = tmp_path / "src.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=1280x960:rate=10",
                    "-f", "lavfi", "-i", "sine=duration=2", "-shortest", "-pix_fmt", "yuv420p", str(src)],
                   check=True, timeout=60)
    Session, queue = env
    asset_id = add_asset(Session, duration=2.0)
    storage = FakeStorage(source=src.read_bytes())
    profile = Profile(threads=1, thumbnail_width=160, proxy_max_height=240)
    t = Transcoder(Session, storage, queue, profile, timeout=60, probe=run_ffprobe)
    run_one(t, queue, "thumbnail", asset_id)
    run_one(t, queue, "proxy", asset_id)
    dims = {d.kind: (d.status, d.width, d.height) for d in derivatives(Session)}
    assert dims[DerivativeKind.THUMBNAIL] == (DerivativeStatus.READY, 160, 120)
    assert dims[DerivativeKind.PROXY] == (DerivativeStatus.READY, 320, 240)
    proxy = tmp_path / "proxy.mp4"
    proxy.write_bytes(storage.objects[derivative_key(uuid.UUID(asset_id), DerivativeKind.PROXY)][0])
    codecs = {s["codec_type"]: s["codec_name"] for s in run_ffprobe(str(proxy), 30)["streams"]}
    assert codecs == {"video": "h264", "audio": "aac"}


def test_proxy_progress_written_while_processing(env):
    """L'avancement est écrit en base pendant le proxy (par paliers), puis 100 quand il est prêt."""
    Session, queue = env
    asset_id = add_asset(Session)
    seen = []

    def spy_ffmpeg(args, timeout, on_progress=None, duration=None, idle_timeout=None):
        assert duration == 20.0 and on_progress is not None
        for fraction in (0.01, 0.02, 0.30, 0.31, 0.75, 1.0):
            on_progress(fraction)
            with Session() as s:
                seen.append(s.query(Derivative).one().progress)
        with open(args[-1], "wb") as f:
            f.write(WEB_MP4)

    run_one(make(env, ffmpeg=spy_ffmpeg), queue, "proxy", asset_id)
    assert seen[0] == 1 and 30 in seen and 75 in seen and max(seen) == 99  # paliers ; 100 réservé à la fin
    assert seen[1] == 1  # 2 % : moins de 5 points et moins de 2 s → pas d'écriture
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.READY and d.progress == 100


def test_progress_reset_when_requeued(env):
    Session, queue = env
    asset_id = add_asset(Session)
    t = make(env, ffmpeg=fake_ffmpeg(error=FFmpegTimeout("trop long"), progress=[0.5]))
    run_one(t, queue, "proxy", asset_id)
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.PENDING and d.progress is None


def test_thumbnail_has_no_intermediate_progress(env):
    Session, queue = env
    asset_id = add_asset(Session)
    calls = []

    def spy(args, timeout, on_progress=None, duration=None):
        calls.append(on_progress)
        with open(args[-1], "wb") as f:
            f.write(b"x" * 100)

    run_one(make(env, ffmpeg=spy), queue, "thumbnail", asset_id)
    assert calls == [None] and derivatives(Session)[0].progress == 100


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg absent")
def test_real_ffmpeg_reports_progress(tmp_path):
    src, dst = tmp_path / "src.mp4", tmp_path / "proxy.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=3:size=320x240:rate=25",
                    "-pix_fmt", "yuv420p", str(src)], check=True, timeout=60)
    fractions = []
    run_ffmpeg(proxy_args(str(src), str(dst), Profile(threads=1)), 60, on_progress=fractions.append, duration=3.0)
    assert dst.stat().st_size > 0 and fractions and fractions == sorted(fractions) and fractions[-1] > 0.9


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg absent")
def test_real_ffmpeg_progress_errors_and_timeout(tmp_path):
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"pas une video")
    with pytest.raises(FFmpegError):
        run_ffmpeg(proxy_args(str(bad), str(tmp_path / "o.mp4"), Profile()), 30, on_progress=lambda f: None, duration=3.0)
    with pytest.raises(FFmpegTimeout):
        run_ffmpeg(["-f", "lavfi", "-i", "testsrc=duration=60:size=1280x720:rate=30", "-f", "null", "-"], 1,
                   on_progress=lambda f: None, duration=60.0)


def test_real_ffmpeg_thumbnail_falls_back_when_seek_fails(env, tmp_path):
    """MPEG-TS reçu en direct avec une seule image clé (au début) : le saut à 10 % échoue (FFmpeg en erreur) ;
    la vignette est prise sur la première image au lieu de faire échouer le job."""
    from mam.indexer.probe import run_ffprobe

    src = tmp_path / "live.ts"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=4:size=320x240:rate=25",
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "250", "-output_ts_offset", "1.4",
                    "-f", "mpegts", str(src)], check=True, timeout=60)
    Session, queue = env
    asset_id = add_asset(Session, duration=4.0)
    storage = FakeStorage(source=src.read_bytes())
    t = Transcoder(Session, storage, queue, Profile(threads=1, thumbnail_width=160), timeout=60, probe=run_ffprobe)
    run_one(t, queue, "thumbnail", asset_id)
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.READY and (d.width, d.height) == (160, 120)


# --- Proxys toujours H.264 / MP4 lisibles dans un navigateur, indépendants du format pivot ---------------------

def test_proxy_codec_is_always_h264():
    with pytest.raises(ValueError, match="H.264"):
        Profile(proxy_video_codec="libx265")
    with pytest.raises(ValueError, match="PROXY_MAX_HEIGHT"):
        Profile(proxy_max_height=2160)


def test_proxy_args_do_not_depend_on_pivot_setting(env):
    from mam.models import AppSetting
    Session, _ = env
    before = proxy_args("/w/s", "/w/p.mp4", PROFILE)
    with Session() as s:
        s.add(AppSetting(key="pivot", value={"profile": "mov_prores_422", "auto": True}))
        s.commit()
    assert proxy_args("/w/s", "/w/p.mp4", PROFILE) == before


@pytest.mark.parametrize("change, reason", [
    (lambda p: p["format"].update(format_name="mxf"), "conteneur mxf"),
    (lambda p: p["streams"][0].update(codec_name="mpeg2video"), "vidéo mpeg2video"),
    (lambda p: p["streams"][0].update(profile="High 4:2:2"), "profil H.264"),
    (lambda p: p["streams"][0].update(pix_fmt="yuv422p"), "échantillonnage"),
    (lambda p: p["streams"][0].update(height=181), "dimensions impaires"),
    (lambda p: p["streams"][1].update(codec_name="pcm_s24le"), "audio pcm_s24le"),
    (lambda p: p["streams"].pop(0), "aucune piste vidéo"),
    (lambda p: p["streams"].append({"codec_type": "data", "codec_tag_string": "tmcd"}), "piste inattendue"),
])
def test_proxy_not_ready_unless_browser_playable(env, change, reason):
    Session, queue = env
    asset_id = add_asset(Session)
    storage = FakeStorage()

    def probe(path, timeout):
        p = web_probe(path, timeout)
        change(p)
        return p
    t = Transcoder(Session, storage, queue, PROFILE, timeout=5, ffmpeg=fake_ffmpeg(), probe=probe)
    run_one(t, queue, "proxy", asset_id)
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.FAILED and "non lisible dans un navigateur" in d.error and reason in d.error
    assert not storage.objects                      # rien n'est publié comme lisible


def test_proxy_with_index_after_data_is_refused(env, tmp_path):
    from mam.transcoder.ffmpeg import moov_before_mdat
    from web_mp4 import _box
    late = _box(b"ftyp", b"isom\x00\x00\x02\x00") + _box(b"mdat", b"\x00" * 60) + _box(b"moov", b"\x00" * 16)
    (tmp_path / "late.mp4").write_bytes(late)
    (tmp_path / "ok.mp4").write_bytes(WEB_MP4)
    (tmp_path / "cut.mp4").write_bytes(WEB_MP4[:20])
    assert moov_before_mdat(str(tmp_path / "ok.mp4"))
    assert not moov_before_mdat(str(tmp_path / "late.mp4")) and not moov_before_mdat(str(tmp_path / "cut.mp4"))
    Session, queue = env
    asset_id = add_asset(Session)
    run_one(make(env, ffmpeg=fake_ffmpeg(output=late)), queue, "proxy", asset_id)
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.FAILED and "index MP4" in d.error


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg absent")
@pytest.mark.parametrize("source, size, expect", [
    # MXF XDCAM-like : MPEG-2 4:2:2 entrelacé, PCM 24 bits 4 canaux, hauteur impaire après réduction
    (["-f", "lavfi", "-i", "testsrc=duration=2:size=720x481:rate=25", "-f", "lavfi",
      "-i", "sine=duration=2:sample_rate=48000", "-filter_complex", "[1:a]pan=4c|c0=c0|c1=c0|c2=c0|c3=c0[a]",
      "-map", "0:v", "-map", "[a]", "-c:v", "mpeg2video", "-pix_fmt", "yuv422p", "-flags", "+ilme+ildct",
      "-vf", "setfield=tff", "-c:a", "pcm_s24le", "-timecode", "10:00:00:00", "-f", "mxf"], "src.mxf", (480, 480)),
    # ProRes 10 bits sans audio, largeur impaire
    (["-f", "lavfi", "-i", "testsrc=duration=2:size=641x360:rate=30", "-c:v", "prores_ks", "-profile:v", "2",
      "-pix_fmt", "yuv422p10le"], "src.mov", (640, 360)),
])
def test_real_proxy_is_browser_playable_from_pro_sources(env, tmp_path, source, size, expect):
    from mam.indexer.probe import run_ffprobe
    from mam.transcoder.ffmpeg import web_playback_problem
    src = tmp_path / size
    subprocess.run(["ffmpeg", "-v", "error", *source, str(src)], check=True, timeout=60)
    Session, queue = env
    asset_id = add_asset(Session, duration=2.0)
    storage = FakeStorage(source=src.read_bytes())
    t = Transcoder(Session, storage, queue, Profile(threads=1, proxy_max_height=720), timeout=60, probe=run_ffprobe)
    run_one(t, queue, "proxy", asset_id)
    [d] = [x for x in derivatives(Session) if x.kind is DerivativeKind.PROXY]     # la forme d'onde est relevée en même temps
    assert d.status is DerivativeStatus.READY, d.error
    out = tmp_path / "proxy.mp4"
    out.write_bytes(storage.objects[derivative_key(uuid.UUID(asset_id), DerivativeKind.PROXY)][0])
    info = run_ffprobe(str(out), 30)
    assert web_playback_problem(info, str(out)) is None
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (v["codec_name"], v["profile"], v["pix_fmt"]) == ("h264", "High", "yuv420p")
    assert (v["width"] % 2, v["height"] % 2) == (0, 0) and v.get("field_order", "progressive") == "progressive"
    assert {s["codec_type"] for s in info["streams"]} <= {"video", "audio"}     # pas de piste timecode « tmcd »
    audio = [s for s in info["streams"] if s["codec_type"] == "audio"]
    assert all((a["codec_name"], a["channels"], a["sample_rate"]) == ("aac", 2, "48000") for a in audio)


def test_default_proxy_profile_is_sd():
    """Proxys en définition standard : 576 lignes au plus (réglage par défaut et profil par défaut), le proxy en direct
    aussi (réutilisable) ; ni la vignette ni le format pivot ne changent."""
    from mam import live
    from mam.config import Settings
    assert Settings().proxy_max_height == 576 and Profile().proxy_max_height == 576
    vf = proxy_args("/w/s", "/w/p.mp4", Profile())
    assert "min(576,ih)" in vf[vf.index("-vf") + 1]
    lv = live.live_args("/i/stream.ts", "/w/j", Profile(), 20)
    assert "min(576,ih)" in lv[lv.index("-vf") + 1]
    assert Profile().thumbnail_width == 320


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg absent")
@pytest.mark.parametrize("size,expect", [("1920x1080", (1024, 576)),     # HD 16:9 → SD 16:9 (pixels carrés)
                                         ("1280x720", (1024, 576)),
                                         ("640x480", (640, 480))])       # déjà SD : jamais agrandi
def test_real_proxy_is_sd_and_original_untouched(env, tmp_path, size, expect):
    from mam.indexer.probe import run_ffprobe
    src = tmp_path / f"src-{size}.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc=duration=2:size={size}:rate=25",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src)], check=True, timeout=60)
    Session, queue = env
    asset_id = add_asset(Session, duration=2.0)
    original = src.read_bytes()
    storage = FakeStorage(source=original)
    t = Transcoder(Session, storage, queue, Profile(threads=1), timeout=60, probe=run_ffprobe)   # profil par défaut
    run_one(t, queue, "proxy", asset_id)
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.READY, d.error
    out = tmp_path / "proxy.mp4"
    out.write_bytes(storage.objects[derivative_key(uuid.UUID(asset_id), DerivativeKind.PROXY)][0])
    v = next(s for s in run_ffprobe(str(out), 30)["streams"] if s["codec_type"] == "video")
    assert (v["width"], v["height"]) == expect and (d.width, d.height) == expect
    assert storage.source == original                                  # l'original n'est jamais modifié
    assert all(k.startswith("derivatives/") for k in storage.objects)  # seules des clés de dérivés sont écrites


# --- Forme d'onde (crêtes audio du lecteur) ------------------------------------------------------------------------

def _set_streams(Session, asset_id, streams):
    with Session() as s:
        a = s.get(Asset, uuid.UUID(asset_id))
        a.media_metadata = {**a.media_metadata, "streams": streams}
        s.commit()


def test_waveform_waits_for_ready_proxy(env):
    """Sans proxy prêt : aucune ligne créée (pas de job fantôme), la fin du proxy la relancera."""
    Session, queue = env
    asset_id = add_asset(Session)
    calls = []
    run_one(make(env, ffmpeg=fake_ffmpeg(calls=calls)), queue, "waveform", asset_id)
    assert derivatives(Session) == [] and calls == []


def test_proxy_ready_requests_waveform_once(env):
    Session, queue = env
    asset_id = add_asset(Session)
    t = make(env)
    run_one(t, queue, "proxy", asset_id)
    assert queue.stats("derive")["pending"] == 1
    task = queue.reserve("derive", 0.1)
    assert (task.type, task.asset_id) == ("waveform", asset_id)
    queue.enqueue("derive", "waveform", asset_id)          # anti-doublon : tâche identique déjà prise
    t.handle(task)
    kinds = {d.kind: d.status for d in derivatives(Session)}
    assert kinds[DerivativeKind.WAVEFORM] is DerivativeStatus.READY


def test_waveform_measured_while_encoding_the_proxy(env):
    """Crêtes relevées par l'encodage du proxy : forme d'onde prête sans second FFmpeg. Source muette : pas demandées."""
    import json
    Session, queue = env
    text = "frame:0    pts:0       pts_time:0\nlavfi.astats.1.Peak_level=-6.4\nlavfi.astats.2.Peak_level=-20\n"
    calls = []

    def ffmpeg(args, timeout, **kw):
        calls.append(args)
        graph = next((a for a in args if "ametadata" in a), None)
        if graph:
            with open(graph.split("file=")[1], "w") as f:
                f.write(text)
        with open(args[-1], "wb") as f:
            f.write(WEB_MP4)
    storage = FakeStorage()
    asset_id = add_asset(Session)
    run_one(make(env, storage, ffmpeg), queue, "proxy", asset_id)
    assert len(calls) == 1 and queue.stats("derive")["pending"] == 0
    w = next(d for d in derivatives(Session) if d.kind is DerivativeKind.WAVEFORM)
    body = storage.objects[f"derivatives/{asset_id}/waveform.json"][0]
    assert w.status is DerivativeStatus.READY and w.size_bytes == len(body) and json.loads(body)["peaks"] == [[-6], [-20]]

    calls.clear()
    t = make(env, storage, ffmpeg)
    t.probe = lambda path, timeout: {"streams": [{"codec_type": "video"}]}
    t._job.peaks = ("/work/peaks.txt", 0.1)
    assert t._peaks_for("source") is None


def test_only_deposited_media_get_the_head_start(env):
    """Média déposé : avant les briques ; subclip : à son tour (constaté en test de charge, les workflows attendaient)."""
    from mam.transcoder import remote
    Session, queue = env
    asset_id, seen = add_asset(Session), []
    base = fake_ffmpeg()

    def ffmpeg(args, timeout, **kw):
        seen.append(remote._turn_fields().get("first"))
        base(args, timeout)
    t = make(env, ffmpeg=ffmpeg)
    run_one(t, queue, "proxy", asset_id)
    t._job.first = False
    with contextlib.suppress(Exception):
        t._ff("proxy", ["-i", "a", "/dev/null"], 5)
    assert seen[0] is True and seen[-1] is False


def test_waveform_without_audio_is_empty_and_ready(env):
    """Vidéo muette : forme d'onde vide (0 canal), prête, sans FFmpeg ni nouvel essai."""
    import json
    Session, queue = env
    asset_id = add_asset(Session)
    _set_streams(Session, asset_id, [{"codec_type": "video"}])
    storage = FakeStorage()
    run_one(make(env, storage), queue, "proxy", asset_id)
    calls = []
    t = make(env, storage, fake_ffmpeg(calls=calls))
    t.handle(queue.reserve("derive", 0.1))
    [w] = [d for d in derivatives(Session) if d.kind is DerivativeKind.WAVEFORM]
    assert w.status is DerivativeStatus.READY and w.format == "json" and calls == []
    body, ctype = storage.objects[f"derivatives/{asset_id}/waveform.json"]
    assert ctype == "application/json" and json.loads(body)["channels"] == 0


def test_parse_waveform_handles_silence_and_channels():
    from mam.transcoder.ffmpeg import parse_waveform
    text = ("frame:0    pts:0       pts_time:0\nlavfi.astats.1.Peak_level=-6.4\nlavfi.astats.2.Peak_level=-inf\n"
            "frame:1    pts:4800    pts_time:0.1\nlavfi.astats.1.Peak_level=0.2\nlavfi.astats.2.Peak_level=-120\n"
            "lavfi.astats.Overall.Peak_level=0\n")
    w = parse_waveform(text, 0.1, 0.2)
    assert (w["channels"], w["peaks"], w["bucket"]) == (2, [[-6, 0], [-90, -90]], 0.1)
    assert parse_waveform("", 0.1, None)["channels"] == 0


def test_waveform_bucket_bounded_for_long_media():
    from mam.transcoder.ffmpeg import WAVEFORM_MAX_POINTS, waveform_bucket
    assert waveform_bucket(60) == 0.1 and waveform_bucket(None) == 0.1
    assert 10 * 3600 / waveform_bucket(10 * 3600) == WAVEFORM_MAX_POINTS


def test_waveform_args_are_separate_arguments():
    from mam.transcoder.ffmpeg import waveform_args
    args = waveform_args("/work/j/proxy.mp4", "/work/j/peaks.txt", 0.1)
    assert args[:4] == ["-i", "/work/j/proxy.mp4", "-map", "0:a:0"] and args[-3:] == ["-f", "null", "-"]
    assert "asetnsamples=n=4800" in args[args.index("-af") + 1] and "file=/work/j/peaks.txt" in args[args.index("-af") + 1]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg absent")
def test_real_ffmpeg_waveform(env, tmp_path):
    """Proxy réel (stéréo : gauche fort, droite faible, puis silence) → crêtes par canal, 10 par seconde."""
    import json
    from mam.indexer.probe import run_ffprobe
    src = tmp_path / "src.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=3:size=320x240:rate=10",
                    "-f", "lavfi", "-i", "sine=f=440:d=2,volume=0.5,apad=whole_dur=3",
                    "-f", "lavfi", "-i", "sine=f=220:d=2,volume=0.05,apad=whole_dur=3",
                    "-filter_complex", "[1][2]amerge=inputs=2[a]", "-map", "0:v", "-map", "[a]",
                    "-pix_fmt", "yuv420p", "-t", "3", str(src)], check=True, timeout=60)
    Session, queue = env
    asset_id = add_asset(Session, duration=3.0)
    _set_streams(Session, asset_id, [{"codec_type": "video"}, {"codec_type": "audio", "channels": 2}])
    storage = FakeStorage(source=src.read_bytes())
    t = Transcoder(Session, storage, queue, Profile(threads=1, proxy_max_height=240), timeout=60, probe=run_ffprobe)
    run_one(t, queue, "proxy", asset_id)
    assert queue.stats("derive")["pending"] == 0             # relevée pendant l'encodage : aucun FFmpeg de plus
    key = f"derivatives/{asset_id}/waveform.json"
    w = json.loads(storage.objects.pop(key)[0])
    assert w["channels"] == 2 and w["bucket"] == 0.1
    queue.enqueue("derive", "waveform", asset_id)            # calcul depuis le proxy (relance) : même résultat
    t.handle(queue.reserve("derive", 0.1))
    again = json.loads(storage.objects[key][0])
    assert abs(len(again["peaks"][0]) - len(w["peaks"][0])) <= 1
    assert all(abs(a - b) <= 3 for a, b in zip(again["peaks"][0][2:18], w["peaks"][0][2:18], strict=True))
    left, right = w["peaks"]
    assert 28 <= len(left) <= 31 and len(left) == len(right)
    # Sinus de lavfi à 1/8 de pleine échelle (-18 dBFS) : × 0,5 ≈ -24 dBFS ; × 0,05 ≈ -44 dBFS.
    assert -27 <= max(left[2:18]) <= -21
    assert -47 <= max(right[2:18]) <= -41
    assert max(left[23:]) <= -60                             # silence final


@pytest.mark.parametrize("name, shown", [("worker-1", "worker-1"), ("", "local")])      # Compose : pas de nom de nœud
def test_worker_that_did_the_job_is_recorded(env, monkeypatch, name, shown):
    Session, queue = env
    asset_id = add_asset(Session)
    monkeypatch.setenv("MAM_NODE", name)
    run_one(make(env, ffmpeg=fake_ffmpeg()), queue, "thumbnail", asset_id)
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.READY and d.node == shown


def test_full_launcher_makes_the_task_wait_for_a_place_without_using_its_attempts(env):
    """Lanceur plein (429) : la tâche attend une place (vignette, proxy, forme d'onde) au lieu d'épuiser ses 3
    tentatives en une seconde ; au-delà de l'attente maximale, échec passager habituel."""
    from mam.transcoder.remote import LauncherBusy
    Session, queue = env
    asset_id = add_asset(Session)
    busy = [LauncherBusy("capacité atteinte (4 conteneurs)")] * 4
    ok = fake_ffmpeg()

    def ffmpeg(args, timeout, **kw):
        if busy:
            raise busy.pop()
        return ok(args, timeout, **kw)

    t = make(env, ffmpeg=ffmpeg)
    waits = []
    t.sleep = waits.append
    run_one(t, queue, "thumbnail", asset_id)
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.READY and d.attempts == 1 and len(waits) == 4 and waits[0] == 2.0
    t = make(env, ffmpeg=lambda *a, **k: (_ for _ in ()).throw(LauncherBusy("plein")))
    t.busy_wait_seconds, t.sleep = 0, lambda s: None
    asset2 = add_asset(Session)
    run_one(t, queue, "thumbnail", asset2)
    assert [x for x in derivatives(Session) if str(x.asset_id) == asset2][0].status is DerivativeStatus.PENDING   # nouvel essai prévu


def test_waiting_for_a_place_is_shown_and_follows_the_priority(env):
    """« En attente d'une place » pendant l'attente seulement ; la priorité changée entre deux essais est prise en compte."""
    from mam.transcoder import remote
    Session, queue = env
    asset_id = add_asset(Session)
    seen, ok = [], fake_ffmpeg()

    def ffmpeg(args, timeout, **kw):
        fields = remote._turn_fields()
        seen.append((fields["waiter"], fields["priority"], derivatives(Session)[0].waiting))
        if len(seen) < 3:
            raise remote.LauncherBusy("plein", next_in_line=len(seen) == 2)
        remote._turn_started()
        seen.append(derivatives(Session)[0].waiting)
        return ok(args, timeout, **kw)

    def sleep(seconds):
        waits.append(seconds)
        with Session() as s:
            s.scalars(select(Derivative)).one().priority = 3
            s.commit()
    waits, t = [], make(env, ffmpeg=ffmpeg)
    t.sleep = sleep
    run_one(t, queue, "thumbnail", asset_id)
    assert [x[1:] for x in seen[:3]] == [(0, False), (3, True), (3, True)] and seen[3] is False
    assert len({x[0] for x in seen[:3]}) == 1 and waits == [2.0, 0.5]
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.READY and not d.waiting and remote._turn_fields() == {}


def test_media_deleted_during_the_render_leaves_no_file_behind(env):
    Session, queue = env
    asset_id = add_asset(Session)
    ok = fake_ffmpeg()

    def ffmpeg(args, timeout, **kw):
        ok(args, timeout, **kw)
        with Session() as s:                            # suppression du média pendant le calcul
            s.delete(s.get(Asset, uuid.UUID(asset_id)))
            s.commit()

    class Storage(FakeStorage):
        def delete(self, key):
            self.objects.pop(key, None)

    storage = Storage()
    run_one(make(env, storage, ffmpeg), queue, "thumbnail", asset_id)
    assert storage.objects == {}
    assert queue.stats("derive") == {"pending": 0, "processing": 0, "failed": 0}


def test_proxy_checked_against_the_real_file_duration_not_a_stale_one(env):
    """Fichier de l'asset remplacé par un extrait (workflow sur un subclip) avant la réindexation : la fiche dit encore
    30 s, le fichier en fait 19,8. Le proxy complet de ce fichier est accepté (il était refusé « incomplet » par tous
    les encodeurs, et NVENC désactivé à tort)."""
    Session, queue = env
    asset_id = add_asset(Session, duration=30.0)

    def probe(path, timeout):
        info = web_probe(path, timeout)
        info["format"]["duration"] = "19.8"
        return info
    Session_, _ = env
    t = Transcoder(Session_, FakeStorage(), queue, PROFILE, timeout=5, ffmpeg=fake_ffmpeg(), probe=probe)
    run_one(t, queue, "proxy", asset_id)
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.READY, d.error


def test_media_deleted_while_the_task_fails_is_not_an_error(env, caplog):
    """Constaté au test de charge : le média supprimé pendant sa vignette donnait un échec, un nouvel essai et
    « PostgreSQL injoignable » dans les journaux."""
    Session, queue = env
    asset_id = add_asset(Session)

    def ffmpeg(args, timeout, **kw):
        with Session() as s:
            s.delete(s.get(Asset, uuid.UUID(asset_id)))
            s.commit()
        raise StorageError("fichier disparu")

    with caplog.at_level("INFO"):
        run_one(make(env, FakeStorage(), ffmpeg), queue, "thumbnail", asset_id)
    assert queue.stats("derive") == {"pending": 0, "processing": 0, "failed": 0}
    assert [r for r in caplog.records if r.levelname in ("WARNING", "ERROR")] == []


def test_thumbnail_and_proxy_share_one_copy_of_the_source(env, tmp_path):
    from mam.workflows.source_cache import SourceCache
    Session, queue = env
    reads = []

    class Shared(FakeStorage):
        def version(self, key):
            return "etag", len(self.source)

        def download(self, key, fileobj):
            reads.append(key)
            super().download(key, fileobj)
    aid = add_asset(Session)
    t = Transcoder(Session, Shared(), queue, PROFILE, ffmpeg=fake_ffmpeg(), probe=fake_probe)
    t.source_cache = SourceCache(str(tmp_path), 1000, min_bytes=1, free_bytes=lambda p: 10 ** 15)
    t.process(str(aid), DerivativeKind.THUMBNAIL)
    t.process(str(aid), DerivativeKind.PROXY)
    assert len(reads) == 1
    with Session() as db:
        assert {d.status for d in db.scalars(select(Derivative))} == {DerivativeStatus.READY}


def test_subclip_child_reads_only_its_segment(env):
    """Média enfant : proxy lu entre les deux points de l'original du parent, vignette prise dans l'extrait."""
    from mam.models import AssetStatus, Subclip
    from mam.subclips import create_child
    Session, queue = env
    parent_id = add_asset(Session, duration=100.0)
    with Session() as s:
        parent = s.get(Asset, uuid.UUID(parent_id))
        parent.status = AssetStatus.INDEXED
        clip = Subclip(asset_id=parent.id, title="c", tc_in=30, tc_out=50)
        s.add(clip)
        s.flush()
        child_id = str(create_child(s, parent, clip).id)
        s.commit()
        s.add(Derivative(asset_id=parent.id, kind=DerivativeKind.PROXY, status=DerivativeStatus.FAILED, format="mp4", storage_key="d/p"))
        s.commit()                                                  # proxy du parent en échec : l'original est lu
    calls = []
    t = make(env, ffmpeg=fake_ffmpeg(calls=calls))
    t.process(child_id, DerivativeKind("proxy"))
    args = calls[-1]
    i = args.index("-i")
    assert args[i - 4:i] == ["-ss", "30.000", "-to", "50.000"]
    t.process(child_id, DerivativeKind("thumbnail"))
    assert calls[-1][:2] == ["-ss", "32.000"]                      # 10 % de l'extrait, compté depuis son début
    t.process(parent_id, DerivativeKind("proxy"))                          # le parent, traité ensuite par le même fil : entier
    assert "-ss" not in calls[-1]
    t.process(child_id, DerivativeKind("pivot"))
    assert not [d for d in derivatives(Session) if d.kind is DerivativeKind.PIVOT]


def test_subclip_is_cut_from_its_parent_proxy(env, monkeypatch):
    """Le proxy et la vignette d'un subclip attendent le proxy du média d'origine, puis sont découpés dedans : l'original n'est
    jamais relu ; proxy du parent inutilisable : repli sur l'original."""
    from mam import subclips
    from mam.models import AssetStatus, Subclip
    from mam.reconcile import reconcile
    Session, queue = env
    parent_id = add_asset(Session, duration=100.0)
    with Session() as s:
        parent = s.get(Asset, uuid.UUID(parent_id))
        parent.status = AssetStatus.INDEXED
        clip = Subclip(asset_id=parent.id, title="c", tc_in=30, tc_out=50)
        s.add(clip)
        s.flush()
        child_id = str(subclips.create_child(s, parent, clip).id)
        s.commit()
        original = parent.storage_key
    calls, asked, read = [], [], []
    t = make(env, ffmpeg=fake_ffmpeg(calls=calls))
    copy = t._copy_source
    monkeypatch.setattr(t, "_copy_source", lambda key, dst: (read.append(key), copy(original, dst)))
    monkeypatch.setattr(queue, "enqueue", lambda q, kind, aid, **kw: asked.append((kind, aid)) or True)
    for kind in ("proxy", "thumbnail"):
        t.process(child_id, DerivativeKind(kind))
    assert calls == [] and derivatives(Session) == []               # rien d'encodé, aucune place FFmpeg prise
    with Session() as s:
        s.execute(update(Asset).values(updated_at=datetime(2020, 1, 1, tzinfo=timezone.utc)))
        s.commit()
        reconcile(s, queue, 60)
    assert child_id not in {aid for _, aid in asked}                # il attend : pas une tâche perdue
    t.process(parent_id, DerivativeKind("proxy"))
    assert {("proxy", child_id), ("thumbnail", child_id)} <= set(asked)
    read.clear()
    t.process(child_id, DerivativeKind("proxy"))
    args = calls[-1]
    assert args[args.index("-i") - 4:args.index("-i")] == ["-ss", "30.000", "-to", "50.000"]
    t.process(child_id, DerivativeKind("thumbnail"))
    assert calls[-1][:2] == ["-ss", "32.000"]
    with Session() as s:
        proxy_key = s.scalar(select(Derivative.storage_key).where(Derivative.asset_id == uuid.UUID(parent_id), Derivative.kind == DerivativeKind.PROXY))
        assert read == [proxy_key, proxy_key] and subclips.waiting_children(s, s.get(Asset, uuid.UUID(parent_id))) == []

    def broken(key, dst):
        read.append(key)
        if key == proxy_key:
            raise OSError("illisible")
        copy(original, dst)
    monkeypatch.setattr(t, "_copy_source", broken)
    read.clear()
    t.process(child_id, DerivativeKind("proxy"))
    assert read == [proxy_key, original]
