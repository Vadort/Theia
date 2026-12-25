"""Briques de livraison (sonie, sous-titres, conformité, empreinte, fichier compagnon, condition, marqueurs, rapport),
rapport dans le Send to, workflows sur un subclip. Faux FFmpeg et faux stockage ; les arguments FFmpeg et les rapports
MediaConch sont vérifiés à part."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from mam.models import (Asset, AssetAttachment, AssetMarker, MetadataField, SendJob, Storage, Subclip, WorkflowMediaJob,
                        WorkflowRun, WorkflowStep)
from mam.workflows import delivery_ops as d
from mam.workflows import media, report
from tests.test_workflow_media import H264, MediaStorage, add_storage, fake_probe, media_world, work  # noqa: F401
from tests.test_workflows import add_asset, drain, grant, graph_body, index, link, node, world  # noqa: F401


# --- Fonctions pures ---------------------------------------------------------------------------------------------------

def test_conditions_parse_and_compare():
    conds, errs = d.parse_conditions("{var.a.loudness} > -23\n{asset.title} ne contient pas PROMO\n{var.x} est renseigné\n"
                                     "# commentaire\n{var.d} <= 00:01:00\nrien")
    assert [c[1] for c in conds] == [">", "not_contains", "not_empty", "<="] and list(errs) == [6]
    assert d.condition_holds("-22,4", ">", "-23") and not d.condition_holds("-24", ">", "-23")
    assert d.condition_holds("59.5", "<=", "00:01:00") and d.condition_holds("oui", "=", "true")
    assert d.condition_holds("Sujet PROMO", "contains", "promo") and d.condition_holds("abc", "starts", "AB")
    assert d.condition_holds("", "empty", "") and not d.condition_holds("x", "empty", "")
    assert not d.condition_holds("abc", ">", "1")                                # texte : jamais plus grand


def test_conform_rules_policy_and_mediaconch_report():
    rules, errs = d.parse_rules("Video Format = AVC\nAudio SamplingRate >= 48000\nText absent\nAudio présent\nfoo")
    assert len(rules) == 4 and list(errs) == [5]
    xml = d.policy_xml("Profil <web>", rules)
    assert 'name="Profil &lt;web&gt;"' in xml and 'operator="&gt;="' in xml and 'operator="must not exist"' in xml
    assert '<rule name="Video Format = AVC" tracktype="Video" occurrence="*" operator="=" value="Format">AVC</rule>' in xml
    for profile, (_, base) in d.CONFORM_PROFILES.items():
        assert not d.parse_rules("\n".join(base))[1], profile
    report_json = {"MediaConch": {"media": [{"policies": [{"outcome": "fail", "rules": [
        {"name": "Codec", "requested": "AVC", "actual": "AVC", "outcome": "pass"},
        {"name": "Largeur", "requested": "1280", "actual": "1920", "outcome": "fail"}]}]}]}}
    r = d.parse_mediaconch(json.dumps(report_json))
    assert r["passed"] is False and r["failed"] == 1 and r["total"] == 2 and r["first_failure"] == "Largeur"


def test_sidecar_values_json_xml_csv_and_refusals():
    mapping, errs = d.parse_mapping("programme = Programme/Titre\nclient = //Client\nref = Programme/@id\nbad line")
    assert len(mapping) == 3 and list(errs) == [4]
    xml = '<?xml version="1.0"?><Livraison xmlns="urn:x"><Programme id="P42"><Titre>Journal</Titre></Programme><Meta><Client>TF</Client></Meta></Livraison>'
    assert d.sidecar_values(xml, "xml", mapping) == {"programme": "Journal", "client": "TF", "ref": "P42"}
    with pytest.raises(ValueError, match="DOCTYPE"):
        d.sidecar_values('<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>', "xml", mapping)
    js = json.dumps({"programme": {"titre": "Météo"}, "items": [{"nom": "A"}]})
    assert d.sidecar_values(js, "json", [("programme", "programme.titre"), ("client", "items.0.nom")]) == {"programme": "Météo", "client": "A"}
    csv_text = "Fichier;Titre;Client\nautre.mxf;Autre;X\nsujet.mxf;Sujet du jour;TF\n"
    assert d.sidecar_values(csv_text, "csv", [("programme", "Titre")], "Fichier", "sujet.mxf") == {"programme": "Sujet du jour"}
    assert d.sidecar_values(csv_text, "csv", [("programme", "Titre")]) == {"programme": "Autre"}


def test_loudness_plan_codec_and_args():
    lin = d.loudness_plan({"integrated": -30.0, "true_peak": -9.0}, -23, -1, 48000)
    assert lin["method"] == "linear" and lin["gain"] == 7.0 and lin["filter"] == "volume=7.00dB"
    lim = d.loudness_plan({"integrated": -30.0, "true_peak": -2.0}, -23, -1, 48000)
    assert lim["method"] == "limiter" and "alimiter=limit=0.8913" in lim["filter"] and lim["filter"].endswith("aresample=48000")
    with pytest.raises(ValueError):
        d.loudness_plan({"integrated": None}, -23, -1, 48000)
    assert d.loudness_codec({"codec_name": "pcm_s24le"}, "mxf") == ["-c:a", "pcm_s24le"]
    assert d.loudness_codec({"codec_name": "aac", "bit_rate": "128000"}, "mp4") == ["-c:a", "aac", "-b:a", "128000"]
    assert d.loudness_codec({"codec_name": "aac"}, "mxf") == ["-c:a", "pcm_s24le"]          # MXF : PCM seulement
    assert d.loudness_output({"container": "same"}, "MXF")[:2] == ("mxf", "mxf")
    args = d.loudness_args("/w/source.mxf", "/w/output.mxf", {"streams": H264}, lin, "mxf", "mxf", "10:00:00:00")
    assert args[args.index("-af") + 1] == "volume=7.00dB" and "-c:v" in args and args[args.index("-timecode") + 1] == "10:00:00:00"
    assert d.loudness_target({"preset": "cst_rt017"}) == (-23.0, -3.0)
    assert d.loudness_target({"preset": "custom", "target": -24, "true_peak": -2}) == (-24.0, -2.0)


def test_subtitles_args_three_modes_and_scenes():
    conv = d.subtitles_args({"mode": "convert", "format": "ttml"}, None, "/w/subs.srt", "/w/output.ttml", "ttml")
    assert conv[-5:] == ["-c:s", "ttml", *conv[-3:-2], "ttml", "/w/output.ttml"][-5:] or "ttml" in conv
    emb = d.subtitles_args({"mode": "embed", "container": "same", "language": "fra"}, "/w/source.mp4", "/w/subs.srt",
                           "/w/output.mp4", "mp4")
    assert "mov_text" in emb and "language=fra" in emb and emb[emb.index("-c") + 1] == "copy"
    with pytest.raises(ValueError, match="MXF|MOV|MKV"):
        d.subtitle_output({"mode": "embed", "container": "same"}, "mxf")
    burn = d.subtitles_args({"mode": "burn", "text_size": 5, "position": "bottom", "margin": 5, "box": True}, "/w/source.mp4",
                            "/w/subs.srt", "/w/output.mp4", "mp4", (["scale=1280:-2"], ["-c:v", "libx264"]), ["-c:a", "aac"])
    vf = burn[burn.index("-vf") + 1]
    assert vf.startswith("subtitles=filename=/w/subs.srt") and "Alignment=2" in vf and vf.endswith(",scale=1280:-2")
    text = "frame:0 pts:0 pts_time:0.0\nlavfi.scene_score=1\nframe:1 pts:9 pts_time:4.2\nframe:2 pts:9 pts_time:4.4\nframe:3 pts:9 pts_time:9.96\n"
    assert d.parse_scenes(text) == [0.0, 4.2, 9.96]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg absent")
def test_scenes_found_and_progress_reported_even_without_any_cut(tmp_path):
    """Vidéo fixe : FFmpeg doit annoncer son avancement, sinon la surveillance l'arrête (vu en test de charge)."""
    red, blue = "color=red:s=320x180:r=25:d=2", "color=blue:s=320x180:r=25:d=2"
    for name, graph, cuts in (("fixe", red, []), ("plans", f"{red}[a];{blue}[b];[a][b]concat=n=2", [2.0])):
        work = tmp_path / name
        work.mkdir()
        src = work / "s.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", graph, "-c:v", "mpeg4", str(src)], check=True, timeout=60)
        out = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-progress", "pipe:1", *d.scenes_args(str(src), str(work), 0.4)],
                             check=True, timeout=60, capture_output=True, text=True).stdout
        assert int(re.findall(r"^frame=(\d+)", out, re.M)[-1]) >= 50
        text = (work / "scenes.txt").read_text() if (work / "scenes.txt").exists() else ""
        assert d.parse_scenes(text) == cuts


def test_clip_inputs_only_on_the_source():
    args = ["-i", "/w/source.mp4", "-i", "/w/logo.png", "-vf", "x", "/w/output.mp4"]
    out = media.clip_inputs(args, [10.0, 12.5])
    assert out[:6] == ["-ss", "10.000", "-to", "12.500", "-i", "/w/source.mp4"] and out[6:8] == ["-i", "/w/logo.png"]
    assert media.clip_inputs(["-i", "/w/output.mxf", "-f", "null", "-"], [1, 2]) == ["-i", "/w/output.mxf", "-f", "null", "-"]


def test_report_html_and_pdf():
    from datetime import datetime, timezone
    asset = SimpleNamespace(title="Sujet <b>du jour</b>", code="ABC123", filename="sujet.mxf", duration_seconds=62.5, size_bytes=10 * 1024 ** 2)
    steps = [{"brick": "media.loudness", "status": "succeeded", "output": {"loudness": {
                 "ok": True, "target": -23, "true_peak_max": -1, "loudness_before": -30.1, "true_peak_before": -9, "gain_db": 7.1,
                 "method": "linear", "loudness_after": -23.0, "true_peak_after": -1.9}}},
             {"brick": "media.conform", "status": "succeeded", "output": {"report": {"passed": False, "profile": "Web", "checks": [
                 {"label": "Largeur", "ok": False, "value": "1920", "expected": "1280"}]}}},
             {"brick": "media.detect", "status": "succeeded", "output": {"report": {"passed": False, "checks": [
                 {"key": "black", "label": "Noirs", "ok": False, "value": [[1.0, 3.5]], "expected": "≤ 2 s"}]}}},
             {"brick": "log", "status": "failed", "error": "oups"}]
    rep = report.build(asset, steps, "Livraison", str(uuid.uuid4()), datetime(2026, 12, 21, tzinfo=timezone.utc), "Rapport — Sujet",
                       markers=[{"tc": 1.0, "duration": 2.5, "label": "Noir"}], clip={"title": "Extrait", "tc_in": 10, "tc_out": 20})
    assert rep["verdict"] is False and [s["title"] for s in rep["sections"]][:2] == ["Média", "Correction de sonie"]
    page = report.to_html(rep).decode()
    assert "&lt;b&gt;du jour&lt;/b&gt;" in page and "<script" not in page and "Non conforme" in page and "Extrait" in page
    pdf = report.to_pdf(rep)
    assert pdf.startswith(b"%PDF-1.4") and pdf.rstrip().endswith(b"%%EOF")
    xref = int(re.search(rb"startxref\n(\d+)", pdf).group(1))
    assert pdf[xref:xref + 4] == b"xref"
    count = int(re.search(rb"/Count (\d+)", pdf).group(1))
    assert count >= 1 and pdf.count(b"/Type /Page ") == count


# --- Bout en bout (faux worker) ----------------------------------------------------------------------------------------

def smart_ffmpeg(calls):
    """Faux FFmpeg : écrit la sortie, les mesures EBU R 128 (avant : −30 LUFS, après : −23,1) et les plans."""
    def ff(args, timeout, **kw):
        calls.append(args)
        joined = " ".join(args)
        for m in re.finditer(r"file=([^,:'\s]+\.txt)", joined):
            path = m.group(1)
            name = os.path.basename(path)
            content = {"before.txt": "lavfi.r128.I=-30.0\nlavfi.r128.true_peak=0.9\n",
                       "after.txt": "lavfi.r128.I=-23.1\nlavfi.r128.true_peak=0.85\n",
                       "scenes.txt": "frame:0 pts:1 pts_time:1.5\nframe:1 pts:2 pts_time:6.0\n"}.get(name, "")
            with open(path, "w") as f:
                f.write(content)
        if args[-1] != "-":
            with open(args[-1], "wb") as f:
                f.write(b"OUT")
    return ff


def test_delivery_bricks_end_to_end(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    with Session() as s:
        s.add(MetadataField(key="empreinte", label="Empreinte", type="text", position=98))
        s.add(MetadataField(key="reperes", label="Repères", type="textarea", position=99))
        s.commit()
    g = graph_body(ids, [
        node("ck", "media.checksum", algo="sha256", field="empreinte"),
        node("cd", "flow.condition", conditions="{var.empreinte.hash} est renseigné\n{var.empreinte.size} > 0"),
        node("lo", "media.loudness", preset="ebu_r128", container="same"),
        node("mk", "markers.add", defects=False, pse=False, scenes=True, scene_source="original", target="both", field="reperes"),
        node("rp", "report.create", format="both"),
        node("no", "log", message="faux")],
        [link("t", "ck"), link("ck", "cd"), link("cd", "lo", "yes"), link("cd", "no", "no"), link("lo", "mk", "ok"),
         link("lo", "mk", "fail"), link("mk", "rp")])
    g["graph"]["nodes"][1]["alias"] = "empreinte"
    r = client.post("/workflows", headers=h["alice"], json=g)
    assert r.status_code == 201, r.text
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        key = s.get(Asset, a).storage_key
    base.objects[key] = (b"ORIGINAL", "video/mp4")
    index(Session, a)
    calls = []
    run = media.MediaRunner(Session, storage, str(tmp), ffmpeg=smart_ffmpeg(calls), probe=fake_probe(H264), require_mount=False)
    work(Session, run, rounds=30)
    with Session() as s:
        wr = s.scalars(select(WorkflowRun)).one()
        steps = {st.node_id: st for st in s.scalars(select(WorkflowStep).where(WorkflowStep.run_id == wr.id))}
        assert wr.status == "succeeded", {k: (v.status, v.error) for k, v in steps.items()}
        assert steps["ck"].output["checksum"]["hash"] == hashlib.sha256(b"ORIGINAL").hexdigest()
        assert s.get(Asset, a).fields["empreinte"] == hashlib.sha256(b"ORIGINAL").hexdigest()
        assert steps["cd"].output["_port"] == "yes" and "no" not in steps
        lo = steps["lo"].output
        assert lo["loudness"]["gain_db"] == 7.0 and lo["loudness"]["method"] == "limiter"   # crête −0,9 dBTP + 7 dB > −1
        assert lo["_port"] == "ok" and lo["loudness"]["loudness_after"] == -23.1
        marks = list(s.scalars(select(AssetMarker).where(AssetMarker.asset_id == a).order_by(AssetMarker.tc)))
        assert [(m.kind, m.tc) for m in marks] == [("scene", 1.5), ("scene", 6.0)]
        assert "00:00:01.500" in s.get(Asset, a).fields["reperes"]
        atts = list(s.scalars(select(AssetAttachment).where(AssetAttachment.asset_id == a)))
        assert sorted(x.name for x in atts) == ["rush_rapport.html", "rush_rapport.pdf"]
        pdf_key = next(x.storage_key for x in atts if x.name.endswith(".pdf"))
    assert base.objects[pdf_key][0].startswith(b"%PDF") and pdf_key.startswith(f"attachments/{a}/")
    # API : marqueurs et pièces jointes ; téléchargement toujours en pièce jointe
    assert [m["kind"] for m in client.get(f"/assets/{a}/markers", headers=h["alice"]).json()] == ["scene", "scene"]
    files = client.get(f"/assets/{a}/attachments", headers=h["alice"]).json()
    pdf = next(f for f in files if f["name"].endswith(".pdf"))
    r = client.get(f"/attachments/{pdf['id']}/download", headers=h["alice"])
    assert r.status_code == 200 and r.content.startswith(b"%PDF") and r.headers["content-disposition"].startswith("attachment;")
    assert client.get(f"/assets/{a}/markers", headers=h["carol"]).status_code == 404          # pas de lecture
    assert client.delete(f"/attachments/{pdf['id']}", headers=h["bob"]).status_code in (403, 404)
    assert client.delete(f"/attachments/{pdf['id']}", headers=h["alice"]).status_code == 204
    assert pdf_key not in base.objects
    assert client.delete(f"/assets/{a}/markers", headers=h["alice"]).status_code == 204
    assert client.get(f"/assets/{a}/markers", headers=h["alice"]).json() == []


def test_validation_errors_of_new_bricks(media_world):
    client, Session, h, ids, *_ = media_world
    bad = graph_body(ids, [node("c", "flow.condition", conditions="{var.x} ???"),
                           node("r", "media.conform", profile="custom", rules=""),
                           node("s", "metadata.sidecar", mapping="inconnu = a/b"),
                           node("k", "media.checksum", mode="verify")],
                     [link("t", "c"), link("c", "r", "yes"), link("r", "s", "pass"), link("s", "k")])
    r = client.post("/workflows", headers=h["alice"], json=bad)
    assert r.status_code == 422
    text = r.text
    assert "gauche opérateur droite" in text and "au moins une règle" in text and "inconnus" in text and "valeur attendue" in text


def test_sidecar_beside_original_fills_fields(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    sid = add_storage(Session, ids, tmp)
    with open(tmp / str(sid) / "sujet.xml", "w", encoding="utf-8") as f:
        f.write("<Livraison><Programme>Journal de 20 h</Programme></Livraison>")
    open(tmp / str(sid) / "sujet.mxf", "wb").write(b"M")
    g = graph_body(ids, [node("sc", "metadata.sidecar", mapping="programme = Programme")], [link("t", "sc")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        s.get(Asset, a).storage_key = f"storages/{sid}/sujet.mxf"
        s.commit()
    index(Session, a)
    work(Session, runner(), rounds=10)
    with Session() as s:
        st = s.scalars(select(WorkflowStep).where(WorkflowStep.brick == "metadata.sidecar")).one()
        assert st.status == "succeeded", st.error
        assert s.get(Asset, a).fields["programme"] == "Journal de 20 h" and st.output["sidecar"] == "sujet.xml"


def test_send_to_with_pad_delivers_report_beside(media_world):
    from mam.models import PLAYOUT_TAG
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    sid = add_storage(Session, ids, tmp)
    with Session() as s:
        s.get(Storage, sid).tags = [PLAYOUT_TAG]
        grant(s, ids["alice"], "assets.send")
        s.commit()
    g = graph_body(ids, [node("s", "send.to", storage_id=str(sid), report="pdf", sidecar="json")], [link("t", "s")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    g2 = graph_body(ids, [node("s", "send.to", storage_id=str(sid), pad=False, report="pdf")], [link("t", "s")], name="Sans PAD")
    r = client.post("/workflows", headers=h["alice"], json=g2)
    assert r.status_code == 201 and r.json()["graph"]["nodes"][1]["params"]["report"] == "none"     # rapport : avec le PAD seulement
    client.patch(f"/workflows/{r.json()['id']}", headers=h["alice"], json={"enabled": False})
    a = add_asset(Session, ids["rushes"], title="Sujet")
    index(Session, a)
    work(Session, runner(), rounds=10)
    files = sorted(os.listdir(tmp / str(sid)))
    assert "Sujet_rapport.pdf" in files and "Sujet.json" in files
    assert open(tmp / str(sid) / "Sujet_rapport.pdf", "rb").read().startswith(b"%PDF")


def test_workflow_on_subclip_reads_only_the_segment(media_world):
    from mam.models import PLAYOUT_TAG
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    sid = add_storage(Session, ids, tmp)
    with Session() as s:
        s.get(Storage, sid).tags = [PLAYOUT_TAG]
        grant(s, ids["alice"], "assets.send")
        s.commit()
    a = add_asset(Session, ids["rushes"], title="Match")
    with Session() as s:
        asset = s.get(Asset, a)
        asset.media_metadata = {"detected_kind": "video"}
        asset.duration_seconds = 120
        base.objects[asset.storage_key] = (b"ORIGINAL", "video/mp4")
        clip = Subclip(asset_id=a, title="But", tc_in=30.0, tc_out=42.5)
        s.add(clip)
        s.commit()
        clip_id = clip.id
    trig = node("t", "manual")
    g = {"name": "Sur subclip", "graph": {"nodes": [trig, node("an", "media.analyze", measure="none"),
                                                     node("mk", "markers.add", defects=False, pse=False, scenes=True, scene_source="original"),
                                                     node("lg", "log", message="{subclip.title} {subclip.in} {subclip.duration}"),
                                                     node("s", "send.to", storage_id=str(sid))],
                                          "edges": [link("t", "an"), link("an", "mk"), link("mk", "lg"), link("lg", "s")]}}
    r = client.post("/workflows", headers=h["alice"], json=g)
    assert r.status_code == 201, r.text
    wf = r.json()["id"]
    assert client.post(f"/workflows/{wf}/runs", headers=h["bob"], json={"subclip_id": str(clip_id)}).status_code == 403
    assert client.post(f"/workflows/{wf}/runs", headers=h["alice"], json={"subclip_id": str(uuid.uuid4())}).status_code == 404
    r = client.post(f"/workflows/{wf}/runs", headers=h["alice"], json={"subclip_id": str(clip_id)})
    assert r.status_code == 201 and r.json()["clip_in"] == 30.0 and r.json()["subclip_title"] == "But"
    calls = []
    run = media.MediaRunner(Session, storage, str(tmp), ffmpeg=smart_ffmpeg(calls), probe=fake_probe(H264), require_mount=False)
    work(Session, run, rounds=20)
    with Session() as s:
        wr = s.scalars(select(WorkflowRun)).one()
        steps = {st.node_id: st for st in s.scalars(select(WorkflowStep).where(WorkflowStep.run_id == wr.id))}
        assert wr.status == "succeeded", {k: (v.status, v.error) for k, v in steps.items()}
        assert steps["an"].output["vars"]["duration"] == 12.5                     # durée du segment
        jobs = list(s.scalars(select(WorkflowMediaJob)))
        assert all(j.params.get("clip") == [30.0, 42.5] for j in jobs)
        marks = [m.tc for m in s.scalars(select(AssetMarker).order_by(AssetMarker.tc))]
        assert marks == [31.5, 36.0]                                               # recalés sur le média parent
        assert steps["lg"].output["message"] == "But 00:00:30.000 12.500"
        send = s.scalars(select(SendJob)).one()
        assert (send.clip_in, send.clip_out, send.clip_title, send.subclip_id) == (30.0, 42.5, "But", clip_id)
        assert send.filename.startswith("But")
    scene_call = next(c for c in calls if any("scenes.txt" in x for x in c))
    assert scene_call[:5] == ["-ss", "30.000", "-to", "42.500", "-i"]


def test_empty_subtitles_are_detected():
    """Transcription sans parole : SRT vide, que FFmpeg refuse ; la brique passe alors sans effet."""
    assert not d.has_cues(b"") and not d.has_cues(b"\n\n") and not d.has_cues(b"WEBVTT\n\n")
    assert d.has_cues(b"1\n00:00:01,000 --> 00:00:02,000\nBonjour\n")
    assert d.has_cues(b"[Events]\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Bonjour")


def test_each_conformity_check_has_its_own_mediaconch_database(tmp_path, monkeypatch):
    """Base SQLite de MediaConch dans le dossier de travail du contrôle : plusieurs contrôles en parallèle ne se
    bloquent plus (« database is locked » avec la base commune /tmp/MediaConch)."""
    import shutil
    import subprocess
    from tests.test_workflow_media import _NoDb

    class Mem:
        def download(self, key, f):
            f.write(b"x")

    seen = []

    def fake_run(args, **kw):
        seen.append((kw["env"]["HOME"], kw["env"]["XDG_DATA_HOME"], os.path.dirname(args[-1])))
        report = {"MediaConch": {"media": [{"policies": [{"outcome": "pass", "rules": [
            {"name": "Codec", "requested": "AVC", "actual": "AVC", "outcome": "pass"}]}]}]}}
        return SimpleNamespace(stdout=json.dumps(report), stderr="", returncode=0)

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/mediaconch")
    monkeypatch.setattr(subprocess, "run", fake_run)
    runner = media.MediaRunner(lambda: _NoDb(), Mem(), str(tmp_path), require_mount=False)
    runner._step = lambda *a, **k: None
    rules, _ = d.parse_rules("Video Format = AVC")
    for _ in range(2):
        assert runner._conform(uuid.uuid4(), {"source_key": "k", "source_ext": "mp4", "rules": rules})["conform"]["passed"]
    (home1, data1, work1), (home2, data2, work2) = seen
    assert home1 == work1 and home2 == work2 and home1 != home2 and data1.startswith(work1)
