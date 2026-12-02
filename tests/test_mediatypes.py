"""Tous les formats vidéo acceptés au dépôt direct, même quand le navigateur envoie un type générique
(ex. .MOV de caméra en application/octet-stream) : type déduit de l'extension, puis corrigé par ffprobe."""
import shutil
import subprocess
import uuid

import fakeredis
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from mam import cli
from mam.db import Base
from mam.indexer.probe import ProbeError, run_ffprobe
from mam.indexer.worker import Indexer
from mam.mediatypes import corrected, is_generic, is_media_name, mime_for, resolve
from mam.models import Asset, AssetStatus
from mam.queue import TaskQueue

MOV_PROBE = {"format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "4.0"},
             "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080},
                         {"codec_type": "audio", "codec_name": "pcm_s16le", "channels": 2}]}


@pytest.mark.parametrize("name,mime", [
    ("P1010261.MOV", "video/quicktime"), ("clip.mov", "video/quicktime"), ("a.MP4", "video/mp4"),
    ("a.mkv", "video/x-matroska"), ("a.webm", "video/webm"), ("a.avi", "video/x-msvideo"), ("a.MXF", "application/mxf"),
    ("a.mts", "video/mp2t"), ("a.m2ts", "video/mp2t"), ("a.ts", "video/mp2t"), ("a.mpg", "video/mpeg"),
    ("a.vob", "video/mpeg"), ("a.wmv", "video/x-ms-wmv"), ("a.flv", "video/x-flv"), ("a.3gp", "video/3gpp"),
    ("a.dv", "video/dv"), ("a.m4v", "video/x-m4v"), ("a.ogv", "video/ogg"), ("a.WAV", "audio/wav"),
    ("a.tif", "image/tiff"), ("sans-extension", "application/octet-stream"), ("doc.pdf", "application/pdf")])
def test_mime_from_extension_is_case_insensitive(name, mime):
    assert mime_for(name) == mime


def test_resolve_keeps_specific_browser_type_and_replaces_generic_ones():
    assert resolve("application/octet-stream", "P1010261.MOV") == "video/quicktime"
    assert resolve(None, "x.mkv") == "video/x-matroska"
    assert resolve("", "x.mxf") == "application/mxf"
    assert resolve("video/mp4; codecs=avc1", "x.mov") == "video/mp4"
    assert resolve("application/pdf", "x.pdf") == "application/pdf"
    assert is_generic("Application/Octet-Stream") and not is_generic("video/mp4")
    assert is_media_name("X.MOV") and not is_media_name("notes.txt")


def test_corrected_type_follows_ffprobe():
    assert corrected("application/octet-stream", "P1.MOV", "video", "mov,mp4") == "video/quicktime"
    assert corrected("application/octet-stream", "camera", "video", "matroska,webm") == "video/x-matroska"
    assert corrected("application/octet-stream", "f", "video", "weird") == "video/x-weird"
    assert corrected("video/mp4", "a.mp4", "video", "mov") is None
    assert corrected("application/mxf", "a.mxf", "video", "mxf") is None          # MXF : type officiel conservé
    assert corrected("image/jpeg", "a.jpg", "unknown", "") is None


# --- Indexation ------------------------------------------------------------------------------------------

@pytest.fixture
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    return Session, TaskQueue(fakeredis.FakeRedis(decode_responses=True), 2, 60, 3600)


class Storage:
    def __init__(self, data=b"data"):
        self.data = data

    def download(self, key, fileobj):
        fileobj.write(self.data)


def add(Session, filename, mime, status=AssetStatus.PENDING, metadata=None):
    aid = uuid.uuid4()
    with Session() as s:
        s.add(Asset(id=aid, title="t", filename=filename, mime_type=mime, size_bytes=4, storage_key=f"originals/{aid}",
                    status=status, media_metadata=metadata))
        s.commit()
    return str(aid)


def index(Session, queue, aid, probe, storage=None):
    queue.enqueue("index", "index", aid)
    Indexer(Session, storage or Storage(), queue, probe=probe).handle(queue.reserve("index", 0.1))
    with Session() as s:
        return s.get(Asset, uuid.UUID(aid))


def test_mov_sent_as_octet_stream_is_probed_retyped_and_gets_thumbnail_and_proxy(env):
    Session, queue = env
    aid = add(Session, "P1010261.MOV", "application/octet-stream")
    asset = index(Session, queue, aid, lambda p, t: MOV_PROBE)
    assert asset.status is AssetStatus.INDEXED and asset.mime_type == "video/quicktime"
    meta = asset.media_metadata
    assert meta["detected_kind"] == "video" and meta["declared_mime_type"] == "application/octet-stream"
    assert meta["mime_type"] == "video/quicktime" and meta["type_mismatch"] is False and asset.duration_seconds == 4.0
    import json
    types = {json.loads(t)["type"] for t in queue.r.lrange("mam:q:derive", 0, -1)}
    assert {"thumbnail", "proxy"} <= types                                        # (+ pivot si automatique)


def test_media_extension_unreadable_fails_but_generic_file_is_a_document(env):
    Session, queue = env

    def bad(*_):
        raise ProbeError("Invalid data found when processing input")

    broken = index(Session, queue, add(Session, "casse.MOV", "application/octet-stream"), bad)
    assert broken.status is AssetStatus.FAILED and "Invalid data" in broken.error
    doc = index(Session, queue, add(Session, "archive.bin", "application/octet-stream"), bad)
    assert doc.status is AssetStatus.INDEXED and doc.media_metadata["detected_kind"] is None and doc.error is None
    text = index(Session, queue, add(Session, "notes", "application/octet-stream"),
                 lambda p, t: {"format": {"format_name": "tty"}, "streams": [{"codec_type": "video", "codec_name": "ansi"}]})
    assert text.media_metadata["detected_kind"] is None and text.mime_type == "application/octet-stream"
    assert queue.stats("derive")["pending"] == 0


def test_wrong_browser_type_is_corrected_and_flagged(env):
    Session, queue = env
    asset = index(Session, queue, add(Session, "film.mov", "text/plain"), lambda p, t: MOV_PROBE)
    assert asset.mime_type == "video/quicktime" and asset.media_metadata["type_mismatch"] is True


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg absent")
@pytest.mark.parametrize("ext,args", [("MOV", ["-c:v", "prores_ks", "-profile:v", "0"]), ("mkv", []), ("avi", ["-c:v", "mpeg4"]),
                                      ("mts", ["-c:v", "mpeg2video", "-f", "mpegts"]), ("webm", ["-c:v", "libvpx-vp9", "-b:v", "200k"])])
def test_real_files_of_several_containers_sent_as_octet_stream_are_videos(env, tmp_path, ext, args):
    src = tmp_path / f"clip.{ext}"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=1:size=160x120:rate=10", *args, str(src)],
                   check=True, timeout=60)
    Session, queue = env
    asset = index(Session, queue, add(Session, src.name, "application/octet-stream"), run_ffprobe, Storage(src.read_bytes()))
    assert asset.status is AssetStatus.INDEXED and asset.media_metadata["detected_kind"] == "video", asset.error
    assert asset.mime_type.startswith("video/")


# --- Dépôt par l'API et réanalyse des assets existants -----------------------------------------------------

def test_reprobe_requeues_only_unanalysed_media_once(env):
    Session, queue = env
    mov = add(Session, "P1010261.MOV", "application/octet-stream", AssetStatus.INDEXED, {"detected_kind": None})
    add(Session, "doc.pdf", "application/pdf", AssetStatus.INDEXED, {"detected_kind": None})
    add(Session, "ok.mp4", "video/mp4", AssetStatus.INDEXED, {"detected_kind": "video"})
    with Session() as s:
        assert [a.filename for a in cli.reprobe(s, queue, dry_run=True)] == ["P1010261.MOV"]
        assert queue.stats("index")["pending"] == 0
        assert [str(a.id) for a in cli.reprobe(s, queue)] == [mov]
    assert queue.stats("index")["pending"] == 1
    with Session() as s:
        assert s.get(Asset, uuid.UUID(mov)).status is AssetStatus.PENDING
        assert cli.reprobe(s, queue) == []                                         # idempotent
    asset = index(Session, queue, mov, lambda p, t: MOV_PROBE)
    assert asset.mime_type == "video/quicktime" and asset.media_metadata["detected_kind"] == "video"


def test_short_derivative_jobs_queued_first(env):
    """Priorités de la file « derive » : la vignette passe devant les traitements longs déjà en file ; le proxy d'un
    ingest qui réutilisera le proxy en direct aussi (réassemblage de quelques secondes) ; un proxy ordinaire non."""
    import json
    from mam.models import IngestRecording
    Session, queue = env
    queue.enqueue("derive", "proxy", "deja-en-file")                       # proxy long déjà en attente
    plain = add(Session, "a.MOV", "application/octet-stream")
    index(Session, queue, plain, lambda p, t: MOV_PROBE)
    order = [(json.loads(x)["type"], json.loads(x)["asset_id"]) for x in reversed(queue.r.lrange("mam:q:derive", 0, -1))]
    assert order[0] == ("thumbnail", plain)                                # prise en premier
    assert order.index(("proxy", "deja-en-file")) < order.index(("proxy", plain))   # proxy ordinaire : ordre d'arrivée
    queue.r.delete("mam:q:derive")
    queue.r.delete(*queue.r.keys("mam:dedup:*"))
    live = add(Session, "b.MOV", "application/octet-stream")
    with Session() as s:
        s.add(IngestRecording(source_name="SRT", protocol="srt", status="completed", asset_id=uuid.UUID(live), live_status="complete"))
        s.commit()
    queue.enqueue("derive", "proxy", "deja-en-file")
    index(Session, queue, live, lambda p, t: MOV_PROBE)
    order = [(json.loads(x)["type"], json.loads(x)["asset_id"]) for x in reversed(queue.r.lrange("mam:q:derive", 0, -1))]
    assert set(order[:2]) == {("thumbnail", live), ("proxy", live)}         # vignette et réutilisation devant
