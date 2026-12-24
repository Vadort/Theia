"""Encodages qui se suivent et analyses d'un même fichier faits en un seul passage (mam.workflows.grouping)."""
import json
import re
import shutil
import subprocess

import pytest
from sqlalchemy import select

from mam.models import Asset, WorkflowMediaJob
from mam.workflows import grouping, media, media_ops
from tests.test_workflow_media import H264, _ffmpeg_has, fake_ffmpeg, fake_probe, media_world, one_run, steps_of, work  # noqa: F401
from tests.test_workflows import add_asset, graph_body, index, link, node, world  # noqa: F401


def graph(nodes, edges):
    return {"nodes": [{"id": i, "brick": b, "params": p, **(extra[0] if extra else {})} for i, b, p, *extra in nodes],
            "edges": [{"from": a, "port": port, "to": b} for a, port, b in edges]}


LAST = {"source": "last"}
CHAIN = [("t", "manual", {}), ("cv", "media.convert", {"fps": "25"}), ("ov", "media.overlay", {**LAST, "text": "A"})]
LINKS = [("t", "out", "cv"), ("cv", "out", "ov")]


def test_only_encodes_nobody_else_can_read_are_handed_over():
    assert grouping.next_encode(graph(CHAIN, LINKS), "cv")["id"] == "ov"
    assert grouping.next_encode(graph(CHAIN, LINKS), "ov") is None
    other = ("x", "asset.create", LAST)
    refused = [
        (CHAIN[:2] + [("ov", "media.overlay", {"source": "original"})], LINKS),                       # part de l'original
        (CHAIN + [other], LINKS + [("cv", "out", "x")]),                                              # une autre brique le lit
        (CHAIN + [other], LINKS + [("t", "out", "x")]),                                               # branche parallèle, « dernier fichier »
        (CHAIN + [("x", "wait", {})], LINKS + [("cv", "on_error", "x")]),                             # sortie « Échec » reliée
        (CHAIN + [("x", "wait", {})], LINKS + [("t", "out", "x"), ("x", "out", "ov")]),               # la suivante attend autre chose
        (CHAIN[:1] + [("cv", "media.convert", {}, {"alias": "conv"}), ("ov", "media.overlay", {**LAST, "text": "{var.conv.file_size}"})], LINKS),
        (CHAIN[:1] + [("cv", "media.convert", {}, {"routes": [{"key": "r1"}]}), CHAIN[2]], LINKS)]
    for nodes, edges in refused:
        assert grouping.next_encode(graph(nodes, edges), "cv") is None, nodes
    after = graph(CHAIN + [other], LINKS + [("ov", "out", "x")])                                      # lit le fichier final : possible
    assert grouping.next_encode(after, "cv")["id"] == "ov"


def test_incompatible_settings_stay_separate():
    def op(name, **p):
        return media_ops.clean_op(name, p)
    ok = op("convert", fps="25")
    assert grouping.can_group(ok, "overlay", op("overlay", text="A"))
    assert not grouping.can_group(op("convert", color="hdr_sdr"), "overlay", op("overlay", text="A"))
    assert not grouping.can_group(op("convert", fps="25", output="xdcam_hd422"), "overlay", op("overlay", text="A"))
    assert not grouping.can_group(ok, "transcode", media.clean_transcode({"container": "mov", "video_codec": "copy", "audio_codec": "copy"}))
    assert not grouping.can_group(ok, "transcode", media.clean_transcode({"trim_start": 3}))
    a, b = ok["enc"], op("overlay", text="A", output="prores_hq")["enc"]
    assert a["loudness"] != "none" and b["loudness"] == "none" and grouping.merge_audio(a, b)["loudness"] == a["loudness"]
    assert grouping.merge_audio({**a, "loudness": "ebu_r128"}, {**b, "loudness": "web"}) is None
    assert grouping.merge_audio({**a, "audio_codec": "none"}, b)["audio_codec"] == "none"


def test_joined_arguments_use_each_logo_and_one_encoder():
    o = media_ops.clean_op("overlay", {"logo": True, "logo_asset": "X", "text": "A"})
    info = {"streams": H264, "format": {"duration": "10"}}
    one = media_ops.op_args(o, "/w/source.mp4", "/w/a.mp4", "/w", info, {"logo": "/w/0_logo.png", "text_file": "/w/0_text.txt"})
    two = media_ops.op_args(o, "/w/source.mp4", "/w/b.mp4", "/w", info, {"logo": "/w/logo.png", "text_file": "/w/text.txt"})
    args = grouping.join_encodes(one, two, 1)
    assert [args[i + 1] for i, a in enumerate(args) if a == "-i"] == ["/w/source.mp4", "/w/0_logo.png", "/w/logo.png"]
    g = args[args.index("-filter_complex") + 1]
    assert "[2:v][g1vout]scale2ref" in g and g.count("[0:v:0]") == 1 and args.count("-c:v") == 1 and args[-1] == "/w/b.mp4"
    labels = re.findall(r"\[(\w+)\](?=;|$)", g)
    assert len(labels) == len(set(labels))                                    # aucun nom de flux en double
    third = grouping.join_encodes(args, two, 2)
    assert third.count("-i") == 4 and "[3:v][g2vout]" in third[third.index("-filter_complex") + 1]


def test_sure_nodes_follow_every_output():
    nodes = [("t", "manual", {}), ("p", "media.pse", {}), ("a", "wait", {}), ("b", "wait", {}), ("q", "media.qc", {}), ("z", "media.analyze", {})]
    g = graph(nodes, [("t", "out", "p"), ("p", "ok", "a"), ("p", "check", "b"), ("a", "out", "q"), ("b", "out", "q"), ("b", "out", "z")])
    assert grouping.sure_nodes(g, "p") == {"q"}                               # « z » seulement d'un côté
    g["edges"] = [e for e in g["edges"] if not (e["from"] == "a")]
    assert grouping.sure_nodes(g, "p") == set()


# --- Exécution complète -------------------------------------------------------------------------------------------

def _run(media_world, nodes, links, ffmpeg=None):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    g = graph_body(ids, [node(i, b, **p) for i, b, p in nodes], [link(x, y, port) for x, port, y in links])
    r = client.post("/workflows", headers=h["alice"], json=g)
    assert r.status_code == 201, r.text
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        base.objects[s.get(Asset, a).storage_key] = (b"ORIG", "video/mp4")
    index(Session, a)
    calls = []

    def spy(args, timeout, **kw):
        calls.append(list(args))
        (ffmpeg or fake_ffmpeg)(args, timeout, **kw)
    m = runner()
    m.ffmpeg = spy
    work(Session, m, 40)
    return Session, steps_of(Session, one_run(Session).id), calls


ENCODES = [("cv", "media.convert", {"source": "original", "fps": "25"}), ("ov", "media.overlay", {**LAST, "text": "Bonjour"}),
           ("tr", "media.transcode", {**LAST, "profile": "h264_web"})]


def test_three_encodes_become_one(media_world):
    Session, steps, calls = _run(media_world, [*ENCODES], [("t", "out", "cv"), ("cv", "out", "ov"), ("ov", "out", "tr")])
    assert {k: v.status for k, v in steps.items()} == {"cv": "succeeded", "ov": "succeeded", "tr": "succeeded"}, steps["tr"].error
    full = [c for c in calls if "-t" not in c]
    assert len(full) == 1 and "fps=25" in " ".join(full[0]) and "drawtext" in " ".join(full[0])
    assert "file" not in steps["cv"].output and "même encodage" in steps["cv"].output["message"]
    assert steps["tr"].output["file"]["key"] and "conversion, incrustation" in steps["tr"].output["message"]
    with Session() as s:
        assert len(list(s.scalars(select(WorkflowMediaJob)))) == 1


TRANSCODE_FIRST = [("tr", "media.transcode", {"source": "original", "resolution": "720"}), ("ov", "media.overlay", {**LAST, "text": "Bonjour"})]
TRANSCODE_LINKS = [("t", "out", "tr"), ("tr", "out", "ov")]


def test_transcode_then_overlay_is_one_encode(media_world):
    Session, steps, calls = _run(media_world, TRANSCODE_FIRST, TRANSCODE_LINKS)
    assert {v.status for v in steps.values()} == {"succeeded"}, steps["ov"].error
    full = [c for c in calls if "-t" not in c]
    assert len(full) == 1 and "720" in " ".join(full[0]) and "drawtext" in " ".join(full[0])
    assert "file" not in steps["tr"].output and "transcodage (un seul encodage)" in steps["ov"].output["message"]


def test_transcode_first_falls_back_to_two_encodes(media_world):
    from mam.transcoder.ffmpeg import FFmpegError

    def broken(args, timeout, **kw):
        if ":720" in " ".join(args) and "drawtext" in " ".join(args) and "-t" not in args:
            raise FFmpegError("graphe refusé")
        fake_ffmpeg(args, timeout, **kw)
    _, steps, calls = _run(media_world, TRANSCODE_FIRST, TRANSCODE_LINKS, broken)
    assert steps["ov"].status == "succeeded" and steps["ov"].output["file"]["key"], steps["ov"].error
    assert ["drawtext" in " ".join(c) for c in calls[-2:]] == [False, True]


@pytest.mark.parametrize("params", [{"trim_start": 3}, {"trim_duration": 5}, {"audio_tracks": "first"},
                                    {"container": "mov", "video_codec": "copy", "audio_codec": "copy"}])
def test_transcode_that_changes_what_is_read_stays_separate(params):
    o = {"op": "transcode", "enc": media.clean_transcode(params)}
    assert not grouping.can_group(o, "overlay", media_ops.clean_op("overlay", {"text": "A"}))


def test_subtitle_choice_on_another_branch_does_not_prevent_grouping():
    """« Sous-titres : le dernier produit » ne lit jamais une vidéo ; une vraie source « dernier fichier » bloque toujours."""
    nodes = [("t", "manual", {}), ("cv", "media.convert", {"source": "original"}), ("ov", "media.overlay", LAST),
             ("st", "media.subtitles", {"source": "original", "sub_source": "last"})]
    links = [("t", "out", "cv"), ("t", "out", "st"), ("cv", "out", "ov")]
    assert grouping.next_encode(graph(nodes, links), "cv")["id"] == "ov"
    nodes[3] = ("st", "media.subtitles", {"source": "last", "sub_source": "last"})
    assert grouping.next_encode(graph(nodes, links), "cv") is None


def test_load_test_workflow_is_grouped():
    """Workflow complet des tests de charge (graphe lu dans le script) : sans regroupement, la mesure ne vaudrait rien."""
    import ast
    import pathlib

    from mam.workflows.media_bricks import _analysis_of
    tree = ast.parse((pathlib.Path(__file__).parents[1] / "scripts/loadtest/loadtest.py").read_text(encoding="utf-8"))
    found = {n.targets[0].id: n.value for n in ast.walk(tree) if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") in ("nodes", "edges")
             and "media.overlay" in ast.unparse(n.value) + "media.overlay" * (n.targets[0].id == "edges")}
    names = {"whisper": True, "heavy": "w1", "light": "w2",
             "_n": lambda i, b, x, y, **p: {"id": i, "brick": b, "params": p},
             "_e": lambda a, b, port="out": {"from": a, "to": b, "port": port}}
    g = {k: eval(compile(ast.Expression(v), k, "eval"), names) for k, v in found.items()}  # noqa: S307
    assert grouping.next_encode(g, "cv")["id"] == "ov"
    by_id = {n["id"]: n for n in g["nodes"]}
    assert "ps" in grouping.sure_nodes(g, "de")
    assert _analysis_of(by_id["de"])["source"] == _analysis_of(by_id["ps"])["source"] == "original"


def test_defects_and_flashes_share_one_decode(media_world):
    Session, steps, calls = _run(media_world, [("de", "media.detect", {"source": "original"}), ("ps", "media.pse", {"source": "original"})],
                                 [("t", "out", "de"), ("de", "clean", "ps"), ("de", "defects", "ps")])
    assert {k: v.status for k, v in steps.items()} == {"de": "succeeded", "ps": "succeeded"}, (steps["de"].error, steps["ps"].error)
    with Session() as s:
        job, = s.scalars(select(WorkflowMediaJob))
        assert [x["node"] for x in job.params["also"]] == ["ps"]


def test_grouped_failure_falls_back_to_separate_encodes(media_world):
    from mam.transcoder.ffmpeg import FFmpegError

    def broken(args, timeout, **kw):
        if "fps=25" in " ".join(args) and "drawtext" in " ".join(args) and "-t" not in args:
            raise FFmpegError("graphe refusé")
        fake_ffmpeg(args, timeout, **kw)
    _, steps, calls = _run(media_world, [*ENCODES[:2]], [("t", "out", "cv"), ("cv", "out", "ov")], broken)
    assert steps["ov"].status == "succeeded", steps["ov"].error
    assert steps["ov"].output["file"]["key"] and "un seul encodage" not in steps["ov"].output["message"]
    assert [("fps=25" in " ".join(c), "drawtext" in " ".join(c)) for c in calls[-2:]] == [(True, False), (False, True)]


def test_grouping_can_be_turned_off(media_world, monkeypatch):
    monkeypatch.setenv("WORKFLOW_GROUPING", "0")
    from mam.config import get_settings
    getattr(get_settings, "cache_clear", lambda: None)()
    _, steps, calls = _run(media_world, [*ENCODES[:2]], [("t", "out", "cv"), ("cv", "out", "ov")])
    getattr(get_settings, "cache_clear", lambda: None)()
    assert len(calls) == 2 and steps["cv"].output["file"]["key"]


ANALYSES = [("ps", "media.pse", {}), ("qc", "media.qc", {"max_black": 2}), ("an", "media.analyze", {"measure": "loudness"})]
ANALYSIS_LINKS = [("t", "out", "ps"), ("ps", "ok", "qc"), ("ps", "check", "qc"), ("qc", "pass", "an"), ("qc", "fail", "an")]


def test_analyses_of_one_file_are_decoded_once(media_world):
    Session, steps, calls = _run(media_world, [*ANALYSES], ANALYSIS_LINKS)
    assert {v.status for v in steps.values()} == {"succeeded"} and len(steps) == 3, [v.error for v in steps.values()]
    assert len(calls) == 1 and calls[0].count("-i") == 1 and calls[0].count("null") == 3
    assert "also" not in json.dumps(steps["ps"].output) and "also" not in json.dumps(steps["qc"].output)
    assert steps["qc"].output["report"]["checks"] is not None and steps["an"].output["vars"]["width"] == 1920
    with Session() as s:
        assert len(list(s.scalars(select(WorkflowMediaJob)))) == 1


def test_analyses_are_redone_alone_when_the_common_pass_fails(media_world):
    from mam.transcoder.ffmpeg import FFmpegError

    def broken(args, timeout, **kw):
        if args.count("null") > 1:
            raise FFmpegError("mémoire")
        fake_ffmpeg(args, timeout, **kw)
    _, steps, calls = _run(media_world, [*ANALYSES], ANALYSIS_LINKS, broken)
    assert {v.status for v in steps.values()} == {"succeeded"} and len(steps) == 3
    assert len([c for c in calls if c.count("null") == 1]) == 3


# --- Vrai FFmpeg ----------------------------------------------------------------------------------------------------

@pytest.mark.skipif(not _ffmpeg_has("libx264"), reason="FFmpeg avec libx264 requis")
@pytest.mark.parametrize("op, rate, fps, method", [("convert", "50", "25", "drop"), ("convert", "25", "29.97", "drop"), ("transcode", "50", "25", None)])
def test_real_one_encode_is_closer_to_the_source_than_two(tmp_path, op, rate, fps, method):
    """Même taille, même cadence, même nombre d'images, son au même niveau, et image au moins aussi fidèle."""
    src = str(tmp_path / "source.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"mandelbrot=s=640x360:r={rate}:start_scale=0.4:end_scale=0.05,trim=duration=2,noise=alls=4:allf=t", "-f", "lavfi", "-i",
                    "sine=440:d=2", "-c:v", "libx264", "-crf", "12", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", "-timecode", "10:00:00:00", src], check=True)

    def run(args, timeout, **kw):
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, timeout=timeout)
    m = media.MediaRunner(None, None, str(tmp_path), ffmpeg=run)
    m._step = lambda *a, **k: None
    m._ff = lambda job, args, *a, **k: run(args, 120)
    first = {"op": "convert", "options": {"fps": fps, "fps_method": method, "output": "h264_web"}, "texts": {}}
    if op == "transcode":
        first = {"op": op, "options": {"fps": fps, "resolution": "custom", "width": 480, "height": 270}, "texts": {}}
    o, extra = m._prepared(None, str(tmp_path), {"op": "overlay", "options": {"text": "Theia", "bitc": True, "output": "h264_web"},
                                                 "texts": {"text": "Theia"}})
    info = m._probe(src)
    chain, seen, enc = m._chain(None, str(tmp_path), src, info, [first])
    grouped, mid, separate = (str(tmp_path / n) for n in ("groupe.mp4", "milieu.mp4", "separe.mp4"))
    m._encode_op(None, {**o, "enc": m._merged(enc, o["enc"])}, src, grouped, str(tmp_path), seen, extra, chain=chain, source=info)
    a, _ = m._prepared(None, str(tmp_path), first)
    lone = media.transcode_args(src, mid, a["enc"], info=info) if op == "transcode" else media_ops.op_args(a, src, mid, str(tmp_path), info, {})
    run(lone, 120)
    after = m._probe(mid)
    m._encode_op(None, o, mid, separate, str(tmp_path), after, extra)
    # Référence : mêmes filtres, sans aucune perte.
    exact = str(tmp_path / "exact.mkv")
    args = grouping.join_encodes(lone, media_ops.op_args(o, src, exact, str(tmp_path), seen, extra), 7)
    run([*args[:args.index("-c:v")], "-c:v", "ffv1", "-an", "-f", "matroska", exact], 120)

    def ssim(path):
        err = subprocess.run(["ffmpeg", "-i", path, "-i", exact, "-lavfi", "[0:v]setpts=N/25/TB,format=yuv420p[a];[1:v]setpts=N/25/TB,format=yuv420p[b];[a][b]ssim", "-f", "null", "-"],
                             capture_output=True, text=True, check=True).stderr
        return float(re.search(r"All:([\d.]+)", err).group(1))

    def level(path):
        err = subprocess.run(["ffmpeg", "-i", path, "-af", "ebur128", "-f", "null", "-"], capture_output=True, text=True, check=True).stderr
        return float(re.findall(r"I:\s+(-?[\d.]+) LUFS", err)[-1])

    def shape(path):
        i = m._probe(path)
        v = next(s for s in i["streams"] if s["codec_type"] == "video")
        return v["width"], v["height"], v["r_frame_rate"], v["nb_frames"], v["pix_fmt"], round(float(i["format"]["duration"]), 1)
    assert shape(grouped) == shape(separate)
    assert seen["streams"][0]["r_frame_rate"] == after["streams"][0]["r_frame_rate"] and media_ops.probe_tc(seen) == media_ops.probe_tc(after)
    g, two = ssim(grouped), ssim(separate)
    print("SSIM regroupé", g, "séparé", two, "sonie", level(grouped), level(separate))
    assert g >= two and abs(level(grouped) - level(separate)) < 1.0


@pytest.mark.skipif(not _ffmpeg_has("libx264"), reason="FFmpeg avec libx264 requis")
def test_real_common_analysis_gives_the_same_results(tmp_path):
    from contextlib import contextmanager
    src = tmp_path / "film.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=2", "-f", "lavfi", "-i", "color=black:s=320x180:r=25:d=2",
                    "-f", "lavfi", "-i", "sine=440:d=4", "-filter_complex", "[0:v][1:v]concat=n=2:v=1[v]", "-map", "[v]", "-map", "2:a",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(src)], check=True)
    runs, made = [], iter(range(99))

    @contextmanager
    def workspace():
        d = tmp_path / f"w{next(made)}"
        d.mkdir()
        yield str(d)

    def ff(job, args, *a, **k):
        runs.append(args)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, timeout=120)
    m = media.MediaRunner(None, None, str(tmp_path), workspace=workspace)
    m._step = lambda *a, **k: None
    m._ff = ff
    m._fetch = lambda job, key, dst, *a, **k: shutil.copy(src, dst)
    jobs = {"ps": ("op", {"op": "pse", "options": {}}), "qc": ("qc", {"options": {"max_black": 1, "max_silence": 1, "loudness": True}}), "de": ("qc", {"options": {"require_video": False, "require_audio": False, "max_black": 1}}),
            "sc": ("scenes", {"threshold": 0.3}), "an": ("analyze", {"measure": "loudness"})}
    alone = {n: {"op": m._op, "qc": m._qc, "scenes": m._scenes, "analyze": m._analyze}[k](None, {**p, "source_key": "x", "source_ext": "mp4"})
             for n, (k, p) in jobs.items()}
    assert len(runs) == 5
    also = [{"node": n, "kind": k, "params": p} for n, (k, p) in jobs.items() if n != "ps"]
    out = m._analyses(None, "op", {**jobs["ps"][1], "source_key": "x", "source_ext": "mp4", "also": also})
    assert len(runs) == 6 and set(out["also"]) == {"qc", "de", "sc", "an"}
    assert {"ps": {"pse": out["pse"]}, **out["also"]} == alone
