import os
import shutil
import subprocess
import uuid

import fakeredis
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from mam.db import Base
from mam.models import Asset, Derivative, DerivativeKind, DerivativeStatus
from mam.queue import TaskQueue
from mam.storage import StorageError
from mam.transcoder.ffmpeg import FFmpegError, FFmpegTimeout, Profile, proxy_args, run_ffmpeg, thumbnail_args
from mam.transcoder.worker import Transcoder, derivative_key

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


def fake_ffmpeg(output=b"x" * 100, calls=None, error=None, progress=None):
    def run(args, timeout, on_progress=None, duration=None):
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
    return {"streams": [{"codec_type": "video", "width": 320, "height": 180}]}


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
    assert (d.format, d.width, d.height, d.size_bytes, d.attempts) == ("jpeg", 320, 180, 100, 1)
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


def test_output_over_limit_fails(env):
    Session, queue = env
    asset_id = add_asset(Session)
    run_one(make(env, ffmpeg=fake_ffmpeg(output=b"x" * PROFILE.max_output_bytes)), queue, "proxy", asset_id)
    [d] = derivatives(Session)
    assert d.status is DerivativeStatus.FAILED and "MAX_DERIVATIVE_BYTES" in d.error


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
    args = proxy_args("/w/source", "/w/proxy.mp4", Profile(threads=3, proxy_max_height=480, max_output_bytes=99))
    assert "scale=-2:'min(480,ih)'" in args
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

    def spy_ffmpeg(args, timeout, on_progress=None, duration=None):
        assert duration == 20.0 and on_progress is not None
        for fraction in (0.01, 0.02, 0.30, 0.31, 0.75, 1.0):
            on_progress(fraction)
            with Session() as s:
                seen.append(s.query(Derivative).one().progress)
        with open(args[-1], "wb") as f:
            f.write(b"x" * 100)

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
