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
    def broken(*_):
        raise RuntimeError("erreur passagère")
    indexer = Indexer(Session, FakeStorage(), queue, probe=broken)
    run_one(indexer, queue, asset_id)
    assert load(Session, asset_id).status is AssetStatus.PENDING
    indexer.handle(queue.reserve("index", 0.1))  # 2e et dernière tentative
    asset = load(Session, asset_id)
    assert asset.status is AssetStatus.FAILED and "abandon après 2" in asset.error
    assert queue.stats("index")["failed"] == 1


def test_storage_down_is_not_a_failure(env):
    """MinIO arrêté plus longtemps que tous les essais : le média attend, puis est indexé."""
    Session, queue = env
    asset_id = add_asset(Session)
    storage = FakeStorage(fail=True)
    indexer = Indexer(Session, storage, queue, probe=lambda p, t: VIDEO_PROBE)
    run_one(indexer, queue, asset_id)
    for _ in range(5):
        indexer.handle(queue.reserve("index", 0.1))
    assert load(Session, asset_id).status is AssetStatus.PENDING and queue.outage.is_set()
    storage.fail = False
    indexer.handle(queue.reserve("index", 0.1))
    assert load(Session, asset_id).status is AssetStatus.INDEXED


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
    assert calls["cmd"][-1] == "file:/tmp/x; rm -rf /"                  # argument séparé, jamais de shell
    assert calls["cmd"][calls["cmd"].index("-protocol_whitelist") + 1] == "file"
    assert "shell" not in calls["kw"] and calls["kw"]["timeout"] == 7


def test_run_ffprobe_on_signed_url_hides_it_in_errors(monkeypatch):
    url = "https://minio:9000/media/originals/x?X-Amz-Signature=secret123&X-Amz-Credential=cle"
    calls = {}

    def fake_run(cmd, **kw):
        calls["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 1, b"", f"[https @ 0x1] HTTP error 403 Forbidden\n{url}: Server returned 403".encode())

    monkeypatch.setattr(probe_mod.subprocess, "run", fake_run)
    with pytest.raises(probe_mod.ProbeError) as err:
        run_ffprobe(url, 7)
    assert "secret123" not in str(err.value) and "X-Amz" not in str(err.value) and "<stockage objet>" in str(err.value)
    assert calls["cmd"][calls["cmd"].index("-protocol_whitelist") + 1] == "http,https,tcp,tls,crypto"
    assert calls["cmd"][-1] == url and "-rw_timeout" in calls["cmd"]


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


# --- Lecture en place (sans copie complète de l'original) -------------------------------------------------

class InPlaceStorage(FakeStorage):
    def __init__(self, source="https://s3/obj?sig=x", fail_source=False):
        super().__init__()
        self.source, self.fail_source, self.downloads = source, fail_source, 0

    def probe_source(self, key, expires=300):
        if self.fail_source:
            raise StorageError("url indisponible")
        return self.source

    def download(self, key, fileobj):
        self.downloads += 1
        super().download(key, fileobj)


def test_probe_reads_original_in_place_without_download(env):
    Session, queue = env
    asset_id = add_asset(Session)
    storage, seen = InPlaceStorage(), []
    run_one(Indexer(Session, storage, queue, probe=lambda p, t: seen.append(p) or VIDEO_PROBE), queue, asset_id)
    assert load(Session, asset_id).status is AssetStatus.INDEXED
    assert seen == ["https://s3/obj?sig=x"] and storage.downloads == 0           # aucune copie de l'original


def test_in_place_failure_falls_back_to_full_copy_and_never_fails_on_network(env):
    Session, queue = env
    asset_id = add_asset(Session)
    storage, seen = InPlaceStorage(), []

    def probe(p, t):
        seen.append(p)
        if p.startswith("https://"):
            raise ProbeError("HTTP error 403 Forbidden")                         # URL expirée, réseau…
        return VIDEO_PROBE
    run_one(Indexer(Session, storage, queue, probe=probe), queue, asset_id)
    assert load(Session, asset_id).status is AssetStatus.INDEXED                # pas d'échec définitif
    assert storage.downloads == 1 and len(seen) == 2
    asset_id2 = add_asset(Session)
    storage2 = InPlaceStorage(fail_source=True)
    run_one(Indexer(Session, storage2, queue, probe=lambda p, t: VIDEO_PROBE), queue, asset_id2)
    assert load(Session, asset_id2).status is AssetStatus.INDEXED and storage2.downloads == 1


def test_unreadable_format_still_decided_by_local_probe(env):
    Session, queue = env
    asset_id = add_asset(Session)

    def bad(p, t):
        raise ProbeError("Invalid data found when processing input")
    storage = InPlaceStorage()
    run_one(Indexer(Session, storage, queue, probe=bad), queue, asset_id)
    asset = load(Session, asset_id)
    assert asset.status is AssetStatus.FAILED and "Invalid data" in asset.error and storage.downloads == 1


def test_routing_storage_probe_source_is_mounted_path(tmp_path):
    from mam.storage import ObjectNotFound
    from mam.storages.files import RoutingStorage, external_key, mount_dir
    sid = uuid.uuid4()
    root = tmp_path / "mnt"
    d = mount_dir(str(root), sid)
    os.makedirs(os.path.join(d, "Rushes"))
    open(os.path.join(d, "Rushes", "a: b.mxf"), "wb").write(b"x")

    class S3:
        def probe_source(self, key, expires=300):
            return f"https://s3/{key}?sig"
    rs = RoutingStorage(S3(), str(root), require_mount=False)
    assert rs.probe_source(external_key(sid, "Rushes/a: b.mxf")) == os.path.join(d, "Rushes", "a: b.mxf")
    assert rs.probe_source("originals/x") == "https://s3/originals/x?sig"
    with pytest.raises(ObjectNotFound):
        rs.probe_source(external_key(sid, "Rushes/absent.mxf"))


@pytest.mark.skipif(not shutil.which("ffprobe"), reason="ffprobe absent")
def test_real_ffprobe_on_name_with_colon(tmp_path):
    src = tmp_path / "plateau: 12h.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=1:size=64x64:rate=10", str(src)], check=True, timeout=30)
    info = run_ffprobe(str(src), 30)
    assert info["streams"][0]["codec_type"] == "video"
