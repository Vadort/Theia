"""Brique « Texte à l'image (OCR) » : arguments FFmpeg, lecture du TSV de Tesseract, fusion des passages, exécution
sur le worker (FFmpeg et Tesseract simulés), marqueurs du lecteur et champ de métadonnées."""
import re
import shutil
import subprocess
import os

from sqlalchemy import select

from mam.models import Asset, AssetMarker
import pytest

from mam.workflows import ocr
from tests.test_workflow_media import H264, fake_probe, media_world, one_run, steps_of, work  # noqa: F401
from tests.test_workflows import add_asset, graph_body, index, link, node, world  # noqa: F401

TSV_HEAD = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"


def tsv(*words):
    return TSV_HEAD + "".join(f"5\t1\t1\t1\t{line}\t{i}\t0\t0\t1\t1\t{conf}\t{w}\n" for i, (line, w, conf) in enumerate(words))


def test_args_tsv_and_merge():
    o = {"mode": "interval", "interval": 2.0, "threshold": 30.0, "zone": "bottom"}
    args = ocr.ocr_args("/w/s.mp4", "/w", o)
    vf = args[args.index("-vf") + 1]
    assert vf.startswith("fps=1/2,crop=iw:ih/3:0:ih*2/3,") and "frames.txt" in vf and args[-1] == "/w/frames/f%06d.png"
    scenes = ocr.ocr_args("/s", "/w", {**o, "mode": "scenes", "zone": "full"})
    assert scenes[scenes.index("-vf") + 1].startswith("select='eq(n\\,0)+gt(scene\\,0.300)',scale=")
    text = ocr.parse_tsv(tsv((1, "Jean", 91), (1, "DUPONT", 88), (1, "|", 95), (2, "Maire", 40), (3, ".", 99)), 60)
    assert text == "Jean DUPONT"
    segs = ocr.merge([0, 2, 4, 6, 8], ["Jean DUPONT", "jean dupont!", "", "Météo", "Meteo"], 2)
    assert segs == [{"start": 0, "end": 4, "text": "Jean DUPONT"}, {"start": 6, "end": 10, "text": "Météo"}]


def test_ocr_brick_markers_and_field(media_world, monkeypatch):
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    from mam.models import MetadataField
    with Session() as s:
        s.add(MetadataField(key="textes", label="Textes à l'image", type="text"))
        s.commit()

    def fake_ff(args, timeout, **kw):
        work = os.path.dirname(args[-1].replace("/frames/f%06d.png", "/x"))
        with open(os.path.join(work, "frames.txt"), "w") as f:
            for i, t in enumerate((0.0, 2.0, 4.0)):
                f.write(f"frame:{i} pts:{int(t * 25)} pts_time:{t}\n")
        for i in range(3):
            open(os.path.join(work, "frames", f"f{i + 1:06d}.png"), "wb").close()
    readings = iter([tsv((1, "JEAN", 90), (1, "DUPONT", 90)), tsv((1, "Jean", 90), (1, "Dupont", 90)), tsv()])
    monkeypatch.setattr(ocr, "run_tesseract", lambda path, langs, psm=11: next(readings))
    r = client.post("/workflows", headers=h["alice"], json=graph_body(ids, [
        node("o", "media.ocr", source="original", zone="bottom", target="both", field="textes", interval=2)], [link("t", "o")]))
    assert r.status_code == 201, r.text
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        base.objects[s.get(Asset, a).storage_key] = (b"V", "video/mp4")
    index(Session, a)
    from mam.workflows import media
    run_ = media.MediaRunner(Session, storage, str(tmp_path), ffmpeg=fake_ff, probe=fake_probe(H264), require_mount=False)
    work(Session, run_)
    run = one_run(Session)
    st = steps_of(Session, run.id)["o"]
    assert run.status == "succeeded", st.error
    assert st.output["vars"]["count"] == 1 and st.output["vars"]["first"] == "JEAN DUPONT"
    with Session() as s:
        marks = s.scalars(select(AssetMarker).where(AssetMarker.asset_id == a)).all()
        assert [(m.kind, m.tc, m.duration, m.label) for m in marks] == [("ocr", 0.0, 4.0, "JEAN DUPONT")]
        assert s.get(Asset, a).fields["textes"] == "JEAN DUPONT"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg absent")
def test_ocr_by_scene_reports_progress_on_a_still_video(tmp_path):
    """Vidéo fixe : une seule image à lire, mais FFmpeg (7.1, celui de Theia) doit annoncer son avancement jusqu'au bout."""
    (tmp_path / "frames").mkdir()
    src = tmp_path / "s.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=320x180:r=25:d=4", "-c:v", "mpeg4", str(src)], check=True, timeout=60)
    args = ocr.ocr_args(str(src), str(tmp_path), {"mode": "scenes", "threshold": 40, "zone": "full"})
    out = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-progress", "pipe:1", *args], check=True, timeout=60, capture_output=True, text=True).stdout
    assert int(re.findall(r"^frame=\s*(\d+)", out, re.M)[-1]) == 100
    assert len(list((tmp_path / "frames").iterdir())) == 1 and ocr.frame_times((tmp_path / "frames.txt").read_text()) == [0.0]
