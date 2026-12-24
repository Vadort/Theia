"""Extrait d'un flux sans index (MPEG-TS d'ingest) : exact, sans réencodage (mam.clip_source)."""
import json
import shutil
import subprocess

import pytest

from mam.clip_source import copy_args, prepare
from mam.workflows.media import clip_inputs

TS = {"streams": [{"codec_type": "video"}], "format": {"format_name": "mpegts"}}


def test_only_streams_without_index_are_copied(tmp_path):
    src = tmp_path / "source"
    src.write_bytes(b"x")
    never = lambda args: pytest.fail("aucune recopie attendue")  # noqa: E731
    assert prepare(str(src), (3, 5), never, lambda p: {"format": {"format_name": "mov,mp4,m4a"}}) == [3.0, 5.0]
    assert copy_args("s", "d", 0, 9)[1:3] == ["-to", "9.000"] and copy_args("s", "d", 70, 9)[1:3] == ["-ss", "70.000"]


def test_failure_keeps_the_source(tmp_path):
    src = tmp_path / "source"
    src.write_bytes(b"x")

    def broken(args):
        (tmp_path / "partie.mkv").write_bytes(b"debut")
        raise RuntimeError("horodatage inconnu")
    assert prepare(str(src), (3, 5), broken, lambda p: TS) == [3.0, 5.0]
    assert src.read_bytes() == b"x" and not (tmp_path / "partie.mkv").exists()

    class LauncherBusy(Exception):
        pass

    def busy(args):
        raise LauncherBusy
    with pytest.raises(LauncherBusy):
        prepare(str(src), (3, 5), busy, lambda p: TS)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg requis")
@pytest.mark.parametrize("start", [1.88, 11.0, 33.72, 47.4])
def test_real_excerpt_starts_on_the_right_picture_and_sound(tmp_path, start):
    """Image clé toutes les 6 s seulement ; la clarté de l'image dit son rang, un son de plus en plus fort l'instant."""
    src = str(tmp_path / "source")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=black:s=64x64:r=25:d=60,format=yuv420p,geq=lum='16+mod(N,200)':cb=128:cr=128",
                    "-f", "lavfi", "-i", "aevalsrc='t/60:s=48000:d=60'", "-c:v", "mpeg2video", "-g", "150", "-sc_threshold", "1000000000",
                    "-bf", "0", "-q:v", "1", "-c:a", "mp2", "-b:a", "256k", "-f", "mpegts", src], check=True)

    def run(args):
        subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)

    def probe(path):
        out = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", path], capture_output=True, text=True, check=True)
        return json.loads(out.stdout)
    clip = prepare(src, (start, start + 2), run, probe)
    assert "matroska" in probe(src)["format"]["format_name"]
    args = clip_inputs(["-i", src, "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "yuv420p", str(tmp_path / "v")], clip)
    run(args)
    data = (tmp_path / "v").read_bytes()
    frames = [sum(data[i:i + 4096]) / 4096 for i in range(0, len(data), 6144)]      # plan de clarté seul
    assert abs(len(frames) - 50) <= 1
    assert abs(frames[0] - (16 + round(start * 25) % 200)) <= 1.5, (frames[:3], start)
