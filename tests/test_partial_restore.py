"""Restauration partielle : lecture de l'index (MOV, MXF, flux), octets lus, sortie identique au fichier entier (vrai FFmpeg), brique
« Restaurer un extrait » sur un média archivé et sur un subclip, lecture par plages S3 / SFTP / FTP."""
import io
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from mam import partial_restore as pr
from mam.models import Asset, Subclip, WorkflowRun
from mam.workflows import remote_bricks, transfer
from tests.test_workflow_advanced import secret_key  # noqa: F401
from tests.test_workflow_media import media_world, work  # noqa: F401
from tests.test_workflow_transfer import ArchiveRemote, _archive_world, _run, steps_of
from tests.test_workflows import node, world  # noqa: F401

FFMPEG = shutil.which("ffmpeg")
SRC = ["-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=40", "-f", "lavfi", "-i", "sine=440:d=40:r=48000"]
FILES = {"prores.mov": ["-c:v", "prores_ks", "-c:a", "pcm_s24le", "-timecode", "10:00:00:00"],
         "gop.mov": ["-c:v", "mpeg2video", "-b:v", "4M", "-g", "12", "-bf", "2", "-c:a", "pcm_s16le"],
         "gop.mxf": ["-c:v", "mpeg2video", "-b:v", "4M", "-g", "12", "-bf", "2", "-c:a", "pcm_s24le", "-timecode", "10:00:00:00"],
         "prores.mxf": ["-c:v", "prores_ks", "-c:a", "pcm_s24le"],
         "flux.ts": ["-c:v", "mpeg2video", "-b:v", "4M", "-g", "12", "-c:a", "mp2"],
         "fragments.mp4": ["-c:v", "mpeg4", "-c:a", "aac", "-movflags", "frag_keyframe+empty_moov"]}


def ff(*args):
    return subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-y", *map(str, args)], check=True, capture_output=True, text=True).stdout


@pytest.fixture(scope="module")
def samples(tmp_path_factory):
    if not FFMPEG:
        pytest.skip("FFmpeg absent")
    d = tmp_path_factory.mktemp("partial")
    for name, opts in FILES.items():
        try:
            ff(*SRC, *opts, d / name)
        except subprocess.CalledProcessError as exc:
            pytest.skip(f"encodeur absent : {exc.stderr[:100]}")
    return d


def test_spans():
    assert pr.merge([(5, 9), (0, 4), (20, 30)], 1) == [(0, 9), (20, 30)]
    assert pr.missing([(0, 10_000_000)], [(2_000_000, 3_000_000)], 9_000_000) == [(0, 2_000_000), (3_000_000, 9_000_000)]
    assert pr.missing([(-5, 10)], [(0, 10)], 100) == []


def test_unknown_or_broken_files_are_read_whole(tmp_path):
    def sparse(data):
        return pr.Sparse(str(tmp_path / "x"), len(data), lambda at, n, fh: fh.write(data[at:at + n]))
    for data in (b"\0\0\0\x10ftypqt  \0\0\0\0" + b"\0\0\0\x08mdat", b"\0\0\0\x05mdat1234", b"\0\0\0\x20moov" + b"\xff" * 24):
        with sparse(data) as src, pytest.raises((pr.Whole, IndexError, ValueError)):
            pr.mov_ranges(src, 0, 1)
    with sparse(pr.PARTITION + b"\x02\x04\x00\x20" + b"\0" * 400) as src, pytest.raises((pr.Whole, IndexError, ValueError)):
        pr.mxf_ranges(src, 0, 1)
    assert pr.kind_of(b"RIFF" + b"\0" * 400) is None and pr.kind_of(b"\x47" + b"\0" * 187 + b"\x47" + b"\0" * 187 + b"\x47" + b"\0" * 9) == "ts"


def test_stream_piece_corrects_its_estimate():
    def rate(x):                                                   # débit double dans la deuxième moitié
        return x / 1e6 if x <= 50e6 else 50 + (x - 50e6) / 2e6
    x, y = pr.stream_piece(150_000_000, 100.0, 70, 75, lambda a, b: (rate(a), rate(b)))
    assert rate(x) <= 64 and rate(y) >= 76 and y - x < 60e6
    with pytest.raises(pr.Whole):
        pr.stream_piece(1000, 0, 1, 2, lambda a, b: None)


class RangeRemote(ArchiveRemote):
    read = 0

    def size(self, path):
        return len(self.files[path])

    def get_range(self, path, start, length, writer):
        if ArchiveRemote.cold:
            raise transfer.ColdObject("objet en stockage froid : restauration demandée")
        RangeRemote.read += length
        writer.write(self.files[path][start:start + length])


def _frames(path):
    return [line.split(",")[0] + line.split(",")[-1] for line in ff("-i", path, "-map", "0:v", "-map", "0:a", "-f", "framemd5", "-").splitlines()
            if not line.startswith("#")]


def _restore(media_world, monkeypatch, samples, name, params, clip=None):
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    from mam.indexer.probe import run_ffprobe
    files = {"/a/" + name: (samples / name).read_bytes()}
    a = _archive_world(media_world, monkeypatch, files)
    monkeypatch.setattr(transfer, "connect", lambda t, trust_any=False: RangeRemote(t, files))
    RangeRemote.read = 0
    with Session() as s:
        asset = s.get(Asset, a)
        asset.filename, asset.duration_seconds = name, 40.0
        asset.media_metadata = run_ffprobe(str(samples / name), 60)
        asset.archive = {"kind": "remote", "target_id": "froid", "target": "Archive S3", "path": "/a/" + name, "size": len(files["/a/" + name])}
        base.objects.clear()
        s.commit()
    run_id = _run(client, h, ids, Session, runner, [node("p", "asset.restore_part", **params)], a, "Extrait")
    r = runner()
    r.probe, r.ffmpeg = run_ffprobe, lambda args, timeout, **kw: ff(*args)
    return client, Session, base, r, run_id, a


@pytest.mark.parametrize("name,whole", [("prores.mov", False), ("gop.mov", False), ("gop.mxf", False), ("prores.mxf", False), ("flux.ts", False),
                                        ("fragments.mp4", True)])
def test_brick_reads_only_the_needed_bytes(media_world, monkeypatch, samples, tmp_path, name, whole):
    monkeypatch.setattr(pr, "START", 256 * 1024)
    monkeypatch.setattr(pr, "AROUND", 64 * 1024)
    client, Session, base, runner, run_id, a = _restore(media_world, monkeypatch, samples, name, {"start": "00:00:20:00", "end": "24"})
    work(Session, runner)
    with Session() as s:
        assert s.get(WorkflowRun, run_id).status == "succeeded", steps_of(Session, run_id)["p"].error
        assert s.get(Asset, a).archive                                             # l'original reste archivé
    out = steps_of(Session, run_id)["p"].output
    size = (samples / name).stat().st_size
    assert out["total_bytes"] == size and out["read_bytes"] == RangeRemote.read
    assert (RangeRemote.read == size) if whole else (RangeRemote.read < 0.8 * size), RangeRemote.read / size
    assert ("fichier entier" in out["message"]) is whole
    made = tmp_path / f"extrait.{out['file']['ext']}"
    made.write_bytes(base.objects[out["file"]["key"]][0])
    assert out["file"]["ext"] == name.split(".")[1] and out["file"]["name"].endswith(f"_extrait.{out['file']['ext']}")
    info = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:format_tags=timecode:stream_tags=timecode", "-of", "default=nk=1:nw=1", str(made)],
                          capture_output=True, text=True, check=True).stdout.split()
    assert any(3.9 < float(x) < 6 for x in info if ":" not in x), info
    if name == "prores.mov":
        assert "10:00:20:00" in info
    if name.startswith("prores"):                                                 # images indépendantes : exactement celles demandées
        ff("-ss", "20", "-i", samples / name, "-t", "4", "-map", "0", "-map", "-0:d", "-c", "copy", tmp_path / f"ref.{out['file']['ext']}")
        assert _frames(made) == _frames(tmp_path / f"ref.{out['file']['ext']}")


def test_subclip_gives_its_own_bounds(media_world, monkeypatch, samples):
    client, Session, base, runner, run_id, a = _restore(media_world, monkeypatch, samples, "prores.mov", {"start": "", "end": ""})
    work(Session, runner)
    assert "indiquez le début" in steps_of(Session, run_id)["p"].error             # média entier : points obligatoires
    with Session() as s:
        asset = s.get(Asset, a)
        clip = Subclip(asset_id=a, title="c", tc_in=5.0, tc_out=8.0)
        s.add(clip)
        s.flush()
        child = Asset(title="c", filename="prores.mov", mime_type="video/quicktime", size_bytes=1, storage_key=asset.storage_key, folder_id=asset.folder_id,
                      status=asset.status, subclip_id=clip.id, media_metadata=asset.media_metadata, duration_seconds=3.0)
        s.add(child)
        s.flush()
        ctx = SimpleNamespace(db=s, asset=child, output=None, params={"handles": 1}, run_id="r", clip={"tc_in": 5.0, "tc_out": 8.0})
        seen = {}
        monkeypatch.setattr(remote_bricks, "_check_right", lambda *x: None)
        monkeypatch.setattr(remote_bricks, "_require_asset", lambda c: c.asset)
        monkeypatch.setattr(remote_bricks, "render_template", lambda t, c: t)

        def job(c, kind, params, extra=None):
            seen.update(params)
            raise InterruptedError
        monkeypatch.setattr(remote_bricks, "await_job", job)
        with pytest.raises(InterruptedError):
            remote_bricks._run_restore_part(ctx)
        assert (seen["start"], seen["end"], seen["path"]) == (4.0, 9.0, "/a/prores.mov")


def test_cold_archive_waits(media_world, monkeypatch, samples):
    client, Session, base, runner, run_id, a = _restore(media_world, monkeypatch, samples, "prores.mov", {"start": "1", "end": "2"})
    monkeypatch.setattr(ArchiveRemote, "cold", True)
    work(Session, runner)
    with Session() as s:
        assert s.get(WorkflowRun, run_id).status != "failed"
    assert "froid" in steps_of(Session, run_id)["p"].output["message"]


def test_ranges_s3_and_ftp(monkeypatch):
    s3 = transfer.S3Remote.__new__(transfer.S3Remote)
    s3.t, s3.bucket = {"name": "x"}, "b"
    data = bytes(range(256)) * 20

    class Client:
        def get_object(self, Bucket, Key, Range):
            a, b = Range.removeprefix("bytes=").split("-")
            return {"Body": SimpleNamespace(iter_chunks=lambda n: [data[int(a):int(b) + 1]])}

        def head_object(self, **k):
            return {"ContentLength": len(data)}
    s3.client = Client()
    out = io.BytesIO()
    s3.get_range("k", 100, 300, out)
    assert out.getvalue() == data[100:400] and s3.size("k") == len(data)
    ftp = transfer.FtpRemote.__new__(transfer.FtpRemote)
    ftp.t = {"name": "x"}

    class Conn(io.BytesIO):
        def recv(self, n):
            return self.read(min(n, 7))

    class Ftp:
        def voidcmd(self, c): pass

        def transfercmd(self, c, rest=None):
            return Conn(data[rest or 0:])

        def voidresp(self):
            raise transfer.ftplib.error_temp("426")

        def size(self, p):
            return len(data)
    ftp.ftp = Ftp()
    out = io.BytesIO()
    ftp.get_range("k", 100, 300, out)
    assert out.getvalue() == data[100:400]
