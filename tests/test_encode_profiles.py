"""Paramètres → Profils d'encodage : droits, réglages contrôlés, présence dans les briques, valeurs figées au lancement d'un
job, modification appliquée aux jobs suivants, suppression refusée tant qu'un workflow emploie le profil."""
import uuid

import pytest
from sqlalchemy import select

from mam.models import AssetStatus, WorkflowMediaJob
from mam.workflows import media_ops
from tests.test_workflows import add_asset, drain, grant, link, node, world  # noqa: F401

WEB = {"container": "mp4", "video_codec": "h264", "rate_control": "bitrate", "video_bitrate": 6000, "audio_codec": "aac"}
URL = "/settings/encode-profiles"


@pytest.fixture
def admin(world):
    client, Session, h, ids = world
    with Session() as s:
        grant(s, ids["alice"], "settings.manage")
        s.commit()
    return client, Session, h["alice"], ids


def _wf(client, h, brick, **params):
    return client.post("/workflows", headers=h, json={"name": "Livraison", "graph": {
        "nodes": [node("t", "manual"), node("o", brick, **params)], "edges": [link("t", "o")]}})


def test_rights_and_checks(world):
    client, Session, h, ids = world
    assert client.get(URL, headers=h["bob"]).status_code == 403
    out = client.get(URL, headers=h["alice"]).json()
    assert out["items"] == [] and {p["key"] for p in out["params"]} >= {"container", "crf", "loudness"}
    assert not {"source", "profile", "filename"} & {p["key"] for p in out["params"]} and out["builtin"]
    assert client.post(URL, headers=h["alice"], json={"name": "Web", "values": WEB}).status_code == 403
    with Session() as s:
        grant(s, ids["alice"], "settings.manage")
        s.commit()
    bad = client.post(URL, headers=h["alice"], json={"name": "Web", "values": {**WEB, "video_codec": "prores"}})
    assert bad.status_code == 422 and bad.json()["detail"][0]["loc"][-1] == "video_codec"
    ok = client.post(URL, headers=h["alice"], json={"name": " Web  6 ", "values": {**WEB, "filename": "x", "source": "proxy"}})
    assert ok.status_code == 201 and ok.json()["name"] == "Web 6" and ok.json()["output"] is True
    assert "filename" not in ok.json()["values"] and "source" not in ok.json()["values"]
    assert client.post(URL, headers=h["alice"], json={"name": "web 6", "values": WEB}).status_code == 409
    assert client.delete(f"{URL}/{ok.json()['id']}", headers=h["alice"]).status_code == 204
    assert client.delete(f"{URL}/{ok.json()['id']}", headers=h["alice"]).status_code == 404


@pytest.mark.parametrize("brick,key,extra", [("media.transcode", "profile", {}), ("media.overlay", "output", {"text": "A"})])
def test_profile_in_bricks_is_frozen_per_run(admin, brick, key, extra):
    client, Session, h, ids = admin
    pid = client.post(URL, headers=h, json={"name": "Web 6", "values": WEB}).json()["id"]
    catalog = {b["key"]: {p["key"]: p for p in b["params"]} for b in client.get("/workflows/bricks", headers=h).json()["bricks"]}
    for b, k in (("media.transcode", "profile"), ("media.overlay", "output"), ("media.convert", "output"), ("media.slate", "output"), ("media.subtitles", "output")):
        assert catalog[b][k]["choices"][pid] == "Web 6", b
    assert catalog["media.transcode"]["profile"]["presets"][pid]["values"]["video_bitrate"] == 6000
    wf = _wf(client, h, brick, **{key: pid}, **extra)
    assert wf.status_code == 201, wf.text
    params = wf.json()["graph"]["nodes"][1]["params"]
    assert params[key] == pid and "output_values" not in params
    assert client.get(URL, headers=h).json()["items"][0]["used_by"] == ["Livraison"]
    assert client.delete(f"{URL}/{pid}", headers=h).status_code == 409

    def launch():
        r = client.post(f"/workflows/{wf.json()['id']}/runs", headers=h, json={"asset_id": str(add_asset(Session, ids["rushes"], status=AssetStatus.INDEXED))})
        assert r.status_code == 201, r.text
        drain(Session)
        with Session() as s:
            job = s.scalar(select(WorkflowMediaJob).where(WorkflowMediaJob.run_id == uuid.UUID(r.json()["id"])))
            options = job.params["options"]
            return options["video_bitrate"] if key == "profile" else media_ops.clean_op("overlay", options)["enc"]["video_bitrate"]
    assert launch() == 6000
    assert client.put(f"{URL}/{pid}", headers=h, json={"name": "Web 9", "values": {**WEB, "video_bitrate": 9000}}).status_code == 200
    assert launch() == 9000                                   # workflow inchangé : réglages actuels du profil


def test_copy_profiles_stay_out_of_output_formats(admin):
    client, _, h, _ = admin
    values = {"container": "mov", "video_codec": "copy", "audio_codec": "aac"}
    made = client.post(URL, headers=h, json={"name": "Copie image", "values": values}).json()
    assert made["output"] is False
    assert _wf(client, h, "media.overlay", text="A", output=made["id"]).status_code == 422
    assert _wf(client, h, "media.overlay", text="A", output="u_absent").status_code == 422
    web = client.post(URL, headers=h, json={"name": "Web", "values": WEB}).json()["id"]
    assert _wf(client, h, "media.overlay", text="A", output=web).status_code == 201
    r = client.put(f"{URL}/{web}", headers=h, json={"name": "Web", "values": values})
    assert r.status_code == 409


def test_imported_workflow_keeps_the_settings_of_an_unknown_profile(admin):
    client, _, h, _ = admin
    wf = _wf(client, h, "media.transcode", profile="u_ailleurs", **WEB)
    assert wf.status_code == 201, wf.text
    p = wf.json()["graph"]["nodes"][1]["params"]
    assert p["profile"] == "custom" and p["video_bitrate"] == 6000


def _args(**p):
    from mam.workflows import media
    o = media.clean_transcode({"container": "mp4", "video_codec": "h264", "audio_codec": "aac", **p})
    return " ".join(media._video_args(o, False, 2)), " ".join(media._nvenc_args(o)) if o["video_codec"] in ("h264", "h265") else ""


def test_vbr_cbr_and_gop_arguments():
    from mam.workflows import media
    cpu, gpu = _args(rate_control="bitrate", video_bitrate=5000)                      # anciens réglages : inchangés
    assert cpu.endswith("-b:v 5000k -maxrate 5000k -bufsize 10000k") and gpu.endswith("-rc vbr -b:v 5000k -maxrate 5000k -bufsize 10000k")
    cpu, gpu = _args(rate_control="bitrate", video_bitrate=5000, max_bitrate=8000, gop=50, b_frames="2")
    assert "-b:v 5000k -maxrate 8000k -bufsize 16000k -g 50 -bf 2" in cpu and gpu.endswith("-maxrate 8000k -bufsize 16000k -g 50 -bf 2")
    cpu, gpu = _args(rate_control="cbr", video_bitrate=5000, gop=25)
    assert "-minrate 5000k -maxrate 5000k -bufsize 5000k -x264-params nal-hrd=cbr -g 25" in cpu
    assert "-rc cbr -b:v 5000k -maxrate 5000k -bufsize 5000k -g 25" in gpu and "minrate" not in gpu
    assert _args(gop=1)[1].endswith("-g 0") and _args(gop=1)[0].endswith("-g 1 -bf 0") and _args(gop=3)[1].endswith("-g 3 -bf 1") and "-g" not in _args()[0].split()
    assert "strict-cbr=1" in _args(video_codec="h265", rate_control="cbr")[0]
    for bad, field in (({"video_codec": "av1", "rate_control": "cbr"}, "rate_control"), ({"rate_control": "bitrate", "video_bitrate": 5000, "max_bitrate": 100}, "max_bitrate"),
                       ({"gop": 4, "b_frames": "3"}, "b_frames"), ({"gop": 601}, "gop")):
        with pytest.raises(media.OptionError) as exc:
            _args(**bad)
        assert field in exc.value.errors, bad
    m = media.clean_transcode({"container": "mxf", "video_codec": "mpeg2", "audio_codec": "pcm_s24le"})
    assert m["rate_control"] == "bitrate"
