"""Sous-titres EBU-STL, SCC et Teletext : écriture relue sans perte, bornes des formats, extraction depuis une vidéo."""
import pytest

from mam.workflows import delivery_ops as dops
from mam.workflows import subtitle_formats as sf

CUES = [sf.Cue(1, 3, ["Où êtes-vous, Zoë ?", "Ça « va » : ÀÉÈÇ ñ"]), sf.Cue(3.2, 5, ["Deuxième réplique ♪"]), sf.Cue(65, 67.4, ["Fin"])]


def _same(a, b, tolerance):
    assert [c.lines for c in a] == [c.lines for c in b]
    for x, y in zip(a, b):
        assert abs(x.start - y.start) <= tolerance and abs(x.end - y.end) <= tolerance


@pytest.mark.parametrize("start", ["", "10:00:00:00"])
@pytest.mark.parametrize("display", ["teletext", "open"])
def test_stl_round_trip(start, display):
    raw = sf.write_stl(CUES, start=start, display=display, title="Essai é")
    assert len(raw) == 1024 + 128 * len(CUES) and raw[:11] == b"850STL25.01" and raw[14:16] == b"0F"
    assert raw[11:12] == (b"1" if display == "teletext" else b"0")
    assert raw[256:264] == (b"10000000" if start else b"00000000")
    _same(sf.parse_stl(raw), CUES, 0.021)                       # début de programme lu dans l'en-tête
    assert (b"\x0d\x0b\x0b" in raw) is (display == "teletext")


def test_stl_long_cue_split_without_losing_a_word():
    words = " ".join(f"mot{i}" for i in range(60))
    back = sf.parse_stl(sf.write_stl([sf.Cue(0, 12, [words])]))
    assert " ".join(ln for c in back for ln in c.lines) == words and len(back) > 1
    assert back[0].start == 0 and abs(back[-1].end - 12) < 0.05
    assert all(len(ln) <= sf.STL_COLUMNS for c in back for ln in c.lines)


@pytest.mark.parametrize("start", ["", "01:00:00:00"])
def test_scc_round_trip(start):
    text = sf.write_scc(CUES, start=start)
    assert text.startswith("Scenarist_SCC V1.0") and ("01:00:0" in text) is bool(start)
    back = sf.parse_scc(text, start)
    assert back[0].lines == CUES[0].lines
    _same(back[1:], CUES[1:], 0.07)
    for line in text.splitlines()[2:]:                          # parité impaire de chaque octet
        for word in line.split("\t")[1].split() if "\t" in line else []:
            assert all(bin(int(word[i:i + 2], 16)).count("1") % 2 for i in (0, 2))


def test_scc_drop_frame_and_doubled_codes():
    assert sf._drop_frame(1800) == "00:01:00;02" and sf._drop_frame(17982) == "00:10:00;00"
    assert all(sf._start_frames(sf._drop_frame(f)) == f for f in range(0, 200000, 7))


def test_unreadable_or_unsupported_files():
    for raw, ext in ((b"bonjour", "stl"), (b"1\n00:00", "scc")):
        with pytest.raises(ValueError):
            sf.to_cues(raw, ext)
    assert sf.to_cues(b"", "srt") is None
    with pytest.raises(ValueError, match="latin"):
        sf.from_srt("1\n00:00:01,000 --> 00:00:02,000\nمرحبا بالعالم\n", "stl")
    with pytest.raises(ValueError):
        sf.parse_start("25:00:00:00")


def test_teletext_pages_are_read():
    """Page d'accueil (type 1) écartée ; sous-titres (type 2) et sous-titres pour sourds (type 5) cités avec leur page."""
    from mam.indexer.probe import parse_teletext_pages
    assert parse_teletext_pages("\n00000000: 0900 1777 1778                           ...w.x\n", "ita,ita,eng") == [("ita", 777), ("eng", 778)]
    assert parse_teletext_pages("\n00000000: 0900 1088 2889                           ......\n", "fre,fre,fre") == [("fre", 888), ("fre", 889)]
    assert parse_teletext_pages("\n00000000: 0900 1088                                ....\n", "fre,fre") == [("fre", 888)]
    assert parse_teletext_pages("", "fre,fre") == []


def test_embedded_subtitles_choice():
    ttx = {"streams": [{"codec_type": "video", "codec_name": "h264"}, {"codec_type": "subtitle", "codec_name": "dvb_subtitle"},
                       {"codec_type": "subtitle", "codec_name": "dvb_teletext"}]}
    args, raw = dops.embedded_subtitles_args(ttx, "/w/source.ts", "/w/o.srt", "888")
    assert args[args.index("-txt_page") + 1] == "888" and args[args.index("-map") + 1] == "0:s:1" and raw is False
    args, raw = dops.embedded_subtitles_args({"streams": [{"codec_type": "video", "codec_name": "mpeg2video"}]}, "/w/source.ts", "/w/o.srt")
    assert "movie=/w/source.ts[out0+subcc]" in args and raw is True
    assert dops.embedded_subtitles_args({"streams": [{"codec_type": "video", "codec_name": "prores"}]}, "/w/s", "/w/o") is None
