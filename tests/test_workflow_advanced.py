"""Briques avancées des workflows : traitements média (rewrap, timecode, conversion, incrustation, slate, PSE, analyse),
transformation de texte, composition (branches, sous-workflow, pour chaque), attente d'un événement, cadence,
notification, rapport téléchargeable, métadonnées à côté de Send to, accès réseau des scripts."""
import base64
import hashlib
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from mam.models import Asset, AssetStatus, WorkflowMediaJob, WorkflowRun, WorkflowStep
from mam.workflows import media, media_ops
from tests.test_workflow_media import H264, add_storage, media_world, one_run, steps_of, work  # noqa: F401
from tests.test_workflows import add_asset, drain, graph_body, index, link, node, world  # noqa: F401

SECRET = "cle-de-test-des-briques-avancees-0123456789"


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("MAM_SECRET_KEY", SECRET)
    monkeypatch.setenv("MAM_PUBLIC_URL", "https://theia.test")
    from mam import config
    if hasattr(config.get_settings, "cache_clear"):
        config.get_settings.cache_clear()
    yield
    if hasattr(config.get_settings, "cache_clear"):
        config.get_settings.cache_clear()


def advance(Session, rounds=8, step=timedelta(minutes=1)):
    """Moteur sur une horloge qui avance (étapes reportées de quelques secondes reprises au tour suivant)."""
    now = datetime.now(timezone.utc)
    for i in range(rounds):
        drain(Session, now=now + step * (i + 1))


def start(client, h, ids, Session, nodes, edges, name="Graphe", asset=True):
    r = client.post("/workflows", headers=h["alice"], json=graph_body(ids, nodes, edges, name=name))
    assert r.status_code == 201, r.text
    if asset:
        a = add_asset(Session, ids["rushes"])
        index(Session, a)
        return r.json()["id"], a
    return r.json()["id"], None


# --- Timecode, options et arguments FFmpeg -------------------------------------------------------------------------

def test_timecode_math_drop_frame_and_shift():
    assert media_ops.tc_to_frames("10:00:00:00", 25) == 900000
    assert media_ops.frames_to_tc(900000, 25) == "10:00:00:00"
    for n in (0, 1799, 1800, 17982, 107892, 2589407):               # 29,97 drop frame : aller-retour exact
        assert media_ops.tc_to_frames(media_ops.frames_to_tc(n, 29.97), 29.97) == n
    assert media_ops.frames_to_tc(1800, 29.97) == "00:01:00;02"
    assert media_ops.tc_shift("10:00:00:00", "00:00:01:05", 25, True) == "09:59:58:20"
    with pytest.raises(ValueError):
        media_ops.tc_to_frames("10:00:00:25", 25)


def test_op_options_and_ffmpeg_args(tmp_path):
    with pytest.raises(media.OptionError) as e:
        media_ops.clean_op("overlay", {})
    assert "text" in e.value.errors
    with pytest.raises(media.OptionError) as e:
        media_ops.clean_op("convert", {"fps": "keep", "color": "none"})
    assert "fps" in e.value.errors
    with pytest.raises(media.OptionError) as e:
        media_ops.clean_op("timecode", {"mode": "set", "timecode": "25:99"})
    assert "timecode" in e.value.errors
    info = {"streams": [{**H264[0], "tags": {"timecode": "01:00:00:00"}}, H264[1]], "format": {"duration": "12"}}
    rw = media_ops.clean_op("rewrap", {"container": "mxf"})
    a = media_ops.op_args(rw, "/w/s.mp4", "/w/o.mxf", "/w", info, {})
    assert a[a.index("-c") + 1] == "copy" and a[a.index("-timecode") + 1] == "01:00:00:00"
    assert media_ops.output_of(rw)[1] == "mxf"
    cv = media_ops.clean_op("convert", {"fps": "25", "fps_method": "blend", "color": "hdr_sdr"})
    vf = (a := media_ops.op_args(cv, "/w/s", "/w/o.mp4", "/w", info, {}))[a.index("-vf") + 1]
    assert "tonemap=tonemap=hable" in vf and "framerate=fps=25" in vf
    ov = media_ops.clean_op("overlay", {"logo": True, "logo_asset": "A1B2C3", "text": "VALIDATION", "bitc": True})
    a = media_ops.op_args(ov, "/w/s", "/w/o.mp4", "/w", info, {"logo": "/w/logo.png", "text_file": "/w/text.txt"})
    graph = a[a.index("-filter_complex") + 1]
    # Logo : largeur en pourcentage de la vidéo (« iw »), et non de lui-même (« main_w »).
    assert f"scale2ref=w=trunc(iw*{ov['logo_width']}/200)*2" in graph
    assert "scale2ref" in graph and "textfile=/w/text.txt" in graph and "timecode='01\\:00\\:00\\:00'" in graph
    sl = media_ops.clean_op("slate", {"mode": "alone", "bars": 10, "slate": 5, "black": 1})
    a = media_ops.op_args(sl, None, "/w/o.mov", "/w", {}, {"lines_file": "/w/lines.txt"})
    joined = " ".join(a)
    assert "smptehdbars" in joined and "sine=frequency=1000" in joined and "concat=n=3" in joined
    pse = media_ops.clean_op("pse", {"sensitivity": "0.7"})
    a = media_ops.op_args(pse, "/w/s", "-", "/w", info, {})
    assert "photosensitivity=frames=30:threshold=0.7:bypass=1" in a[a.index("-vf") + 1]
    for pix, first in (("yuv420p", "format=yuv420p,photosensitivity"), ("yuv422p10le", "photosensitivity")):
        a = media_ops.op_args(pse, "/w/s", "-", "/w", {"streams": [{"codec_type": "video", "pix_fmt": pix}]}, {})
        assert a[a.index("-vf") + 1].startswith(first)                     # 4:2:2 et 10 bits : jamais convertis en 4:2:0
    # Grande image : réduite par moyenne, aux dimensions de la grille du filtre ; image entière à la demande.
    hd = {"streams": [{"codec_type": "video", "pix_fmt": "yuv420p", "width": 1920, "height": 1080}]}
    a = media_ops.op_args(pse, "/w/s", "-", "/w", hd, {})
    assert a[a.index("-vf") + 1].startswith("scale=480:272:flags=area,format=yuv420p,photosensitivity")
    a = media_ops.op_args(pse, "/w/s", "-", "/w", hd, {"exact": True})
    assert "scale" not in a[a.index("-vf") + 1]


@pytest.mark.parametrize("worst,passes", [("3.2", 1), ("0.3", 1), ("1.04", 2), ("0.9", 2)])
def test_flashes_close_to_the_limit_are_judged_on_the_whole_picture(tmp_path, worst, passes):
    seen = []

    def ffmpeg(args, timeout, **kw):
        seen.append(args[args.index("-vf") + 1])
        (tmp_path / "pse.txt").write_text(f"frame:0 pts:0 pts_time:1.0\nlavfi.photosensitivity.badness={worst if len(seen) == 1 else '0.99'}\n")
    r = media.MediaRunner(None, None, str(tmp_path), ffmpeg=ffmpeg, probe=lambda p, t: {}, require_mount=False)
    r._step = lambda *a, **k: None
    r._ff_attempts = lambda job, attempts, *a: ffmpeg(attempts[-1][1], 1)
    info = {"streams": [{"codec_type": "video", "pix_fmt": "yuv420p", "width": 1920, "height": 1080}], "format": {"duration": "12"}}
    o = media_ops.clean_op("pse", {})
    ffmpeg(media_ops.op_args(o, "/w/s", "-", str(tmp_path), info, {}), 1)
    result = r._pse_result("j", o, "/w/s", str(tmp_path), info)
    assert len(seen) == passes and result["worst"] == (float(worst) if passes == 1 else 0.99)
    assert passes == 1 or "scale" not in seen[1]


def _sound(**kw):
    return {"streams": [{"codec_type": "video"}, {"codec_type": "audio", "channels": 2, "sample_rate": "48000", **kw}], "format": {}}


@pytest.mark.parametrize("r128,info,enc,gain", [
    ({"integrated": -20.0, "true_peak": -8.0, "lra": 5.0}, _sound(), {}, "volume=4.00dB"),
    ({"integrated": -20.0, "true_peak": -3.0, "lra": 5.0}, _sound(), {}, None),                       # crêtes trop hautes après le gain
    ({"integrated": -20.0, "true_peak": -8.0, "lra": 14.0}, _sound(), {}, None),                      # son très dynamique
    ({"integrated": -45.0, "true_peak": -40.0, "lra": 2.0}, _sound(), {}, None),                      # presque muet
    ({"integrated": None, "true_peak": None, "lra": None}, _sound(), {}, None),
    ({"integrated": -20.0, "true_peak": -8.0, "lra": 5.0}, _sound(channels=6), {}, None),
    ({"integrated": -20.0, "true_peak": -8.0, "lra": 5.0}, _sound(sample_rate="44100"), {}, None),
    ({"integrated": -20.0, "true_peak": -8.0, "lra": 5.0}, _sound(), {"channels": "1"}, None),
    ({"integrated": -20.0, "true_peak": -8.0, "lra": 5.0}, _sound(), {"trim_start": 3}, None),
    ({"integrated": -20.0, "true_peak": -8.0, "lra": 5.0}, _sound(), {"loudness": "none"}, None)])
def test_a_constant_gain_replaces_loudnorm_only_when_it_is_enough(tmp_path, r128, info, enc, gain):
    r = media.MediaRunner(None, None, str(tmp_path), ffmpeg=None, probe=lambda p, t: {}, require_mount=False)
    r._step, r._r128 = (lambda *a, **k: None), (lambda *a, **k: r128)
    o = r._steady_gain("j", media.clean_transcode({"loudness": "web", **enc}), "/w/s", info, str(tmp_path))
    args = media.transcode_args("/w/s", "/w/d", o)
    assert o.get("gain_filter") == gain
    assert (args[args.index("-af") + 1] if "-af" in args else None) == (gain or (None if enc.get("loudness") == "none" else "loudnorm=I=-16:TP=-1:LRA=11"))


def test_pse_report_is_indicative():
    text = "".join(f"frame:{i} pts:{i} pts_time:{i / 25}\nlavfi.photosensitivity.badness={2.5 if 50 <= i < 60 else 0.2}\n"
                   for i in range(100))
    r = media_ops.parse_pse(text, 25)
    assert not r["probably_ok"] and r["worst"] == 2.5 and r["segments"] == [(2.0, 2.4)]
    assert "INDICATIVE" in r["disclaimer"] and "Harding" in r["disclaimer"]
    assert media_ops.parse_pse("frame:0 pts_time:0\nlavfi.photosensitivity.badness=0.4\n", 25)["probably_ok"]


# --- Traitements de bout en bout (faux FFmpeg) ---------------------------------------------------------------------

def test_rewrap_and_timecode_bricks_produce_files(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    start(client, h, ids, Session,
          [node("rw", "media.rewrap", container="mov"),
           node("tc", "media.timecode", source="last", mode="set", timecode="{var.tcstart}", container="same"),
           node("v", "var.set", name="tcstart", value="09:59:30:00", type="text")],
          [link("t", "v"), link("v", "rw"), link("rw", "tc")])
    with Session() as s:
        a = s.scalars(select(Asset)).one()
        base.objects[a.storage_key] = (b"ORIGINAL", "video/mp4")
    work(Session, runner())
    run = one_run(Session)
    st = steps_of(Session, run.id)
    assert run.status == "succeeded", {k: (v.status, v.error) for k, v in st.items()}
    assert st["rw"].output["file"]["ext"] == "mov"
    with Session() as s:
        jobs = {j.params["op"]: j for j in s.scalars(select(WorkflowMediaJob)) if j.kind == "op"}
    assert set(jobs) == {"rewrap", "timecode"} and jobs["timecode"].params["texts"]["timecode"] == "09:59:30:00"


def test_pse_brick_routes_by_result(media_world, monkeypatch):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world

    def flashing_ffmpeg(args, timeout, **kw):
        vf = args[args.index("-vf") + 1]
        out = vf.split("file=", 1)[1]
        with open(out, "w") as f:
            f.write("frame:0 pts:0 pts_time:1.0\nlavfi.photosensitivity.badness=3.2\n")
    start(client, h, ids, Session, [node("p", "media.pse"), node("ok", "log", message="ok"), node("ko", "log", message="ko")],
          [link("t", "p"), link("p", "ok", "ok"), link("p", "ko", "check")])
    with Session() as s:
        a = s.scalars(select(Asset)).one()
        base.objects[a.storage_key] = (b"ORIGINAL", "video/mp4")
    r = media.MediaRunner(Session, storage, str(tmp), ffmpeg=flashing_ffmpeg, probe=lambda p, t: {"streams": H264, "format": {"duration": "12"}},
                          require_mount=False)
    work(Session, r)
    run = one_run(Session)
    st = steps_of(Session, run.id)
    assert run.status == "succeeded" and "ko" in st and "ok" not in st
    assert st["p"].output["report"]["kind"] == "pse" and "INDICATIVE" in st["p"].output["report"]["disclaimer"]
    # rapport téléchargeable (texte et JSON), avec l'avertissement
    rep = client.get(f"/workflow-runs/{run.id}/steps/{st['p'].id}/report", headers=h["alice"])
    assert rep.status_code == 200 and "À VÉRIFIER (INDICATIF)" in rep.text and "attachment" in rep.headers["content-disposition"]
    assert client.get(f"/workflow-runs/{run.id}/steps/{st['p'].id}/report?format=json", headers=h["alice"]).json()["kind"] == "pse"
    assert client.get(f"/workflow-runs/{run.id}/steps/{st['ok' if 'ok' in st else 'ko'].id}/report", headers=h["alice"]).status_code == 404


# --- Texte : regex ------------------------------------------------------------------------------------------------

def test_regex_brick_modes_and_timeout(world):
    from mam.workflows import advanced_bricks as ab
    client, Session, h, ids = world
    nodes = [node("x", "var.regex", value="{asset.filename}", mode="extract", pattern=r"^(\w+)\.", name="stem"),
             node("u", "var.regex", value="{var.stem}", mode="case", case="upper", name="big"),
             node("l", "log", message="{var.big}")]
    start(client, h, ids, Session, nodes, [link("t", "x"), link("x", "u"), link("u", "l")])
    drain(Session)
    run = one_run(Session)
    st = steps_of(Session, run.id)
    assert run.status == "succeeded", {k: (v.status, v.error) for k, v in st.items()}
    assert st["l"].output["message"] == "RUSH"
    bad = client.post("/workflows", headers=h["alice"], json=graph_body(ids, [node("x", "var.regex", value="a", mode="extract",
                                                                                     pattern="(", name="z")], [link("t", "x")], name="R2"))
    assert bad.status_code == 422
    slow = node("x", "var.regex", value="a" * 1900 + "b", mode="test", pattern=r"^(a|aa)+$", name="z")
    r = client.post("/workflows", headers=h["alice"], json=graph_body(ids, [slow], [link("t", "x")], name="R3"))
    assert r.status_code == 201, r.text
    index(Session, add_asset(Session, ids["rushes"], title="lent"))
    drain(Session, now=datetime.now(timezone.utc).replace(year=2100))
    with Session() as s:
        step = s.scalars(select(WorkflowStep).where(WorkflowStep.node_id == "x", WorkflowStep.status == "failed")).first()
    assert step is not None and "trop longue" in step.error


# --- Composition ----------------------------------------------------------------------------------------------------

def test_split_and_join_run_branches_in_parallel(world):
    client, Session, h, ids = world
    start(client, h, ids, Session,
          [node("s", "flow.split"), node("a", "log", message="A"), node("b", "log", message="B"),
           node("j", "flow.join"), node("z", "log", message="fin")],
          [link("t", "s"), link("s", "a", "b1"), link("s", "b", "b2"), link("a", "j"), link("b", "j"), link("j", "z")])
    drain(Session)
    run = one_run(Session)
    st = steps_of(Session, run.id)
    assert run.status == "succeeded" and {"a", "b", "j", "z"} <= set(st)
    assert st["z"].from_node_id == "j"


def _callable(client, h, name="Enfant", nodes=None):
    nodes = nodes or [node("l", "log", message="client {var.client}")]
    g = {"name": name, "graph": {"nodes": [node("t", "workflow.call"), *nodes],
                                 "edges": [link("t", nodes[0]["id"])]}}
    r = client.post("/workflows", headers=h["alice"], json=g)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_sub_workflow_passes_variables_and_waits(world):
    client, Session, h, ids = world
    child = _callable(client, h)
    start(client, h, ids, Session,
          [node("c", "flow.call", workflow_id=child, inputs="client = ACME {asset.code}", wait=True),
           node("z", "log", message="après")],
          [link("t", "c"), link("c", "z")])
    advance(Session)
    with Session() as s:
        runs = {r.workflow_id: r for r in s.scalars(select(WorkflowRun))}
    parent = next(r for r in runs.values() if str(r.workflow_id) != child)
    kid = runs[uuid.UUID(child)]
    assert kid.status == "succeeded" and parent.status == "succeeded"
    assert steps_of(Session, kid.id)["l"].output["message"].startswith("client ACME ")
    assert kid.trigger_key.startswith(f"call:{parent.id}:c:d1:")


@pytest.mark.parametrize("wait,expected", [(True, "cancelled"), (False, "running")])
def test_cancel_reaches_the_awaited_sub_workflow(world, wait, expected):
    """Sous-workflow attendu : annulé avec le job. Lancé sans attendre : indépendant, il continue."""
    client, Session, h, ids = world
    child = _callable(client, h)
    start(client, h, ids, Session, [node("c", "flow.call", workflow_id=child, inputs="client = ACME", wait=wait),
                                    node("w", "wait", seconds=3600)], [link("t", "c"), link("c", "w")])
    with Session() as s:
        parent = s.scalars(select(WorkflowRun).where(WorkflowRun.workflow_id != uuid.UUID(child))).one().id
    from mam.workflows import engine
    kid = None
    for _ in range(10):
        engine.process_one(Session)
        with Session() as s:
            kid = s.scalars(select(WorkflowRun.id).where(WorkflowRun.workflow_id == uuid.UUID(child))).first()
        if kid:
            break
    assert kid
    with Session() as s:
        s.get(WorkflowRun, kid).status = "running"
        s.commit()
    assert client.post(f"/workflow-runs/{parent}/cancel", headers=h["alice"]).status_code == 200
    with Session() as s:
        assert s.get(WorkflowRun, kid).status == expected and s.get(WorkflowRun, parent).status == "cancelled"


def test_sub_workflow_cycle_refused_at_save(world):
    client, Session, h, ids = world
    a = _callable(client, h, "A")
    b = _callable(client, h, "B", [node("c", "flow.call", workflow_id=a)])
    r = client.patch(f"/workflows/{a}", headers=h["alice"],
                     json={"graph": {"nodes": [node("t", "workflow.call"), node("c", "flow.call", workflow_id=b)],
                                     "edges": [link("t", "c")]}})
    assert r.status_code == 422 and "boucle de sous-workflows" in r.text


def test_foreach_runs_child_per_list_value(world):
    client, Session, h, ids = world
    child = _callable(client, h, nodes=[node("l", "log", message="{var.item} {var.index}/{var.total}")])
    f = node("f", "flow.foreach", source="list", items="un\ndeux\ntrois", workflow_id=child, parallel=2)
    f["alias"] = "boucle"
    start(client, h, ids, Session,
          [f,
           node("z", "log", message="{var.boucle.succeeded} ok")],
          [link("t", "f"), link("f", "z")])
    with Session() as s:
        wf = s.scalars(select(WorkflowRun)).one()
        g = wf.graph
    advance(Session, 10)
    with Session() as s:
        runs = list(s.scalars(select(WorkflowRun)))
        kids = [r for r in runs if r.trigger_key.startswith("each:")]
        msgs = sorted(st.output["message"] for r in kids for st in s.scalars(select(WorkflowStep).where(
            WorkflowStep.run_id == r.id, WorkflowStep.node_id == "l")))
    assert len(kids) == 3 and all(k.status == "succeeded" for k in kids)
    assert msgs == ["deux 2/3", "trois 3/3", "un 1/3"]
    assert g is not None


# --- Attente d'un événement, cadence ------------------------------------------------------------------------------

def test_webhook_wait_resumes_with_payload(world):
    client, Session, h, ids = world
    w = node("w", "event.wait", mode="webhook", timeout_hours=1)
    w["alias"] = "retour"
    start(client, h, ids, Session, [node("n", "log", message="appel : {hook.retour}"), w, node("z", "log", message="statut {var.retour.status}")],
          [link("t", "n"), link("n", "w"), link("w", "z")])
    drain(Session)
    run = one_run(Session)
    st = steps_of(Session, run.id)
    url = st["n"].output["message"].split("appel : ", 1)[1]
    assert url.startswith(f"https://theia.test/workflow-hooks/{run.id}/w?sig=") and st["w"].status == "on_hold"
    path = url.split("https://theia.test", 1)[1]
    assert client.post(path[:-4] + "0000", json={"status": "ok"}).status_code == 403
    r = client.post(path, json={"status": "validé"})
    assert r.status_code == 200, r.text
    assert client.post(path, json={"status": "encore"}).status_code == 409
    drain(Session)
    st = steps_of(Session, run.id)
    assert st["z"].output["message"] == "statut validé" and one_run(Session).status == "succeeded"


def test_unknown_hook_name_refused(world):
    client, Session, h, ids = world
    r = client.post("/workflows", headers=h["alice"], json=graph_body(ids, [node("n", "log", message="{hook.nulle}")],
                                                                        [link("t", "n")]))
    assert r.status_code == 422 and "adresse de rappel inconnue" in r.text


def test_file_wait_finds_stable_file(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    sid = add_storage(Session, ids, tmp)
    start(client, h, ids, Session,
          [node("w", "event.wait", mode="file", storage_id=str(sid), path="retours/{asset.code}.mxf", stable_seconds=0,
                timeout_hours=2), node("z", "log", message="là")],
          [link("t", "w"), link("w", "z")])
    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    work(Session, runner())
    run = one_run(Session)
    assert steps_of(Session, run.id)["w"].status in ("on_hold", "running")
    with Session() as s:
        code = s.scalars(select(Asset)).one().code
    os.makedirs(tmp / str(sid) / "retours", exist_ok=True)
    (tmp / str(sid) / "retours" / f"{code}.mxf").write_bytes(b"MXF")
    for _ in range(4):
        drain(Session, now=later)
        while runner().run_once():
            pass
    st = steps_of(Session, run.id)
    assert st["w"].status == "succeeded" and st["w"].output["size"] == 3 and "z" in st


def test_schedule_window():
    from mam.workflows.events import next_window
    p = {"start": "20:00", "end": "06:00", "days": "weekdays", "timezone": "Europe/Paris"}
    friday_noon = datetime(2026, 12, 18, 11, 0, tzinfo=timezone.utc)
    assert next_window(friday_noon, p) == datetime(2026, 12, 18, 19, 0, tzinfo=timezone.utc)
    assert next_window(datetime(2026, 12, 19, 3, 0, tzinfo=timezone.utc), p) is None       # nuit de vendredi à samedi
    assert next_window(datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc), p) == datetime(2026, 12, 21, 19, 0, tzinfo=timezone.utc)


# --- Notification ------------------------------------------------------------------------------------------------

def test_notify_channels_settings_and_brick(world, monkeypatch):
    from mam.models import UserCapability
    client, Session, h, ids = world
    with Session() as s:
        s.add(UserCapability(user_id=ids["alice"], capability="settings.manage"))
        s.commit()
    r = client.put("/settings/notify-channels", headers=h["alice"], json={"items": [
        {"id": "regie", "name": "Régie", "kind": "smtp", "host": "smtp.test", "username": "theia", "secret": "motdepasse",
         "from_addr": "theia@test.org"},
        {"id": "salon", "name": "Salon", "kind": "matrix", "homeserver": "https://matrix.test", "room_id": "!abc:matrix.test",
         "secret": "jeton"}]})
    assert r.status_code == 200, r.text
    assert all(x["secret_set"] for x in r.json()["items"]) and "motdepasse" not in r.text
    bad = client.put("/settings/notify-channels", headers=h["alice"], json={"items": [
        {"id": "x", "name": "X", "kind": "matrix", "homeserver": "https://m.test", "room_id": "salon"}]})
    assert bad.status_code == 422
    sent = []
    monkeypatch.setattr("mam.workflows.notify.send_email",
                        lambda ch, to, subject, body, secret: sent.append((to, subject, body, secret)) or "<id@test>")
    start(client, h, ids, Session, [node("n", "notify.send", channel="regie", to="a@test.org, b@test.org",
                                         subject="Prêt : {asset.title}", message="Code {asset.code}")], [link("t", "n")])
    drain(Session)
    run = one_run(Session)
    assert run.status == "succeeded", steps_of(Session, run.id)["n"].error
    to, subject, body, secret = sent[0]
    assert to == ["a@test.org", "b@test.org"] and subject == "Prêt : rush" and body.startswith("Code ") and secret == "motdepasse"


# --- Send to : métadonnées à côté ----------------------------------------------------------------------------------

def test_sidecar_content_json_and_xml(world):
    from mam.workflows.bricks import StepContext, sidecar_content
    client, Session, h, ids = world
    with Session() as s:
        a = s.get(Asset, add_asset(Session, ids["rushes"], title="Sujet <1> & co"))
        a.fields = {"client": "ACME", "pad": True}
        ctx = StepContext(db=s, principal=None, asset=a, params={}, workflow_name="Livraison", run_id="r1")
        data = json.loads(sidecar_content(a, "json", "SUJET.mxf", ctx, {}))
        assert data["media"]["file"] == "SUJET.mxf" and data["fields"]["client"] == "ACME"
        xml = sidecar_content(a, "xml", "SUJET.mxf", ctx, {"client": "Client"}).decode()
    assert "Sujet &lt;1&gt; &amp; co" in xml and '<field key="client" label="Client">ACME</field>' in xml
    assert '<field key="pad" label="pad">true</field>' in xml


# --- Accès réseau des scripts --------------------------------------------------------------------------------------

def test_script_proxy_blocks_every_non_public_address():
    from mam.script_proxy import public_address
    for ip in ("10.0.0.7", "127.0.0.1", "169.254.1.1", "100.64.0.1", "100.127.255.254", "::1", "fd00::1", "::ffff:10.0.0.7",
               "::ffff:100.64.0.1", "0.0.0.0", "224.0.0.1"):
        assert not public_address(ip), ip
    for ip in ("1.1.1.1", "100.63.0.1", "100.128.0.1", "2606:4700:4700::1111", "::ffff:1.1.1.1"):
        assert public_address(ip), ip


def test_script_proxy_credentials_and_decisions():
    from mam import script_proxy as sp
    job = str(uuid.uuid4())
    cred = sp.job_credentials(job, "hosts")
    header = "Basic " + base64.b64encode(cred.encode()).decode()
    assert sp.check_credentials(header) == (job, "hosts")
    forged = "Basic " + base64.b64encode(f"{job}.free:{cred.split(':')[1]}".encode()).decode()
    assert sp.check_credentials(forged) is None and sp.check_credentials(None) is None
    allowed = sp.declared_hosts([{"base_url": "https://api.exemple.org/v1"}, {"base_url": "http://hook.test:8080"}])
    assert allowed == {("api.exemple.org", 443), ("hook.test", 8080)}
    assert sp.decide("hosts", "API.exemple.org", 443, allowed, []) is None
    assert "non déclaré" in sp.decide("hosts", "evil.test", 443, allowed, ["1.1.1.1"])
    assert sp.decide("free", "x.test", 443, set(), ["93.184.216.34"]) is None
    for ip in ("10.0.0.7", "127.0.0.1", "169.254.169.254", "::ffff:192.168.1.1"):
        assert "interne" in sp.decide("free", "x.test", 443, set(), [ip])


def test_launcher_accepts_network_only_for_python_with_proxy():
    from mam.launcher.main import JobIn
    from pydantic import ValidationError
    job = str(uuid.uuid4())
    ok = JobIn(job_id=job, tool="python3", args=["script.py"], timeout_s=60, network="egress",
               proxy_auth=f"{job}.hosts:{'a' * 64}")
    assert ok.network == "egress" and ok.size == "normal"
    with pytest.raises(ValidationError):
        JobIn(job_id=job, tool="python3", args=["script.py"], timeout_s=60, network="egress", proxy_auth="pas-une-signature")


# --- Transcription ------------------------------------------------------------------------------------------------

def test_subtitle_formats():
    from mam.workflows import whisper_job
    segs = [{"start": 0.0, "end": 1.5, "text": " Bonjour."}, {"start": 3661.25, "end": 3662.0, "text": "Au revoir"}]
    assert whisper_job.to_srt(segs) == "1\n00:00:00,000 --> 00:00:01,500\nBonjour.\n\n2\n01:01:01,250 --> 01:01:02,000\nAu revoir\n\n"
    assert whisper_job.to_vtt(segs).startswith("WEBVTT\n\n00:00:00.000 --> 00:00:01.500\nBonjour.")


def test_transcribe_brick_writes_subtitles_and_field(media_world):
    from mam.api.metadata_field_routes import definitions  # noqa: F401  (champ « texte long » créé ci-dessous)
    from mam.models import MetadataField
    from mam.transcoder.nvenc import NvencDetector, NvencStatus
    from mam.workflows import whisper_job
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    with Session() as s:
        s.add(MetadataField(key="transcription", label="Transcription", type="textarea", active=True, position=1))
        s.commit()
    calls = []

    def fake_container(work, timeout, **options):
        calls.append(options)
        p = json.load(open(os.path.join(work, "params.json")))
        assert p["language"] == "fr" and os.path.exists(p["input"]) and os.path.exists(os.path.join(work, "wrapper.py"))
        whisper_job.write_outputs(work, [{"start": 0, "end": 2, "text": "Bonjour à tous"}], "fr", 2.0, 1.0)
    start(client, h, ids, Session, [node("tr", "media.transcribe", language="fr", format="vtt", field="transcription")],
          [link("t", "tr")])
    with Session() as s:
        a = s.scalars(select(Asset)).one()
        base.objects[a.storage_key] = (b"ORIGINAL", "video/mp4")
    r = media.MediaRunner(Session, storage, str(tmp), ffmpeg=lambda *a, **k: None,
                          probe=lambda p, t: {"streams": H264, "format": {"duration": "12"}}, require_mount=False,
                          script_runner=fake_container,
                          whisper_gpu=NvencDetector(lambda: NvencStatus(True, "ok", 0.0), name="Whisper CUDA"))
    work(Session, r)
    run = one_run(Session)
    st = steps_of(Session, run.id)["tr"]
    assert run.status == "succeeded", st.error
    assert calls == [{"size": "large", "gpu": True}] and st.output["file"]["ext"] == "vtt" and set(st.output["files"]) == {"srt", "vtt", "txt"}
    assert base.objects[st.output["files"]["srt"]["key"]][0].decode().startswith("1\n00:00:00,000 --> 00:00:02,000")
    with Session() as s:
        assert s.scalars(select(Asset)).one().fields["transcription"] == "Bonjour à tous"


# --- Créer un asset puis transcoder : l'asset créé prend le fichier transcodé ---------------------------------------

def test_transcode_after_create_never_reported_as_damaged(media_world, monkeypatch):
    """Fichier de l'asset créé remplacé par son transcodage : le contrôle d'intégrité, passé avant, pendant ou après, ne le
    signale jamais ; un vrai changement ensuite l'est."""
    from mam import fixity
    from mam.models import FileCheck
    from mam.workflows import media_bricks
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    late = []

    class Files:                                                  # ce que lit le contrôle d'intégrité
        def size(self, key):
            return len(base.objects[key][0])

        def open(self, key):
            data = base.objects[key][0]
            return SimpleNamespace(chunks=iter([data]), length=len(data), close=lambda: None)
    checker = fixity.Checker(Session, Files(), clock=lambda: datetime.now(timezone.utc) + timedelta(hours=sum(late)), sleep=lambda _s: None)
    seen, during, real = [], [], media_bricks._apply_to_created

    def apply(ctx, asset, out):
        during.append(asset.storage_key)
        return real(ctx, asset, out)
    monkeypatch.setattr(media_bricks, "_apply_to_created", apply)
    start(client, h, ids, Session,
          [node("c", "asset.create", source="original", target="fixed", folder_id=str(ids["prets"]), title="HQ", switch=True),
           node("tr", "media.transcode", container="mov", video_codec="prores", prores_profile="hq", audio_codec="pcm_s24le")],
          [link("t", "c"), link("c", "tr")])
    with Session() as s:
        parent = s.scalars(select(Asset)).one()
        base.objects[parent.storage_key] = (b"ORIGINAL", "video/mp4")
        known = parent.id
    r = runner()
    copy = r._copy

    def copied(job_id, p):
        key = p["pairs"][0]["dst"]
        if key in base.objects:                                   # remplacement : déjà contrôlé avant…
            with Session() as s:                                  # (indexé entre les deux étapes, comme en service)
                s.scalar(select(Asset).where(Asset.storage_key == key)).status = AssetStatus.INDEXED
                s.commit()
            checker._save(key, state="ok", sha=hashlib.sha256(base.objects[key][0]).hexdigest(), size=8)
        out = copy(job_id, p)
        with Session() as s:
            row = s.get(FileCheck, key)
        if row is not None:                                       # … et relu juste après, avant l'enregistrement
            seen.append(key)
            checker._check(key, 8, row.sha256, None, "ok", 0, 1000)
        return out
    r._copy = copied
    work(Session, r)
    assert one_run(Session).status == "succeeded" and len(during) == 1
    key = during[0]
    assert seen == [key]
    with Session() as s:
        assert s.get(FileCheck, key) is None and fixity.alerts(s) == []
        new = s.scalar(select(Asset).where(Asset.id != known))
        new.status = AssetStatus.INDEXED
        new.size_bytes = len(base.objects[key][0])
        s.commit()
        size = new.size_bytes
    late.append(2)
    checker._check(key, size, None, None, "ok", 0, 1000)
    with Session() as s:
        good = s.get(FileCheck, key).sha256
    assert good == hashlib.sha256(base.objects[key][0]).hexdigest()
    base.objects[key] = (b"X" * size, "video/quicktime")
    checker._check(key, size, good, None, "ok", 0, 1000)
    with Session() as s:
        assert len(fixity.alerts(s)) == 1


def test_transcode_after_create_updates_created_asset(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    start(client, h, ids, Session,
          [node("c", "asset.create", source="original", target="fixed", folder_id=str(ids["prets"]), title="{asset.title} HQ",
                switch=True),
           node("tr", "media.transcode", container="mov", video_codec="prores", prores_profile="hq", audio_codec="pcm_s24le")],
          [link("t", "c"), link("c", "tr")])
    with Session() as s:
        parent = s.scalars(select(Asset)).one()
        base.objects[parent.storage_key] = (b"ORIGINAL", "video/mp4")
        parent_id, parent_meta = parent.id, parent.filename
    work(Session, runner())
    run = one_run(Session)
    st = steps_of(Session, run.id)
    assert run.status == "succeeded", {k: (v.status, v.error) for k, v in st.items()}
    with Session() as s:
        new = s.get(Asset, uuid.UUID(st["c"].output["new_asset_id"]))
        parent = s.get(Asset, parent_id)
        assert new.filename.endswith(".mov") and new.mime_type == "video/quicktime" and new.media_metadata is None
        assert base.objects[new.storage_key][0].startswith(b"OUT:")              # fichier de l'asset = transcodage
        assert parent.filename == parent_meta and base.objects[parent.storage_key][0] == b"ORIGINAL"   # source intacte
    assert st["tr"].output["updated_asset"] == new.code and ("index", "index", str(new.id)) in queued


def test_ffmpeg_args_slate_and_mxf_rewrap_are_valid():
    """Régressions vues en production : line_spacing de drawtext n'accepte qu'un entier ; -af interdit sur un son issu
    de -filter_complex (normalisation du profil web) ; MXF : son PCM 48 kHz seulement."""
    from mam.workflows import media_ops as m
    info = {"format": {"duration": "3"}, "streams": [{"codec_type": "video"}, {"codec_type": "audio"}]}
    for mode in ("alone", "prepend"):
        o = m.clean_op("slate", {"source": "original", "mode": mode, "output": "h264_web", "lines": "x", "size": "1080"})
        args = m.op_args(o, "/w/src.mp4", "/w/out.mp4", "/w", info, {"lines_file": "/w/lines.txt"})
        joined = " ".join(args)
        assert "line_spacing=13" in joined and "line_spacing=h" not in joined
        graph = args[args.index("-filter_complex") + 1]
        assert "-af" not in args and "-f" not in args[:args.index("-filter_complex")]   # sources dans le graphe
        assert "smptehdbars=s=1920x1080:r=25:d=" in graph
        # Sonie : jamais sur la mire ni les silences (pic mémoire doublé, code 137) ; sur le son du média collé derrière.
        assert ("loudnorm" in graph) == (mode == "prepend") and "[ma]" in graph if mode == "prepend" else "loudnorm" not in graph
    o = m.clean_op("rewrap", {"source": "original", "container": "mxf"})
    args = m.op_args(o, "/w/src.mp4", "/w/out.mxf", "/w", info, {})
    assert args[args.index("-c:a") + 1] == "pcm_s24le" and "-c" in args and args[args.index("-c") + 1] == "copy"
    o = m.clean_op("rewrap", {"source": "original", "container": "mov"})
    assert "-c:a" not in m.op_args(o, "/w/src.mp4", "/w/out.mov", "/w", info, {})


# --- « Dernier fichier produit » : jamais un sous-titre pour une brique audio/vidéo ------------------------------------

def test_last_file_skips_subtitles_for_media_bricks():
    """Test de charge : une transcription terminée juste avant (branche parallèle) donnait son .srt à la conversion
    cadence et couleur (ffprobe : « Invalid data »). Les briques média prennent le dernier fichier MÉDIA ; les autres
    (dépôt, script…) gardent le dernier fichier, quel qu'il soit."""
    from types import SimpleNamespace
    from mam.workflows.bricks import BrickError, StepContext
    from mam.workflows.media_bricks import source_file
    srt = {"key": "workflow/r/a.srt", "ext": "srt", "name": "a.srt"}
    mp4 = {"key": "workflow/r/b.mp4", "ext": "mp4", "name": "b.mp4"}

    class Db:
        def __init__(self, files):
            self.files = files

        def scalars(self, _query):
            return [SimpleNamespace(output={"file": f}) for f in self.files]

    def ctx(files):
        return StepContext(db=Db(files), principal=None, asset=SimpleNamespace(id=uuid.uuid4(), folder_id=None),
                           params={}, run_id=str(uuid.uuid4()))
    assert source_file(ctx([srt, mp4]), "last", media_only=True) == mp4
    assert source_file(ctx([srt, mp4]), "last") == srt
    with pytest.raises(BrickError, match="aucun fichier média"):
        source_file(ctx([srt]), "last", media_only=True)


@pytest.mark.parametrize("network", ["hosts", "free"])
def test_script_network_access_is_signed_for_the_launcher(tmp_path, monkeypatch, network):
    """De la brique au lanceur, sans simuler la demande : l'identifiant du proxy porte celui du dossier de travail, le seul que le
    lanceur connaisse (signé avec celui du travail média, tout script avec réseau était refusé) ; le journal se lit avec le même."""
    from types import SimpleNamespace
    from mam import script_proxy as sp
    from mam.launcher.main import JobIn, Launcher
    from mam.transcoder.remote import LauncherRunner
    remote = LauncherRunner("http://lanceur.test", "jeton", str(tmp_path))
    seen, asked = [], []

    def post(job_id, payload, *_a):
        job = JobIn(**payload)
        Launcher.validate(SimpleNamespace(s=SimpleNamespace(work_root=str(tmp_path), egress_network="egress")), job)
        seen.append(job)
        with open(tmp_path / job_id / "result.json", "w") as f:
            json.dump({"ok": True, "result": {}}, f)
    monkeypatch.setattr(remote, "_post", post)
    monkeypatch.setattr(sp, "job_calls", lambda job: asked.append(job) or [])
    r = media.MediaRunner(None, None, str(tmp_path), workspace=remote.workspace, script_runner=remote.run_script, require_mount=False)
    monkeypatch.setattr(r, "_step", lambda *_a, **_k: None)
    monkeypatch.setattr(r, "_launch", lambda _job, call: call())
    assert r._script(uuid.uuid4(), {"code": "x = 1", "timeout": 10, "network": network})["ok"]
    header = "Basic " + base64.b64encode(seen[0].proxy_auth.encode()).decode()
    assert sp.check_credentials(header) == (str(seen[0].job_id), network) and asked == [str(seen[0].job_id)]
