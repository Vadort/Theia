"""Briques « Fichier maître » et « Assembler », paquets de fichiers (IMF, DCP, Avid) et destination Aspera."""
import io
import os
import shutil
import stat
import subprocess
import uuid
import zipfile
from fractions import Fraction

import pytest

from mam.models import Asset
from mam.workflows import aspera, master_job, master_ops as mo, master_run, media, transfer
from mam.workflows import assemble_ops as asm
from tests.test_workflow_advanced import secret_key  # noqa: F401
from tests.test_workflow_media import add_storage, media_world, one_run, steps_of, work  # noqa: F401
from tests.test_workflow_transfer import FakeRemote, _admin
from tests.test_workflows import add_asset, grant, graph_body, index, link, node, world  # noqa: F401

TOOLS = all(shutil.which(x) for x in ("ffmpeg", "raw2bmx", "opj_compress", "asdcp-wrap"))


def info(fps="25/1", order="progressive", w=1920, h=1080, channels=(2,), **video):
    return {"streams": [{"codec_type": "video", "avg_frame_rate": fps, "field_order": order, "width": w, "height": h, **video},
                        *({"codec_type": "audio", "channels": c} for c in channels)], "format": {"duration": "2.0"}}


def as11(**o):
    return {"originator": "Theia", "distributor": "Theia", "copyright_year": "2026", "contact_email": "a@example.org", "contact_phone": "0", **o}


# --- Plans de fabrication ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("fmt, source, frames, rate, laced, tracks", [
    ("avci100", info(order="tt", channels=(1, 1, 1)), 50, 25, True, 4), ("avci50", info("30000/1001"), 59, 29.97, False, 2),
    ("as11_dpp", info("50/1"), 50, 25, True, 4), ("avid_dnxhd185x", info("24000/1001", channels=()), 47, 23.976, False, 2),
    ("imf", info("50/1", channels=(6,)), 100, 50, False, 6), ("j2k", info("60000/1001"), 59, 29.97, False, 2),
    ("dcp", info("24000/1001"), 47, 24, False, 6), ("dcp", info("30/1"), 60, 30, False, 6)])
def test_plan(fmt, source, frames, rate, laced, tracks):
    p = mo.plan(as11(format=fmt, title="Essai"), source, "source.mov", 2.0)
    assert (p["frames"], p["interlaced"], p["tracks"]) == (frames, laced, tracks) and p["rate"] == pytest.approx(rate, abs=.001)
    assert ("folder" in p) == mo.FORMATS[fmt][2]


def test_sound_follows_the_picture():
    """Le son n'est ralenti que si toutes les images sont gardées ; sinon la vitesse ne change pas."""
    for fps, to, speed in (("25/1", 24, Fraction(24, 25)), ("24000/1001", 24, Fraction(1001, 1000)), ("30/1", 24, 1), ("50/1", 24, Fraction(24, 25)), ("50/1", 25, 1),
                           ("25/1", 50, 1)):
        assert mo.speed(info(fps), Fraction(to)) == speed, (fps, to)
        chain = ",".join(mo.video_filters(info(fps), 1920, 1080, Fraction(to), False, "yuv422p10le"))
        assert ("setpts=N/" in chain) == (speed != 1), (fps, to)


@pytest.mark.parametrize("fmt, source, text", [("avci100", info(color_transfer="smpte2084"), "HDR"), ("avci100", info("15/1"), "cadence"),
                                               ("as11_dpp", info("30/1"), "25 ou 50"), ("dcp", {"streams": [], "format": {}}, "pas de vidéo")])
def test_plan_refuses(fmt, source, text):
    with pytest.raises(mo.MasterError, match=text):
        mo.plan(as11(format=fmt), source, "source.mov", 2.0)


def test_dci_colours():
    """Blanc, gris et rouge BT.709 en X'Y'Z' 12 bits (SMPTE ST 428-1 : 48 cd/m² sur 52,37)."""
    rows = mo.cube(3).splitlines()[1:]
    code = lambda i: [round(4095 * float(x)) for x in (rows[i].split()[1], rows[i].split()[2], rows[i].split()[0])]                  # noqa: E731
    assert code(26) == [3883, 3960, 4092] and code(2) == [2817, 2183, 868]


# --- EDL -----------------------------------------------------------------------------------------------------------------

EDL = """TITLE: Sujet du soir
FCM: NON-DROP FRAME

001  AX       V     C        10:00:01:00 10:00:02:00 01:00:00:00 01:00:01:00
* FROM CLIP NAME: jt.mxf
002  AX       A     C        10:00:01:00 10:00:02:00 01:00:00:00 01:00:01:00
003  A1B2C3   B     C        00:00:00:00 00:00:01:00 01:00:02:00 01:00:03:00
"""
DISSOLVE = """004  R1 V C 00:00:03:00 00:00:03:00 01:00:03:00 01:00:03:00
004  R2 V D 012 00:00:05:00 00:00:06:00 01:00:03:00 01:00:04:00
* FROM CLIP NAME: sortant.mov
* TO CLIP NAME: entrant.mov
"""


def test_edl():
    e = asm.parse_edl(EDL)
    assert e["title"] == "Sujet du soir" and not e["drop"] and [x["names"] for x in e["events"]] == [["jt.mxf"], ["A1B2C3"]]
    assert len(e["notes"]) == 1 and "son seul" in e["notes"][0]
    with pytest.raises(asm.AssembleError, match="fondu"):
        asm.parse_edl(EDL + DISSOLVE)
    cut = asm.parse_edl(EDL + DISSOLVE, "cut")
    assert cut["events"][-1]["names"] == ["entrant.mov", "R2"] and "remplacé" in cut["notes"][-1]
    with pytest.raises(asm.AssembleError, match="vitesse"):
        asm.parse_edl(EDL + "M2   A1B2C3   050.0   00:00:00:00\n")
    with pytest.raises(asm.AssembleError, match="CMX"):
        asm.parse_edl("bonjour")


def test_edl_timecodes():
    for n in (0, 1799, 1800, 17981, 17982, 107892, 2589407):
        assert asm.tc_frames(asm.frames_tc(n, 30, True), 30, True) == n
    assert asm.frames_tc(1800, 30, True) == "00:01:00;02" and asm.tc_frames("01:00:00:00", 25) == 90000
    event = {"number": "001", "in": "10:00:01:00", "out": "10:00:02:00"}
    timed = info()
    timed["format"]["tags"] = {"timecode": "10:00:00:00"}
    assert asm.cut(event, timed, 2.0, False, "x") == (1.0, 1.0)
    with pytest.raises(asm.AssembleError, match="n'est pas dans"):
        asm.cut(event, info(), 2.0, False, "x")


# --- Validation par l'API ------------------------------------------------------------------------------------------------

def test_validation(media_world):  # noqa: F811
    client, Session, h, ids, *_ = media_world

    def create(key, **params):
        return client.post("/workflows", headers=h["alice"], json={**graph_body(ids, [node("m", key, **params)], [link("t", "m")]), "name": uuid.uuid4().hex})
    r = create("media.master", format="as11_dpp", tc="25h")
    assert r.status_code == 422 and all(x in r.text for x in ("tc", "originator", "copyright_year"))
    assert create("media.assemble", mode="list", assets="").status_code == 422
    assert create("media.assemble", mode="list", assets="A1B2C3", format="xdcam", fps="50").status_code == 422
    assert create("media.master", format="dcp").status_code == 201 and create("media.assemble", mode="edl").status_code == 201


def test_edl_clips_are_found(media_world):  # noqa: F811
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    edl, video = add_asset(Session, ids["rushes"]), add_asset(Session, ids["rushes"])
    with Session() as s:
        e, v = s.get(Asset, edl), s.get(Asset, video)
        e.filename, v.filename = "sujet.edl", "jt.mxf"
        v.media_metadata = {"detected_kind": "video"}
        base.objects[e.storage_key] = (EDL.replace("A1B2C3", v.code).encode(), "text/plain")
        s.commit()
    assert client.post("/workflows", headers=h["alice"], json=graph_body(ids, [node("m", "media.assemble", mode="edl", with_media=False)], [link("t", "m")])).status_code == 201
    index(Session, edl)
    seen = {}

    def assemble(self, job_id, p):
        seen.update(p)
        return {"file": {"key": p["output_key"], "size": 1, "ext": "mov", "name": p["filename"], "duration": 3}, "clips": 2}
    mp = pytest.MonkeyPatch()
    mp.setattr(media.MediaRunner, "_assemble", assemble)
    try:
        work(Session, runner())
    finally:
        mp.undo()
    run = one_run(Session)
    assert run.status == "succeeded", steps_of(Session, run.id)["m"].error
    assert [c["event"]["number"] for c in seen["clips"]] == ["001", "003"] and seen["filename"] == "Sujet du soir_montage.mov"


# --- Paquets de plusieurs fichiers ---------------------------------------------------------------------------------------

FILES = {"piste.mxf": b"VIDEO" * 1000, "CPL_1.xml": b"<cpl/>", "ASSETMAP.xml": b"<am/>"}


def package(tmp_path, files=FILES) -> bytes:
    folder = tmp_path / f"p{uuid.uuid4().hex}"
    folder.mkdir()
    for name, data in files.items():
        (folder / name).write_bytes(data)
    assert master_run.pack(str(folder), str(tmp_path / "p.zip"))[-1] == "ASSETMAP.xml" and not os.listdir(folder)
    return (tmp_path / "p.zip").read_bytes()


def test_package_deposited_as_a_folder(media_world):  # noqa: F811
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    sid = add_storage(Session, ids, tmp_path)
    base.objects["workflow/x.zip"] = (package(tmp_path), "application/zip")
    params = {"source_key": "workflow/x.zip", "storage_id": str(sid), "subdir": "dcp", "filename": "Film.zip", "conflict": "fail", "not_media": True,
              "package": {"folder": "Film"}}
    r = runner()
    out = r._deposit(uuid.uuid4(), params)
    root = tmp_path / str(sid) / "dcp"
    assert out["path"] == "dcp/Film" and {n: (root / "Film" / n).read_bytes() for n in os.listdir(root / "Film")} == FILES
    r._deposit(uuid.uuid4(), params)                                              # reprise : même paquet, aucun refus
    other = {"autre.mxf": b"1", "ASSETMAP.xml": b"<am/>"}
    base.objects["workflow/x.zip"] = (package(tmp_path, other), "application/zip")
    with pytest.raises(media.JobFailed, match="existe déjà"):
        r._deposit(uuid.uuid4(), params)
    assert r._deposit(uuid.uuid4(), {**params, "conflict": "rename"})["path"] == "dcp/Film_2"
    base.objects["workflow/x.zip"] = (package(tmp_path, {"a_v1.mxf": b"1", "a_a1.mxf": b"2", "ASSETMAP.xml": b""}), "application/zip")
    assert r._deposit(uuid.uuid4(), {**params, "subdir": "Avid/MXF/3", "package": {"folder": None}})["path"] == "Avid/MXF/3"      # Avid : sans sous-dossier
    evil = io.BytesIO()
    with zipfile.ZipFile(evil, "w") as z:
        z.writestr("../dehors.mxf", b"x")
    base.objects["workflow/x.zip"] = (evil.getvalue(), "application/zip")
    with pytest.raises(media.JobFailed, match="invalide"):
        r._deposit(uuid.uuid4(), params)


def test_package_is_taken_by_checksum_only(monkeypatch):
    """Constaté en charge : « Empreinte » après un IMF, un DCP ou un Avid échouait avec « aucun fichier média produit »."""
    from types import SimpleNamespace

    from mam.workflows import delivery_bricks, media_bricks
    from mam.workflows.bricks import BrickError
    monkeypatch.setattr(media_bricks, "_require_asset", lambda ctx: None)
    pack = {"key": "workflow/x.zip", "ext": "zip", "size": 3, "label": "IMF", "package": {"folder": "Film", "files": 6}}
    steps = [SimpleNamespace(output={"file": {"key": "workflow/r.txt", "ext": "txt"}}), SimpleNamespace(output={"file": pack})]
    ctx = SimpleNamespace(run_id=str(uuid.uuid4()), db=SimpleNamespace(scalars=lambda q: steps))
    assert delivery_bricks._checksum_source(ctx, "last") == pack
    with pytest.raises(BrickError, match="paquet de plusieurs fichiers"):
        media_bricks.source_file(ctx, "last", media_only=True)
    steps[:] = [SimpleNamespace(brick="media.deposit", output={"storage_id": str(uuid.uuid4()), "path": "Film", "count": 6})]
    monkeypatch.setattr(delivery_bricks, "_done_steps", lambda ctx: steps)
    with pytest.raises(BrickError, match="avant « Déposer »"):
        delivery_bricks._checksum_source(ctx, "deposit")


def test_package_delivered_file_by_file(media_world, tmp_path):  # noqa: F811
    client, Session, h, ids, storage, base, runner, *_ = media_world

    class Remote(FakeRemote):
        def size(self, path):
            return len(self.files[path])
    files: dict = {}
    base.objects["workflow/x.zip"] = (package(tmp_path), "application/zip")
    p = {"source_key": "workflow/x.zip", "conflict": "fail", "package": {"folder": "Film"}}
    target = {"name": "Labo"}
    out = master_run.deliver(runner(), uuid.uuid4(), p, Remote(target, files), "/in/Film.zip", target)
    assert out["path"] == "/in/Film" and files == {f"/in/Film/{k}": v for k, v in FILES.items()}
    base.objects["workflow/x.zip"] = (package(tmp_path, {"autre.mxf": b"1", "ASSETMAP.xml": b""}), "application/zip")
    with pytest.raises(media.JobFailed, match="Labo"):
        master_run.deliver(runner(), uuid.uuid4(), p, Remote(target, files), "/in/Film.zip", target)


# --- Aspera --------------------------------------------------------------------------------------------------------------

TARGET = {"id": "labo", "name": "Labo", "kind": "aspera", "host": "aspera.client.test", "username": "theia", "secret": "motdepasse", "rate_mbps": 300,
          "host_key": "SHA256:" + "A" * 43}


def test_aspera_settings(world, secret_key):  # noqa: F811
    client, Session, h, ids = _admin(world)
    r = client.put("/settings/delivery-targets", headers=h["alice"], json={"items": [TARGET]})
    assert r.status_code == 200 and r.json()["items"][0]["rate_mbps"] == 300 and "motdepasse" not in r.text
    body = lambda key, **p: {**graph_body(ids, [node("d", key, target_id="labo", **p)], [link("t", "d")]), "name": uuid.uuid4().hex}                                # noqa: E731
    assert client.post("/workflows", headers=h["alice"], json=body("delivery.send", source="original", conflict="rename")).status_code == 422
    assert client.post("/workflows", headers=h["alice"], json=body("delivery.send", source="original")).status_code == 201
    assert client.post("/workflows", headers=h["alice"], json=body("asset.archive", mode="remote")).status_code == 422            # jamais relu : pas d'archive


def test_aspera_sending(tmp_path, monkeypatch):
    """Programme ascp remplacé par un script : arguments, secret hors de la ligne de commande, refus et coupure."""
    fake, out = tmp_path / "ascp", tmp_path / "vu.txt"
    fake.write_text(f'#!/bin/sh\necho "$@" > {out}\necho "$ASPERA_SCP_PASS" >> {out}\nfor a; do last=$a; done\n'
                    'case "$last" in *refus*) echo "Permission denied"; exit 1;; *coupe*) echo "timeout"; exit 1;; esac\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("ASPERA_ASCP", str(fake))
    monkeypatch.setenv("FFMPEG_WORK_ROOT", str(tmp_path))
    monkeypatch.setattr(aspera.time, "sleep", lambda s: None)
    r = aspera.AsperaRemote.__new__(aspera.AsperaRemote)
    r.t, r.secret = TARGET, "motdepasse"
    assert r.put(io.BytesIO(b"VIDEO"), "/in/film.mxf", 5, "fail") == {"path": "/in/film.mxf", "size": 5}
    args, secret = out.read_text().splitlines()
    assert "--overwrite=never" in args and "-l 300M" in args and args.endswith("/film.mxf /in/film.mxf") and "motdepasse" not in args and secret == "motdepasse"
    with pytest.raises(transfer.TransferError, match="Permission"):
        r.put(io.BytesIO(b"x"), "/in/refus.mxf", 1, "overwrite")
    with pytest.raises(ConnectionError):
        r.put(io.BytesIO(b"x"), "/in/coupe.mxf", 1, "overwrite")
    monkeypatch.setenv("ASPERA_ASCP", str(tmp_path / "absent"))
    with pytest.raises(transfer.TransferError, match="introuvable"):
        r.put(io.BytesIO(b"x"), "/in/film.mxf", 1, "fail")
    assert not [x for x in os.listdir(tmp_path) if x.startswith("mam-aspera-")]


# --- Fabrications réelles ------------------------------------------------------------------------------------------------

class Store:
    def __init__(self, root):
        self.root = root

    def put(self, key, f, mime):
        with open(self.root / key, "wb") as out:
            shutil.copyfileobj(f, out)


@pytest.fixture
def real(tmp_path):
    from mam.transcoder.ffmpeg import run_ffmpeg
    r = media.MediaRunner(None, Store(tmp_path), str(tmp_path), ffmpeg=lambda args, timeout, **k: run_ffmpeg(args, timeout), require_mount=False,
                          script_runner=lambda work, timeout, **k: master_job.main(work))
    r._step = lambda *a, **k: None
    r._launch = lambda job, fn: fn()
    r._get = lambda job, key, f: shutil.copyfileobj(open(tmp_path / key, "rb"), f)

    def make(name, size="1280x720", rate="25", seconds=.4, *args):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s={size}:r={rate}:d={seconds}", "-f", "lavfi",
                        "-i", f"sine=1000:d={seconds}", *args, "-c:v", "ffv1", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", str(tmp_path / name)], check=True)
        return name
    return r, make, tmp_path


@pytest.mark.skipif(not TOOLS, reason="outils de l'image media absents")
@pytest.mark.parametrize("fmt", list(mo.FORMATS))
def test_real_master(real, fmt):
    from mam.indexer.probe import run_ffprobe
    runner, make, tmp_path = real
    o = as11(format=fmt, title="Essai été", programme="Essai", tc="10:00:00:00", date="2026-01-02", dcp_size="flat")
    out = runner._master(uuid.uuid4(), {"source_key": make("a.mkv"), "source_ext": "mkv", "options": o, "stem": "Essai", "output_key": "sortie"})
    assert out["frames"] == 10 and out["file"]["size"] > 100_000
    if not mo.FORMATS[fmt][2]:
        shutil.copy(tmp_path / "sortie", tmp_path / "f.mxf")
        i = run_ffprobe(str(tmp_path / "f.mxf"), 60)
        assert float(i["format"]["duration"]) == pytest.approx(.4, abs=.001) and i["streams"][0]["height"] == 1080
        return
    with zipfile.ZipFile(tmp_path / "sortie") as z:
        names = z.namelist()
        assert z.testzip() is None and ("ASSETMAP.xml" in names) == (fmt in ("imf", "dcp"))
        if fmt == "imf":
            cpl = z.read(next(n for n in names if n.startswith("CPL"))).decode()
            assert "CDCIDescriptor" in cpl and "WAVEPCMDescriptor" in cpl and "<IntrinsicDuration>10<" in cpl


@pytest.mark.skipif(not TOOLS, reason="outils de l'image media absents")
@pytest.mark.parametrize("fmt", list(asm.FORMATS))
def test_real_assembly(real, fmt):
    from mam.indexer.probe import run_ffprobe
    runner, make, tmp_path = real
    a, b = make("a.mkv", "1280x720", "25", 1.0, "-metadata", "timecode=10:00:00:00"), make("b.mkv", "640x480", "30", 1.0)
    clip = lambda k, **e: {"key": k, "ext": "mkv", "size": 1, "label": k, **e}                                                         # noqa: E731
    o = {"format": fmt, "size": "first", "fps": "first", "channels": "2", "gap": .2}
    base = {"options": o, "tc": "10:00:00:00", "filename": "m", "output_key": "montage"}

    def frames():
        shutil.copy(tmp_path / "montage", tmp_path / f"m.{asm.FORMATS[fmt][1]}")
        i = run_ffprobe(str(tmp_path / f"m.{asm.FORMATS[fmt][1]}"), 60)
        n = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0",
                            str(tmp_path / f"m.{asm.FORMATS[fmt][1]}")], capture_output=True, text=True, check=True).stdout.strip().strip(",")
        return int(n), i
    out = runner._assemble(uuid.uuid4(), {**base, "clips": [clip(a), clip(b), clip(a)]})
    n, i = frames()
    assert out["frames"] == n == 25 * 3 + 5 * 2 and out["rate"] == 25
    assert sum(int(s.get("channels") or 0) for s in i["streams"] if s["codec_type"] == "audio") == 2
    edl = asm.parse_edl("001 AX V C 10:00:00:10 10:00:00:20 01:00:00:00 01:00:00:10\n002 AX V C 10:00:00:00 10:00:00:05 01:00:00:15 01:00:00:20\n")
    runner._assemble(uuid.uuid4(), {**base, "clips": [clip(a, event=e) for e in edl["events"]]})
    assert frames()[0] == 20                                        # 10 images, 5 de noir, 5 images
