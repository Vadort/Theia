"""Brique « Comparer deux fichiers »."""
import shutil
import subprocess
import uuid

import pytest

from mam.workflows import compare_ops as cmp
from mam.workflows import media
from tests.test_workflow_media import media_world  # noqa: F401
from tests.test_workflows import graph_body, index, link, node, world  # noqa: F401

REF = {"streams": [{"codec_type": "video", "codec_name": "prores", "width": 1920, "height": 1080, "avg_frame_rate": "25/1", "pix_fmt": "yuv422p10le"},
                   {"codec_type": "audio", "channels": 2}], "format": {"duration": "10.0"}}
OPTIONS = {"mode": "visual", "ssim_min": 0.95, "duration_tolerance": 0.1, "same_size": False}


def test_measures_and_verdict():
    m = cmp.measures("n:1 Y:0.99 All:0.990000 (20)\nn:2 Y:0.5 All:0.700000 (5)\n", "n:1 psnr_avg:inf psnr_y:inf\nn:2 psnr_avg:30.00 x\n", 25)
    assert m == {"frames": 2, "ssim": 0.845, "ssim_worst": 0.7, "worst_at": 0.04, "frames_low": 1, "psnr": 65.0}
    a = cmp.describe(REF)
    assert a["ten_bits"] and a["channels"] == 2
    r = cmp.evaluate(a, a, OPTIONS, m)
    assert not r["passed"] and {c["key"] for c in r["checks"] if not c["ok"]} == {"ssim", "worst"}
    assert cmp.evaluate(a, a, OPTIONS, {**m, "ssim": 0.99, "ssim_worst": 0.95})["passed"]
    short = {**a, "duration": 9.0, "channels": 1}
    assert {c["key"] for c in cmp.evaluate(a, short, {**OPTIONS, "mode": "structure"})["checks"] if not c["ok"]} == {"duration", "channels"}


def test_same_file_refused_and_validation(media_world):  # noqa: F811
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    r = client.post("/workflows", headers=h["alice"], json=graph_body(ids, [node("c", "media.compare", reference="asset", compared="original", ssim_min=3)], [link("t", "c")]))
    assert r.status_code == 422 and "reference_asset" in r.text and "ssim_min" in r.text


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg absent")
def test_real_comparison(tmp_path):
    from mam.transcoder.ffmpeg import run_ffmpeg

    def make(name, *args):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=2", "-f", "lavfi", "-i", "sine=d=2", *args,
                        str(tmp_path / name)], check=True)
        return f"src/{name}"
    files = {"ref": make("ref.mkv", "-pix_fmt", "yuv420p", "-c:v", "ffv1", "-c:a", "pcm_s16le"), "same": make("same.mov", "-c:v", "png", "-c:a", "pcm_s16le"),
             "tagged": make("tagged.mkv", "-pix_fmt", "yuv420p", "-vf", "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709", "-c:v", "ffv1", "-c:a", "pcm_s16le"),
             "bad": make("bad.mp4", "-c:v", "mpeg4", "-b:v", "20k", "-vf", "scale=80:-2", "-c:a", "aac")}

    class Store:
        def open(self, key):
            fh = open(tmp_path / key.split("/")[1], "rb")
            fh.chunks = iter(lambda: fh.read(65536), b"")
            return fh
    runner = media.MediaRunner(None, Store(), str(tmp_path), ffmpeg=lambda args, timeout, **k: run_ffmpeg(args, timeout), require_mount=False)
    runner._step = lambda *a, **k: None
    runner._launch = lambda job, fn: fn()
    runner._get = lambda job, key, f: shutil.copyfileobj(open(tmp_path / key.split("/")[1], "rb"), f)

    def run(other, **o):
        return runner._compare(uuid.uuid4(), {"source_key": files["ref"], "source_ext": "mkv", "other_key": files[other],
                                              "other_ext": files[other].rsplit(".")[-1], "options": {**OPTIONS, **o}})
    good = run("same", mode="visual")
    assert good["report"]["passed"] and good["measures"]["ssim"] > 0.95 and good["measures"]["frames"] == 50
    tagged = run("tagged", mode="visual")                       # même image, étiquette de couleur d'un seul côté
    assert tagged["report"]["passed"] and tagged["measures"]["ssim"] > 0.999
    bad = run("bad", mode="visual")
    assert not bad["report"]["passed"] and bad["measures"]["ssim"] < 0.9
    assert run("ref", mode="exact")["report"]["passed"] and not run("bad", mode="exact")["report"]["passed"]
