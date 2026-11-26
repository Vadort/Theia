"""Faux proxy « lisible dans un navigateur » pour les tests sans FFmpeg : boîtes MP4 ftyp, moov puis mdat
(index en tête), et la réponse ffprobe correspondante (MP4, H.264 High 4:2:0, AAC)."""
import struct


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + kind + payload


WEB_MP4 = _box(b"ftyp", b"isom\x00\x00\x02\x00") + _box(b"moov", b"\x00" * 16) + _box(b"mdat", b"\x00" * 60)


def web_probe(path, timeout, width=320, height=180):
    return {"format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
            "streams": [{"codec_type": "video", "codec_name": "h264", "profile": "High", "pix_fmt": "yuv420p",
                         "width": width, "height": height},
                        {"codec_type": "audio", "codec_name": "aac"}]}
