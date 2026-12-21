"""Brique « Pistes audio » : disposition des pistes de sortie, filtre FFmpeg, validation et exécution sur le worker."""
import pytest

from mam.workflows import media, media_ops
from tests.test_workflow_media import media_world, one_run, steps_of, work  # noqa: F401
from tests.test_workflows import add_asset, graph_body, index, link, node, world  # noqa: F401

STREAMS = [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "r_frame_rate": "25/1"},
           {"codec_type": "audio", "codec_name": "pcm_s24le", "channels": 2},
           {"codec_type": "audio", "codec_name": "pcm_s24le", "channels": 2},
           {"codec_type": "audio", "codec_name": "pcm_s24le", "channels": 1}]


def test_layout_parsing_and_errors():
    assert media_ops.parse_audio_layout("1+2\n 3 \n# commentaire\nstereo\nsilence") == [[1, 2], [3], ["stereo"], ["silence"]]
    assert media_ops.parse_audio_layout("1, 2") == [[1, 2]]
    for bad, word in (("", "au moins"), ("1+x", "ligne 1"), ("+".join(["1"] * 9), "8 canaux")):
        with pytest.raises(ValueError) as e:
            media_ops.parse_audio_layout(bad)
        assert word in str(e.value)


def test_filter_merges_streams_and_routes_channels():
    graph, n = media_ops.audiomap_filter([[3, 4], [1, 2], [5]], [2, 2, 1], split=False)
    assert n == 3
    assert "[0:a:0][0:a:1][0:a:2]amerge=inputs=3,aformat=channel_layouts=5c[all]" in graph and "asplit=3[s0][s1][s2]" in graph
    assert "[s0]pan=stereo|c0=c2|c1=c3[o0]" in graph and "[s2]pan=mono|c0=c4[o2]" in graph
    graph, n = media_ops.audiomap_filter([[1, 2, 3]], [2, 2, 1], split=True)
    assert n == 3 and "[s1]pan=mono|c0=c1[o1]" in graph
    graph, _ = media_ops.audiomap_filter([["stereo"]], [6], split=False)
    assert "[0:a:0]aformat=channel_layouts=6c[all]" in graph and "0.707*c2" in graph
    with pytest.raises(ValueError) as e:
        media_ops.audiomap_filter([[1, 9]], [2, 2, 1], split=False)
    assert "canal 9 absent" in str(e.value) and "5 canal" in str(e.value)


def test_op_args_video_copy_pcm_and_wav():
    o = media_ops.clean_op("audiomap", {"layout": "3+4\n1+2", "container": "mxf"})
    args = media_ops.op_args(o, "/w/src.mxf", "/w/out.mxf", "/w", {"streams": STREAMS, "format": {}}, {})
    assert args[args.index("-map") + 1] == "0:v:0?" and "[o0]" in args and "[o1]" in args
    assert args[args.index("-c:a") + 1] == "pcm_s24le" and args[args.index("-c:v") + 1] == "copy"
    o = media_ops.clean_op("audiomap", {"layout": "stereo", "video": "none"})
    assert media_ops.output_of(o, "mxf")[1] == "wav"
    with pytest.raises(media.OptionError) as e:
        media_ops.clean_op("audiomap", {"layout": "1\n2", "video": "none"})
    assert "WAV" in e.value.errors["layout"]
    with pytest.raises(media.OptionError) as e:
        media_ops.clean_op("audiomap", {"layout": "1", "container": "mp4", "audio_codec": "pcm"})
    assert "AAC" in e.value.errors["audio_codec"]


def test_audiomap_brick_runs_on_worker(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    r = client.post("/workflows", headers=h["alice"], json=graph_body(ids, [
        node("a", "media.audiomap", layout="3+4\n1+2", container="mov")], [link("t", "a")]))
    assert r.status_code == 201, r.text
    bad = client.post("/workflows", headers=h["alice"], json=graph_body(ids, [
        node("a", "media.audiomap", layout="gauche")], [link("t", "a")], name="Mauvais"))
    assert bad.status_code == 422 and "ligne 1" in bad.text
    a = add_asset(Session, ids["rushes"])
    base.objects[f"o/{a}"] = (b"VIDEO", "video/mp4")
    with Session() as s:
        from mam.models import Asset
        s.get(Asset, a).storage_key = f"o/{a}"
        s.commit()
    index(Session, a)
    work(Session, runner(STREAMS))
    run = one_run(Session)
    st = steps_of(Session, run.id)["a"]
    assert run.status == "succeeded", st.error
    assert st.output["file"]["ext"] == "mov" and st.output["file"]["name"].endswith("_audio.mov")
