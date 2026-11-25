import shutil
import subprocess
import uuid

import fakeredis
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from mam.db import Base
from mam.indexer import probe as probe_mod
from mam.indexer.probe import ProbeError, ProbeTimeout, run_ffprobe, summarize
from mam.indexer.worker import Indexer
from mam.models import Asset, AssetStatus
from mam.queue import TaskQueue
from mam.storage import StorageError

VIDEO_PROBE = {
    "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "12.5", "bit_rate": "800000"},
    "streams": [
        {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080},
        {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2},
    ],
}


class FakeStorage:
    def __init__(self, fail=False):
        self.fail = fail

    def download(self, key, fileobj):
        if self.fail:
            raise StorageError("down")
        fileobj.write(b"data")


@pytest.fixture
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    queue = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 2, 60, 3600)
    return Session, queue


def add_asset(Session, mime="video/mp4"):
    asset_id = uuid.uuid4()
    with Session() as s:
        s.add(Asset(id=asset_id, title="t", filename="f", mime_type=mime, size_bytes=4, storage_key=f"originals/{asset_id}"))
        s.commit()
    return str(asset_id)


def run_one(indexer, queue, asset_id):
    queue.enqueue("index", "index", asset_id)
    indexer.handle(queue.reserve("index", 0.1))


def load(Session, asset_id):
    with Session() as s:
        return s.get(Asset, uuid.UUID(asset_id))


def test_video_indexed_with_duration(env):
    Session, queue = env
    asset_id = add_asset(Session)
    run_one(Indexer(Session, FakeStorage(), queue, probe=lambda p, t: VIDEO_PROBE), queue, asset_id)
    asset = load(Session, asset_id)
    assert asset.status is AssetStatus.INDEXED
    assert asset.duration_seconds == 12.5
    assert asset.media_metadata["detected_kind"] == "video"
    assert asset.media_metadata["type_mismatch"] is False
    assert asset.media_metadata["streams"][0]["width"] == 1920
    assert queue.stats("index") == {"pending": 0, "processing": 0, "failed": 0}


def test_non_media_type_indexed_without_ffprobe(env):
    Session, queue = env
    asset_id = add_asset(Session, mime="application/pdf")

    def no_probe(*_):
        raise AssertionError("ffprobe ne doit pas être appelé")

    run_one(Indexer(Session, FakeStorage(), queue, probe=no_probe), queue, asset_id)
    asset = load(Session, asset_id)
    assert asset.status is AssetStatus.INDEXED and asset.duration_seconds is None
    assert asset.media_metadata["mime_type"] == "application/pdf"


def test_unreadable_media_fails_without_retry(env):
    Session, queue = env
    asset_id = add_asset(Session)

    def bad(*_):
        raise ProbeError("Invalid data found when processing input")

    run_one(Indexer(Session, FakeStorage(), queue, probe=bad), queue, asset_id)
    asset = load(Session, asset_id)
    assert asset.status is AssetStatus.FAILED and "Invalid data" in asset.error
    assert queue.stats("index") == {"pending": 0, "processing": 0, "failed": 0}  # file non bloquée


def test_transient_error_retried_then_failed(env):
    Session, queue = env
    asset_id = add_asset(Session)
    indexer = Indexer(Session, FakeStorage(fail=True), queue, probe=lambda p, t: VIDEO_PROBE)
    run_one(indexer, queue, asset_id)
    assert load(Session, asset_id).status is AssetStatus.PENDING
    indexer.handle(queue.reserve("index", 0.1))  # 2e et dernière tentative
    asset = load(Session, asset_id)
    assert asset.status is AssetStatus.FAILED and "abandon après 2" in asset.error
    assert queue.stats("index")["failed"] == 1


def test_probe_timeout_is_retried(env):
    Session, queue = env
    asset_id = add_asset(Session)

    def slow(*_):
        raise ProbeTimeout("trop long")

    run_one(Indexer(Session, FakeStorage(), queue, probe=slow), queue, asset_id)
    assert load(Session, asset_id).status is AssetStatus.PENDING
    assert queue.stats("index")["pending"] == 1


def test_reindex_is_idempotent(env):
    Session, queue = env
    asset_id = add_asset(Session)
    indexer = Indexer(Session, FakeStorage(), queue, probe=lambda p, t: VIDEO_PROBE)
    run_one(indexer, queue, asset_id)
    run_one(indexer, queue, asset_id)
    with Session() as s:
        assert s.query(Asset).count() == 1
    assert load(Session, asset_id).duration_seconds == 12.5


def test_missing_asset_is_acked(env):
    Session, queue = env
    run_one(Indexer(Session, FakeStorage(), queue, probe=lambda p, t: VIDEO_PROBE), queue, str(uuid.uuid4()))
    assert queue.stats("index") == {"pending": 0, "processing": 0, "failed": 0}


def test_summarize_image_has_no_duration():
    kind, duration, meta = summarize({
        "format": {"format_name": "png_pipe", "duration": "0.04"},
        "streams": [{"codec_type": "video", "codec_name": "png", "width": 10, "height": 10}],
    })
    assert (kind, duration) == ("image", None)


def test_run_ffprobe_uses_argument_list(monkeypatch):
    calls = {}

    def fake_run(cmd, **kw):
        calls["cmd"], calls["kw"] = cmd, kw
        return subprocess.CompletedProcess(cmd, 0, b'{"format": {}, "streams": []}', b"")

    monkeypatch.setattr(probe_mod.subprocess, "run", fake_run)
    run_ffprobe("/tmp/x; rm -rf /", 7)
    assert calls["cmd"][-1] == "/tmp/x; rm -rf /"
    assert "shell" not in calls["kw"] and calls["kw"]["timeout"] == 7


def test_run_ffprobe_timeout(monkeypatch):
    def fake_run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(probe_mod.subprocess, "run", fake_run)
    with pytest.raises(ProbeTimeout):
        run_ffprobe("/tmp/x", 1)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg absent")
def test_real_ffprobe_on_generated_video(tmp_path):
    path = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=160x120:rate=10",
                    "-pix_fmt", "yuv420p", str(path)], check=True, timeout=60)
    kind, duration, meta = summarize(run_ffprobe(str(path), 30))
    assert kind == "video" and duration == pytest.approx(2.0, abs=0.2)
    with pytest.raises(ProbeError):
        bad = tmp_path / "bad.mp4"
        bad.write_bytes(b"not a video")
        run_ffprobe(str(bad), 30)


def test_video_enqueues_thumbnail_and_proxy(env):
    Session, queue = env
    asset_id = add_asset(Session)
    run_one(Indexer(Session, FakeStorage(), queue, probe=lambda p, t: VIDEO_PROBE), queue, asset_id)
    types = {queue.reserve("derive", 0.1).type for _ in range(2)}
    assert types == {"thumbnail", "proxy"}


def test_non_media_enqueues_no_derivative(env):
    Session, queue = env
    asset_id = add_asset(Session, mime="application/pdf")
    run_one(Indexer(Session, FakeStorage(), queue), queue, asset_id)
    assert queue.stats("derive")["pending"] == 0
