"""Fin d'un ingest SRT : le proxy produit pendant la réception (growing proxy, HLS fMP4 H.264/AAC) est réassemblé
sans réencodage et réutilisé comme proxy définitif s'il est valide ; sinon le calcul habituel a lieu. Cas couverts :
réutilisation sans second calcul, proxy invalide ou incomplet → calcul de secours, échec → état cohérent (segments
conservés), autres parcours inchangés, puis un vrai flux qui grossit, suivi par FFmpeg et réutilisé."""
import os
import subprocess
import threading
import time
import uuid

import pytest

from mam import live
from mam.models import Asset, Derivative, DerivativeKind, DerivativeStatus, IngestRecording
from mam.transcoder.ffmpeg import FFmpegError, Profile
from mam.transcoder.worker import Transcoder
from test_live_proxy import Store, add_recording, get, tx  # noqa: F401
from web_mp4 import WEB_MP4, web_probe


class RealStore(Store):
    """Restitue le contenu stocké (segments, original)."""

    def download(self, key, f):
        f.write(self.objects[key][0])


class SeekingStore(RealStore):
    """Comme le téléchargement S3 (s3transfer) : chaque morceau est écrit à sa position DANS L'OBJET (seek absolu)."""

    def download(self, key, f):
        data = self.objects[key][0]
        for off in range(0, len(data), 3):
            f.seek(off)
            f.write(data[off:off + 3])


def setup_asset(Session, store, live_status="complete", segments=(2.0, 2.0), duration=4.0, recording=True):
    if recording:
        rid, aid = add_recording(Session, status="completed", live_status=live_status)
    else:
        rid, aid = None, uuid.uuid4()
    with Session() as s:
        if recording:
            s.get(IngestRecording, rid).live_segments = list(segments)
        s.add(Asset(id=aid, title="t", filename="f.ts", mime_type="video/mp2t", size_bytes=3, storage_key=f"orig-{aid}",
                    duration_seconds=duration, media_metadata={"detected_kind": "video"}))
        s.commit()
    store.objects[f"orig-{aid}"] = (b"original", "video/mp2t")
    if recording:
        for key in [live.init_key(rid), *[live.segment_key(rid, i) for i in range(len(segments))]]:
            store.objects[key] = (b"x", "video/mp4")
    return rid, aid


def recording_ffmpeg(calls, fail_encode=False):
    def run(args, timeout, on_progress=None, duration=None, idle_timeout=None, **kw):
        calls.append("remux" if "-c" in args and args[args.index("-c") + 1] == "copy" else "encode")
        if fail_encode and calls[-1] == "encode":
            raise FFmpegError("échec d'encodage simulé")
        with open(args[-1], "wb") as f:
            f.write(WEB_MP4)
    return run


def proxy(Session, aid):
    with Session() as s:
        return next(d for d in s.query(Derivative).filter_by(asset_id=aid) if d.kind == DerivativeKind.PROXY)


def test_valid_growing_proxy_reused_without_second_encode(tx, caplog):  # noqa: F811
    Session, queue, _ = tx
    store = RealStore()
    rid, aid = setup_asset(Session, store)
    downloaded = []
    real_download = store.download
    store.download = lambda key, f: (downloaded.append(key), real_download(key, f))
    calls = []
    t = Transcoder(Session, store, queue, Profile(), timeout=5, ffmpeg=recording_ffmpeg(calls), probe=web_probe)
    with caplog.at_level("INFO", logger="mam.transcoder"):
        t.process(str(aid), DerivativeKind.PROXY)
    assert calls == ["remux"]                                          # aucun encodage
    assert f"orig-{aid}" not in downloaded                             # l'original n'est même pas téléchargé
    d = proxy(Session, aid)
    assert d.status == DerivativeStatus.READY and d.encoder["mode"] == "live" and "réutilisé" in d.encoder["label"]
    assert store.objects[d.storage_key][0] == WEB_MP4
    r = get(Session, rid)
    assert r.live_status == "replaced" and not [k for k in store.objects if k.startswith("live/")]   # après « prêt »
    assert any(getattr(rec, "event", None) == "proxy_reused_from_live" for rec in caplog.records)


@pytest.mark.parametrize("probe_duration,why", [(1.0, "incomplet"), (None, "navigateur")])
def test_invalid_growing_proxy_falls_back_to_encode(tx, caplog, probe_duration, why):  # noqa: F811
    Session, queue, _ = tx
    store = RealStore()
    rid, aid = setup_asset(Session, store)
    calls = []

    def probe(path, timeout):
        info = web_probe(path, timeout)
        if calls == ["remux"]:                                         # le proxy réassemblé est invalide
            if probe_duration is None:
                info["streams"][0]["codec_name"] = "mpeg2video"
            else:
                info["format"]["duration"] = str(probe_duration)
        return info
    t = Transcoder(Session, store, queue, Profile(), timeout=5, ffmpeg=recording_ffmpeg(calls), probe=probe)
    with caplog.at_level("INFO", logger="mam.transcoder"):
        t.process(str(aid), DerivativeKind.PROXY)
    assert calls == ["remux", "encode"]                                # calcul de secours
    d = proxy(Session, aid)
    assert d.status == DerivativeStatus.READY and d.encoder["mode"] == "cpu"
    rec = next(r for r in caplog.records if getattr(r, "event", None) == "proxy_recomputed")
    assert why in rec.reason
    assert get(Session, rid).live_status == "replaced"


@pytest.mark.parametrize("live_status", ["failed", "skipped"])
def test_unfinished_growing_proxy_recomputed(tx, live_status):  # noqa: F811
    Session, queue, _ = tx
    store = RealStore()
    rid, aid = setup_asset(Session, store, live_status=live_status)
    calls = []
    Transcoder(Session, store, queue, Profile(), timeout=5, ffmpeg=recording_ffmpeg(calls), probe=web_probe).process(
        str(aid), DerivativeKind.PROXY)
    assert calls == ["encode"] and proxy(Session, aid).status == DerivativeStatus.READY


def test_waits_for_live_job_to_finish_then_reuses(tx):  # noqa: F811
    Session, queue, _ = tx
    store = RealStore()
    rid, aid = setup_asset(Session, store, live_status="live")

    def finish():                                                      # le job live termine pendant l'attente
        time.sleep(0.3)
        with Session() as s:
            s.get(IngestRecording, rid).live_status = "complete"
            s.commit()
    threading.Thread(target=finish).start()
    calls = []
    t = Transcoder(Session, store, queue, Profile(), timeout=5, ffmpeg=recording_ffmpeg(calls), probe=web_probe,
                   live_poll_seconds=0.05, live_idle_seconds=1)
    t.process(str(aid), DerivativeKind.PROXY)
    assert calls == ["remux"]


def test_encode_failure_after_invalid_reuse_keeps_consistent_state(tx):  # noqa: F811
    Session, queue, _ = tx
    store = RealStore()
    rid, aid = setup_asset(Session, store)
    calls = []

    def probe(path, timeout):
        info = web_probe(path, timeout)
        info["format"]["duration"] = "1.0"                            # réassemblage incomplet
        return info
    t = Transcoder(Session, store, queue, Profile(), timeout=5, ffmpeg=recording_ffmpeg(calls, fail_encode=True), probe=probe)
    t.process(str(aid), DerivativeKind.PROXY)
    d = proxy(Session, aid)
    assert calls == ["remux", "encode"] and d.status == DerivativeStatus.FAILED and "échec d'encodage" in d.error
    r = get(Session, rid)
    assert r.live_status == "complete" and [k for k in store.objects if k.startswith("live/")]   # rien supprimé
    assert d.storage_key not in store.objects                         # aucun proxy partiel enregistré


def test_unreadable_segments_fall_back(tx):  # noqa: F811
    Session, queue, _ = tx
    store = RealStore()
    rid, aid = setup_asset(Session, store)
    del store.objects[live.segment_key(rid, 1)]                        # segment manquant dans le stockage objet
    calls = []
    Transcoder(Session, store, queue, Profile(), timeout=5, ffmpeg=recording_ffmpeg(calls), probe=web_probe).process(
        str(aid), DerivativeKind.PROXY)
    assert calls == ["encode"] and proxy(Session, aid).status == DerivativeStatus.READY


def test_other_paths_unchanged(tx):  # noqa: F811
    """Dépôt (aucun enregistrement) et vignette : comportement habituel, aucune recherche de proxy en direct."""
    Session, queue, _ = tx
    store = RealStore()
    _, aid = setup_asset(Session, store, recording=False)
    calls = []
    t = Transcoder(Session, store, queue, Profile(), timeout=5, ffmpeg=recording_ffmpeg(calls), probe=web_probe)
    t.process(str(aid), DerivativeKind.PROXY)
    assert calls == ["encode"] and proxy(Session, aid).status == DerivativeStatus.READY
    rid, aid2 = setup_asset(Session, store)
    calls.clear()
    t.process(str(aid2), DerivativeKind.THUMBNAIL)
    assert calls == ["encode"] and get(Session, rid).live_status == "complete"   # la vignette ne touche pas au direct


def test_real_growing_proxy_reused_end_to_end(tx, tmp_path):  # noqa: F811
    """Vrai flux 1080i MPEG-2 écrit en temps réel, suivi par FFmpeg (proxy en direct), puis proxy définitif :
    réassemblé sans réencodage, MP4 faststart H.264/AAC lisible, durée de la source ; un seul encodage au total."""
    from mam.indexer.probe import run_ffprobe
    from mam.transcoder.ffmpeg import moov_before_mdat, run_ffmpeg, web_playback_problem
    Session, queue, _ = tx
    store = RealStore()
    src = tmp_path / "rec" / "stream.ts"
    src.parent.mkdir()
    rid, aid = add_recording(Session, path=str(src), received=0)
    writer = subprocess.Popen(["ffmpeg", "-nostdin", "-v", "error", "-re", "-f", "lavfi", "-i", "testsrc=duration=8:size=1920x1080:rate=25",
                               "-f", "lavfi", "-i", "sine=duration=8:sample_rate=48000", "-c:v", "mpeg2video", "-flags", "+ilme+ildct",
                               "-b:v", "8M", "-c:a", "mp2", "-f", "mpegts", "-flush_packets", "1", str(src)])
    encodes = []

    def ffmpeg(args, timeout, **kw):
        encodes.append("copy" if "-c" in args and args[args.index("-c") + 1] == "copy" else
                       "live" if "-follow" in args else "encode")
        return run_ffmpeg(args, timeout, **kw)
    t = Transcoder(Session, store, queue, Profile(threads=2, proxy_max_height=360), timeout=60, ffmpeg=ffmpeg,
                   live_poll_seconds=0.3, live_idle_seconds=3)

    def watch():
        while writer.poll() is None:
            with Session() as s:
                s.get(IngestRecording, rid).bytes_received = src.stat().st_size if src.exists() else 0
                s.commit()
            time.sleep(0.5)
        with Session() as s:
            s.get(IngestRecording, rid).status = "finalizing"
            s.commit()
    w = threading.Thread(target=watch)
    w.start()
    t.process_live(str(rid))
    w.join()
    assert get(Session, rid).live_status == "complete"
    duration = float(run_ffprobe(str(src), 30)["format"]["duration"])
    with Session() as s:                                               # finalisation : média créé
        s.add(Asset(id=aid, title="t", filename="stream.ts", mime_type="video/mp2t", size_bytes=src.stat().st_size,
                    storage_key="orig", duration_seconds=duration, media_metadata={"detected_kind": "video"}))
        s.commit()
    store.objects["orig"] = (src.read_bytes(), "video/mp2t")
    t.process(str(aid), DerivativeKind.PROXY)
    assert encodes == ["live", "copy"]                                 # un seul encodage : celui du direct
    d = proxy(Session, aid)
    assert d.status == DerivativeStatus.READY and d.encoder["mode"] == "live", d.error
    out = tmp_path / "proxy.mp4"
    out.write_bytes(store.objects[d.storage_key][0])
    info = run_ffprobe(str(out), 30)
    assert web_playback_problem(info, str(out)) is None and moov_before_mdat(str(out))
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (v["codec_name"], v["profile"], v["height"]) == ("h264", "High", 360) and (d.width, d.height) == (v["width"], 360)
    assert abs(float(info["format"]["duration"]) - duration) <= max(1.0, duration * 0.02)
    assert get(Session, rid).live_status == "replaced" and not [k for k in store.objects if k.startswith("live/")]


def test_segments_joined_correctly_with_s3_like_download(tx):  # noqa: F811
    """Régression (production) : les segments étaient téléchargés à la suite dans un même fichier ; le téléchargement
    S3 se repositionne au début de chaque objet et les écrasait (« trun track id unknown, no tfhd »)."""
    Session, queue, _ = tx
    store = SeekingStore()
    rid, aid = setup_asset(Session, store)
    store.objects[live.init_key(rid)] = (b"INIT-0123456789", "video/mp4")
    store.objects[live.segment_key(rid, 0)] = (b"SEG0-abcdefgh", "video/mp4")
    store.objects[live.segment_key(rid, 1)] = (b"SEG1-ijklmnop", "video/mp4")
    joined = {}

    def ffmpeg(args, timeout, **kw):
        if "-c" in args and args[args.index("-c") + 1] == "copy":
            joined["data"] = open(args[args.index("-i") + 1], "rb").read()
        with open(args[-1], "wb") as f:
            f.write(WEB_MP4)
    Transcoder(Session, store, queue, Profile(), timeout=5, ffmpeg=ffmpeg, probe=web_probe).process(str(aid), DerivativeKind.PROXY)
    assert joined["data"] == b"INIT-0123456789SEG0-abcdefghSEG1-ijklmnop"
    assert proxy(Session, aid).encoder["mode"] == "live"


def test_segments_of_a_deleted_recording_are_removed_when_the_live_job_ends(tx):  # noqa: F811
    """Enregistrement supprimé pendant le direct : les segments publiés après la suppression ne restent pas orphelins."""
    Session, queue, _ = tx
    store = RealStore()
    gone, kept = uuid.uuid4(), uuid.uuid4()
    for rid in (gone, kept):
        store.objects[live.init_key(rid)] = (b"x", "video/mp4")
    Transcoder(Session, store, queue, Profile(), timeout=5)._live_state(gone, "complete", None)
    assert list(store.objects) == [live.init_key(kept)]
