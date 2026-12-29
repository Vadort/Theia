"""Travaux média des workflows (transcodage, contrôle qualité, copie, dépôt, purge), exécutés par le service
transcoder sur le nœud media — jamais par le service workflow ni sur le manager.

- Options de transcodage et arguments FFmpeg (`transcode_args`) : listes fermées, aucune option FFmpeg libre (un
  argument arbitraire pourrait lire ou écrire n'importe quel fichier du conteneur).
- Contrôle qualité (`qc_args`, `evaluate_qc`) : structure (ffprobe), durée, résolution, cadence, codec, sonie EBU R 128,
  noirs, images figées, silences, en un seul passage FFmpeg.
- `MediaRunner` : file en base `workflow_media_jobs` (réclamée par mise à jour conditionnelle, reprise après arrêt du
  service), une place de la limite globale FFmpeg par job FFmpeg. À la fin, l'étape qui attend est
  réveillée aussitôt.
"""
import io
import logging
import math
import os
import re
import struct
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, delete, func, or_, select, update

from mam.encode_profiles import is_own
from mam import outage
from mam.config import get_settings

log = logging.getLogger("mam.workflows.media")

STALE_SECONDS = 180
MAX_ATTEMPTS = 3
PROGRESS_SECONDS = 2.0
ABANDON_SECONDS = 3                    # job annulé pendant un traitement : conteneur arrêté dans ce délai
BEAT_SECONDS = 20                      # signe de vie pendant une longue étape sans progression mesurable
MAX_CLAIMS = 8                         # prises d'un même travail (reprises d'un travail figé comprises) avant l'échec
BUSY_WAIT_SECONDS = 3600              # attente maximale d'une place quand le lanceur FFmpeg est plein (429)
WORK_PREFIX = "workflow/"                # fichiers de travail (sortie d'un transcodage) dans le stockage objet
DEPOSIT_TMP = ".theia-wf-"

# --- Options de transcodage ----------------------------------------------------------------------------------------

# clé : (libellé, extension, type MIME, muxer FFmpeg, audio seul)
CONTAINERS = {
    "mp4": ("MP4", "mp4", "video/mp4", "mp4", False),
    "mov": ("QuickTime (MOV)", "mov", "video/quicktime", "mov", False),
    "mxf": ("MXF OP1a", "mxf", "application/mxf", "mxf", False),
    "mkv": ("Matroska (MKV)", "mkv", "video/x-matroska", "matroska", False),
    "webm": ("WebM", "webm", "video/webm", "webm", False),
    "ts": ("MPEG-TS", "ts", "video/mp2t", "mpegts", False),
    "wav": ("WAV (son seul)", "wav", "audio/wav", "wav", True),
    "mp3": ("MP3 (son seul)", "mp3", "audio/mpeg", "mp3", True),
    "m4a": ("M4A / AAC (son seul)", "m4a", "audio/mp4", "ipod", True),
    "flac": ("FLAC (son seul)", "flac", "audio/flac", "flac", True),
    "ogg": ("Ogg Opus (son seul)", "ogg", "audio/ogg", "ogg", True),
}
VIDEO_CODECS = {
    "h264": "H.264 / AVC", "h265": "H.265 / HEVC", "prores": "Apple ProRes", "dnxhr": "Avid DNxHR",
    "xdcam": "XDCAM HD422 (MPEG-2 50 Mb/s, 1080i25)", "mpeg2": "MPEG-2", "vp9": "VP9", "av1": "AV1",
    "ffv1": "FFV1 (archivage sans perte)", "mjpeg": "Motion JPEG", "copy": "Copier sans réencoder",
    "none": "Aucune (son seul)",
}
AUDIO_CODECS = {
    "aac": "AAC", "pcm_s16le": "PCM 16 bits", "pcm_s24le": "PCM 24 bits", "mp3": "MP3", "opus": "Opus",
    "ac3": "Dolby Digital (AC-3)", "flac": "FLAC", "mp2": "MPEG Layer II", "copy": "Copier sans réencoder",
    "none": "Aucun (image seule)",
}
ALLOWED = {        # conteneur : (codecs vidéo, codecs audio)
    "mp4": ({"h264", "h265", "av1", "mpeg2", "mjpeg", "copy", "none"}, {"aac", "mp3", "ac3", "opus", "flac", "copy", "none"}),
    "mov": ({"h264", "h265", "prores", "dnxhr", "mjpeg", "mpeg2", "copy", "none"},
            {"aac", "pcm_s16le", "pcm_s24le", "mp3", "ac3", "copy", "none"}),
    "mxf": ({"xdcam", "mpeg2", "dnxhr", "copy"}, {"pcm_s16le", "pcm_s24le", "copy", "none"}),   # MXF : vidéo obligatoire
    "mkv": (set(VIDEO_CODECS), set(AUDIO_CODECS)),
    "webm": ({"vp9", "av1", "none"}, {"opus", "none"}),
    "ts": ({"h264", "h265", "mpeg2", "copy", "none"}, {"aac", "mp2", "ac3", "mp3", "copy", "none"}),
    "wav": ({"none"}, {"pcm_s16le", "pcm_s24le"}),
    "mp3": ({"none"}, {"mp3"}),
    "m4a": ({"none"}, {"aac"}),
    "flac": ({"none"}, {"flac"}),
    "ogg": ({"none"}, {"opus"}),
}
RESOLUTIONS = {"keep": "Conserver", "2160": "3840 × 2160 (UHD)", "1440": "2560 × 1440", "1080": "1920 × 1080 (HD)",
               "720": "1280 × 720", "576": "1024 × 576", "sd_pal": "720 × 576 (SD 16:9 anamorphique)",
               "480": "854 × 480", "360": "640 × 360", "custom": "Personnalisée"}
RES_SIZES = {"2160": (3840, 2160), "1440": (2560, 1440), "1080": (1920, 1080), "720": (1280, 720),
             "576": (1024, 576), "sd_pal": (720, 576), "480": (854, 480), "360": (640, 360)}
SCALE_MODES = {"fit": "Ajuster (bandes noires si besoin)", "fill": "Remplir (recadrer)", "stretch": "Étirer",
               "height": "Hauteur seulement (proportions gardées)"}
FRAME_RATES = {"keep": "Conserver", "23.976": "23,976", "24": "24", "25": "25", "29.97": "29,97", "30": "30",
               "50": "50", "59.94": "59,94", "60": "60"}
FPS_EXPR = {"23.976": "24000/1001", "29.97": "30000/1001", "59.94": "60000/1001"}
PIX_FMTS = {"auto": "Automatique (selon le codec)", "yuv420p": "4:2:0 8 bits", "yuv422p": "4:2:2 8 bits",
            "yuv420p10le": "4:2:0 10 bits", "yuv422p10le": "4:2:2 10 bits", "yuv444p10le": "4:4:4 10 bits"}
# « bitrate » : nom d'origine du débit variable, gardé pour les workflows déjà enregistrés.
RATE_CONTROLS = {"crf": "Qualité constante", "bitrate": "VBR (débit variable)", "cbr": "CBR (débit constant)"}
RATE_BY_CODEC = {"h264": ["crf", "bitrate", "cbr"], "h265": ["crf", "bitrate", "cbr"], "vp9": ["crf", "bitrate", "cbr"],
                 "av1": ["crf", "bitrate"], "mpeg2": ["bitrate", "cbr"], "mjpeg": ["crf"]}
GOP_CODECS = ("h264", "h265", "vp9", "av1", "mpeg2")
B_FRAMES = {"auto": "Automatique", "0": "Aucune", "1": "1", "2": "2", "3": "3"}
B_CODECS = ("h264", "mpeg2")            # H.265 : refusées par les cartes NVIDIA d'avant 2018
X26X_PRESETS = {p: p for p in ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow")}
PRORES_PROFILES = {"proxy": "Proxy", "lt": "LT", "standard": "422", "hq": "422 HQ", "4444": "4444"}
PRORES_IDS = {"proxy": ("0", "yuv422p10le"), "lt": ("1", "yuv422p10le"), "standard": ("2", "yuv422p10le"),
              "hq": ("3", "yuv422p10le"), "4444": ("4", "yuv444p10le")}
DNXHR_PROFILES = {"lb": "LB", "sq": "SQ", "hq": "HQ", "hqx": "HQX (10 bits)", "444": "444 (10 bits)"}
DNXHR_PIX = {"lb": "yuv422p", "sq": "yuv422p", "hq": "yuv422p", "hqx": "yuv422p10le", "444": "yuv444p10le"}
SAMPLE_RATES = {"keep": "Conserver", "44100": "44,1 kHz", "48000": "48 kHz"}
CHANNELS = {"keep": "Conserver", "1": "Mono", "2": "Stéréo", "6": "5.1"}
AUDIO_TRACKS = {"all": "Toutes les pistes", "first": "La première piste"}
LOUDNESS = {"none": "Ne pas modifier", "ebu_r128": "EBU R 128 (−23 LUFS, −1 dBTP)",
            "atsc_a85": "ATSC A/85 (−24 LKFS, −2 dBTP)", "web": "Web / podcast (−16 LUFS, −1 dBTP)"}
LOUDNESS_TARGETS = {"ebu_r128": (-23, -1), "atsc_a85": (-24, -2), "web": (-16, -1)}
GPU_MODES = {"auto": "GPU NVIDIA si disponible (décodage, filtres, NVENC), sinon processeur", "off": "Processeur seulement"}
CRF_CODECS = {"h264": (0, 51), "h265": (0, 51), "vp9": (0, 63), "av1": (0, 63), "mjpeg": (2, 31)}
BITRATE_CODECS = {"h264", "h265", "vp9", "av1", "mpeg2"}
AUDIO_BITRATE_CODECS = {"aac", "mp3", "opus", "ac3", "mp2"}
NVENC_ENCODERS = {"h264": "h264_nvenc", "h265": "hevc_nvenc"}
# Choix proposés selon un autre réglage (éditeur et contrôle serveur) : conteneur → codecs, codec → pixels, canaux…
VIDEO_ORDER = ["h264", "h265", "prores", "dnxhr", "xdcam", "mpeg2", "vp9", "av1", "ffv1", "mjpeg", "copy", "none"]
AUDIO_ORDER = ["aac", "pcm_s24le", "pcm_s16le", "mp3", "opus", "ac3", "flac", "mp2", "copy", "none"]
VIDEO_BY_CONTAINER = {c: [v for v in VIDEO_ORDER if v in ALLOWED[c][0]] for c in ALLOWED}
AUDIO_BY_CONTAINER = {c: [a for a in AUDIO_ORDER if a in ALLOWED[c][1]] for c in ALLOWED}
for _c in ("mxf", "wav"):                                       # PCM 24 bits d'abord (broadcast)
    AUDIO_BY_CONTAINER[_c].sort(key=lambda a: a != "pcm_s24le")
PIX_BY_CODEC = {
    "h264": ["auto", "yuv420p", "yuv422p", "yuv420p10le", "yuv422p10le"],
    "h265": ["auto", "yuv420p", "yuv422p", "yuv420p10le", "yuv422p10le", "yuv444p10le"],
    "vp9": ["auto", "yuv420p", "yuv420p10le"], "av1": ["auto", "yuv420p", "yuv420p10le"],
    "mpeg2": ["auto", "yuv420p", "yuv422p"], "ffv1": list(PIX_FMTS),
}
CHANNELS_BY_CODEC = {"mp3": ["keep", "1", "2"], "mp2": ["keep", "1", "2"]}
RATES_BY_CODEC = {"opus": ["keep", "48000"]}

# Profils : réglages complets d'un coup (l'éditeur remplit les paramètres ; « Personnalisé » dès qu'on en change un).
PROFILES = {
    "custom": ("Personnalisé", {}),
    "prores_hq": ("ProRes 422 HQ (MOV, PCM 24 bits)", {"container": "mov", "video_codec": "prores", "prores_profile": "hq", "audio_codec": "pcm_s24le"}),
    "prores_422": ("ProRes 422 (MOV, PCM 24 bits)", {"container": "mov", "video_codec": "prores", "prores_profile": "standard", "audio_codec": "pcm_s24le"}),
    "prores_lt": ("ProRes 422 LT (MOV, PCM 24 bits)", {"container": "mov", "video_codec": "prores", "prores_profile": "lt", "audio_codec": "pcm_s24le"}),
    "prores_proxy": ("ProRes 422 Proxy (MOV, AAC)", {"container": "mov", "video_codec": "prores", "prores_profile": "proxy", "audio_codec": "aac"}),
    "prores_4444": ("ProRes 4444 (MOV, PCM 24 bits)", {"container": "mov", "video_codec": "prores", "prores_profile": "4444", "audio_codec": "pcm_s24le"}),
    "dnxhr_hq_mxf": ("DNxHR HQ (MXF OP1a, PCM 24 bits)", {"container": "mxf", "video_codec": "dnxhr", "dnxhr_profile": "hq", "audio_codec": "pcm_s24le"}),
    "dnxhr_sq_mov": ("DNxHR SQ (MOV, PCM 24 bits)", {"container": "mov", "video_codec": "dnxhr", "dnxhr_profile": "sq", "audio_codec": "pcm_s24le"}),
    "xdcam_hd422": ("XDCAM HD422 50 Mb/s 1080i25 (MXF, PCM 24 bits)", {"container": "mxf", "video_codec": "xdcam", "audio_codec": "pcm_s24le", "loudness": "ebu_r128"}),
    "h264_web": ("H.264 web (MP4, AAC, −16 LUFS)", {"container": "mp4", "video_codec": "h264", "crf": 21, "preset": "medium", "resolution": "1080", "scale_mode": "fit", "audio_codec": "aac", "audio_bitrate": 160, "channels": "2", "loudness": "web"}),
    "h264_mezz": ("H.264 haute qualité 4:2:2 10 bits (MOV, PCM)", {"container": "mov", "video_codec": "h264", "rate_control": "bitrate", "video_bitrate": 50000, "pix_fmt": "yuv422p10le", "audio_codec": "pcm_s24le", "gpu": "off"}),
    "h265_mp4": ("H.265 / HEVC (MP4, AAC)", {"container": "mp4", "video_codec": "h265", "crf": 23, "audio_codec": "aac", "audio_bitrate": 192}),
    "av1_mp4": ("AV1 (MP4, AAC)", {"container": "mp4", "video_codec": "av1", "crf": 28, "audio_codec": "aac", "audio_bitrate": 192}),
    "av1_mp4_10": ("AV1 10 bits (MP4, AAC)", {"container": "mp4", "video_codec": "av1", "crf": 28, "pix_fmt": "yuv420p10le", "audio_codec": "aac", "audio_bitrate": 192}),
    "av1_webm": ("AV1 (WebM, Opus)", {"container": "webm", "video_codec": "av1", "crf": 28, "audio_codec": "opus", "audio_bitrate": 128}),
    "vp9_webm": ("VP9 (WebM, Opus)", {"container": "webm", "video_codec": "vp9", "crf": 31, "audio_codec": "opus", "audio_bitrate": 128}),
    "ffv1_archive": ("FFV1 archivage sans perte (MKV, FLAC)", {"container": "mkv", "video_codec": "ffv1", "audio_codec": "flac"}),
    "wav_broadcast": ("WAV PCM 24 bits 48 kHz, EBU R 128", {"container": "wav", "audio_codec": "pcm_s24le", "sample_rate": "48000", "loudness": "ebu_r128"}),
    "mp3_320": ("MP3 320 kbit/s", {"container": "mp3", "audio_codec": "mp3", "audio_bitrate": 320, "sample_rate": "48000"}),
}

SOURCES = {"original": "L'original", "proxy": "Le proxy", "last": "Le dernier fichier produit par le workflow"}


# Enveloppe des scripts de workflow (brique « Script ») : lit context.json, exécute script.py, écrit result.json
# et le journal output.log, dans le dossier du job (seul montage du conteneur).
SCRIPT_WRAPPER = '''import json, os, sys, traceback
d = os.path.dirname(os.path.abspath(__file__))
log = open(os.path.join(d, "output.log"), "w", encoding="utf-8")
sys.stdout = sys.stderr = log
with open(os.path.join(d, "context.json"), encoding="utf-8") as f:
    context = json.load(f)
g = {"__name__": "__main__", "context": context, "result": {}}
out = {"ok": True}
try:
    with open(os.path.join(d, "script.py"), encoding="utf-8") as f:
        exec(compile(f.read(), "script.py", "exec"), g)
except SystemExit as e:
    if e.code not in (0, None):
        out = {"ok": False, "error": "le script s'est arrêté avec le code %s" % e.code}
except BaseException:
    out = {"ok": False, "error": traceback.format_exc(limit=6)[-3000:]}
out["result"] = g.get("result") if isinstance(g.get("result"), dict) else {}
log.flush()
with open(os.path.join(d, "result.json"), "w", encoding="utf-8") as f:
    json.dump(out, f, default=str)
'''


class OptionError(ValueError):
    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(f"{k} : {v}" for k, v in errors.items()))
        self.errors = errors


def _int(params: dict, key: str, default: int, lo: int, hi: int, errors: dict) -> int:
    raw = params.get(key, default)
    try:
        value = int(float(raw if raw not in (None, "") else default))
    except (TypeError, ValueError):
        errors[key] = "nombre attendu"
        return default
    if not lo <= value <= hi:
        errors[key] = f"entre {lo} et {hi}"
    return value


def _float(params: dict, key: str, default: float, lo: float, hi: float, errors: dict) -> float:
    raw = params.get(key, default)
    try:
        value = float(raw if raw not in (None, "") else default)
    except (TypeError, ValueError):
        errors[key] = "nombre attendu"
        return default
    if not math.isfinite(value) or not lo <= value <= hi:
        errors[key] = f"entre {lo:g} et {hi:g}"
    return value


def _choice(params: dict, key: str, default: str, choices: dict, errors: dict) -> str:
    value = str(params.get(key) or default)
    if value not in choices:
        errors[key] = "choix inconnu"
        return default
    return value


def clean_transcode(params: dict) -> dict:
    """Options de transcodage vérifiées (compatibilités conteneur / codecs / réglages). Lève OptionError."""
    e: dict[str, str] = {}
    o = {"source": _choice(params, "source", "original", SOURCES, e),
         "container": _choice(params, "container", "mp4", CONTAINERS, e)}
    audio_only = CONTAINERS[o["container"]][4]
    vdefault = "none" if audio_only else "h264"
    o["video_codec"] = _choice(params, "video_codec", vdefault, VIDEO_CODECS, e)
    adefault = sorted(ALLOWED[o["container"]][1] - {"copy", "none"})[0] if audio_only else "aac"
    if o["container"] in ("mxf", "wav"):
        adefault = "pcm_s24le"
    elif o["container"] == "webm":
        adefault = "opus"
    o["audio_codec"] = _choice(params, "audio_codec", adefault, AUDIO_CODECS, e)
    vallowed, aallowed = ALLOWED[o["container"]]
    if o["video_codec"] not in vallowed:
        e["video_codec"] = f"{VIDEO_CODECS[o['video_codec']]} impossible en {CONTAINERS[o['container']][0]}"
    if o["audio_codec"] not in aallowed:
        e["audio_codec"] = f"{AUDIO_CODECS[o['audio_codec']]} impossible en {CONTAINERS[o['container']][0]}"
    if o["video_codec"] == "none" and o["audio_codec"] == "none":
        e["audio_codec"] = "ni image ni son : choisissez au moins un codec"
    vc, ac = o["video_codec"], o["audio_codec"]
    # Vidéo
    o["rate_control"] = _choice(params, "rate_control", "crf", RATE_CONTROLS, e)
    if vc == "mpeg2" and o["rate_control"] == "crf":
        o["rate_control"] = "bitrate"
    if vc in RATE_BY_CODEC and o["rate_control"] not in RATE_BY_CODEC[vc]:
        e["rate_control"] = f"{RATE_CONTROLS[o['rate_control']]} impossible en {VIDEO_CODECS[vc]}"
    lo, hi = CRF_CODECS.get(vc, (0, 63))
    o["crf"] = _int(params, "crf", {"h264": 20, "h265": 23, "vp9": 31, "av1": 30, "mjpeg": 3}.get(vc, 20), lo, hi, e)
    o["video_bitrate"] = _int(params, "video_bitrate", 15000 if vc == "mpeg2" else 8000, 100, 1_000_000, e)
    o["max_bitrate"] = _int(params, "max_bitrate", 0, 0, 1_000_000, e)
    if vc in BITRATE_CODECS and o["rate_control"] == "bitrate" and o["max_bitrate"]:
        if vc == "av1":
            e["max_bitrate"] = "débit maximal non disponible en AV1 : laissez 0"
        elif o["max_bitrate"] < o["video_bitrate"]:
            e["max_bitrate"] = "au moins le débit vidéo, ou 0"
    o["gop"] = _int(params, "gop", 0, 0, 600, e)
    o["b_frames"] = _choice(params, "b_frames", "auto", B_FRAMES, e) if vc in B_CODECS else "auto"
    if o["b_frames"] != "auto" and o["gop"] and int(o["b_frames"]) and int(o["b_frames"]) + 1 >= o["gop"]:
        e["b_frames"] = "trop d'images B pour ce GOP : il doit compter au moins 2 images de plus"
    o["preset"] = _choice(params, "preset", "medium", X26X_PRESETS, e)
    o["prores_profile"] = _choice(params, "prores_profile", "hq", PRORES_PROFILES, e)
    o["dnxhr_profile"] = _choice(params, "dnxhr_profile", "hq", DNXHR_PROFILES, e)
    o["resolution"] = _choice(params, "resolution", "keep", RESOLUTIONS, e)
    o["width"] = _int(params, "width", 1920, 16, 8192, e) if o["resolution"] == "custom" else None
    o["height"] = _int(params, "height", 1080, 16, 4320, e) if o["resolution"] == "custom" else None
    if o["resolution"] == "custom" and not e.get("width") and not e.get("height") and (o["width"] % 2 or o["height"] % 2):
        e["width"] = "largeur et hauteur paires"
    o["scale_mode"] = _choice(params, "scale_mode", "fit", SCALE_MODES, e)
    o["fps"] = _choice(params, "fps", "keep", FRAME_RATES, e)
    o["pix_fmt"] = _choice(params, "pix_fmt", "auto", PIX_FMTS, e)
    o["deinterlace"] = bool(params.get("deinterlace", False))
    o["gpu"] = _choice(params, "gpu", "auto", GPU_MODES, e)
    # Son
    o["audio_bitrate"] = _int(params, "audio_bitrate", 192, 32, 1536, e)
    o["sample_rate"] = _choice(params, "sample_rate", "keep", SAMPLE_RATES, e)
    o["channels"] = _choice(params, "channels", "keep", CHANNELS, e)
    o["audio_tracks"] = _choice(params, "audio_tracks", "all", AUDIO_TRACKS, e)
    o["loudness"] = _choice(params, "loudness", "none", LOUDNESS, e)
    # Extrait
    o["trim_start"] = _float(params, "trim_start", 0, 0, 86400 * 2, e)
    o["trim_duration"] = _float(params, "trim_duration", 0, 0, 86400 * 2, e)
    if vc == "copy" and (o["resolution"] != "keep" or o["fps"] != "keep" or o["deinterlace"] or o["pix_fmt"] != "auto"):
        e["video_codec"] = "« Copier sans réencoder » : ni taille, ni cadence, ni désentrelacement, ni format de pixels"
    if ac == "copy" and (o["loudness"] != "none" or o["sample_rate"] != "keep" or o["channels"] != "keep"):
        e["audio_codec"] = "« Copier sans réencoder » : ni sonie, ni fréquence, ni nombre de canaux"
    if vc in ("prores", "dnxhr", "xdcam") and o["pix_fmt"] != "auto":
        e["pix_fmt"] = "fixé par le profil du codec"
    elif o["pix_fmt"] not in PIX_BY_CODEC.get(vc, ["auto"]):
        e["pix_fmt"] = f"{PIX_FMTS[o['pix_fmt']]} impossible en {VIDEO_CODECS[vc]}"
    if o["channels"] not in CHANNELS_BY_CODEC.get(ac, list(CHANNELS)):
        e["channels"] = f"{CHANNELS[o['channels']]} impossible en {AUDIO_CODECS[ac]}"
    if o["sample_rate"] not in RATES_BY_CODEC.get(ac, list(SAMPLE_RATES)):
        e["sample_rate"] = f"{SAMPLE_RATES[o['sample_rate']]} impossible en {AUDIO_CODECS[ac]}"
    prof = str(params.get("profile") or "custom")
    o["profile"] = prof if prof in PROFILES or is_own(prof) else "custom"
    if vc == "xdcam" and (o["resolution"] not in ("keep", "1080") or o["fps"] not in ("keep", "25")):
        e["resolution"] = "XDCAM HD422 : 1920 × 1080, 25 images/s (entrelacé)"
    if e:
        raise OptionError(e)
    return o


def output_ext(opts: dict) -> tuple[str, str]:
    """(extension, type MIME) du fichier produit."""
    c = CONTAINERS[opts["container"]]
    return c[1], c[2]


def _scale_filter(opts: dict) -> list[str]:
    if opts["video_codec"] == "xdcam":
        w, h = 1920, 1080
        return [f"scale={w}:{h}:force_original_aspect_ratio=decrease:interl=-1",
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2", "setsar=1"]
    if opts["resolution"] == "keep":
        return []
    w, h = (opts["width"], opts["height"]) if opts["resolution"] == "custom" else RES_SIZES[opts["resolution"]]
    sar = "setsar=64/45" if opts["resolution"] == "sd_pal" else "setsar=1"
    mode = opts["scale_mode"]
    if mode == "height":
        return [f"scale=-2:{h}"]
    if mode == "stretch":
        return [f"scale={w}:{h}", sar]
    if mode == "fill":
        return [f"scale={w}:{h}:force_original_aspect_ratio=increase", f"crop={w}:{h}", sar]
    return [f"scale={w}:{h}:force_original_aspect_ratio=decrease", f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2", sar]


def _pix(opts: dict) -> str | None:
    vc = opts["video_codec"]
    if vc == "prores":
        return PRORES_IDS[opts["prores_profile"]][1]
    if vc == "dnxhr":
        return DNXHR_PIX[opts["dnxhr_profile"]]
    if vc == "xdcam":
        return "yuv422p"
    if opts["pix_fmt"] != "auto":
        return opts["pix_fmt"]
    if vc in ("h264", "h265", "vp9", "av1", "mpeg2"):
        return "yuv420p"
    if vc == "mjpeg":
        return "yuvj422p"
    return None                                   # ffv1 : format de la source


HEAVY_ENCODERS = {"libx264", "libx265", "libsvtav1", "libvpx-vp9"}
_SCALE_RE = re.compile(r"\bscale=(-2|\d+):(\d+)")


def heavy_encode(args: list[str], info: dict | None) -> bool:
    """Encodage sur processeur au-delà de la Full HD : ces encodeurs gardent des dizaines d'images en mémoire et dépassent
    1 Go (mesuré : conteneur tué, code 137, en 2160p H.264 et dès 1440p H.265) → grand conteneur du lanceur."""
    if "-c:v" not in args or args[args.index("-c:v") + 1] not in HEAVY_ENCODERS:
        return False
    graph = next((args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-vf", "-filter_complex")), "")
    if sizes := _SCALE_RE.findall(graph):
        w, h = sizes[-1]
        pixels = int(h) * (int(w) if w != "-2" else int(h) * 16 // 9)
    else:
        from mam.transcoder.gpu import video_stream
        v = video_stream(info) or {}
        pixels = int(v.get("width") or 0) * int(v.get("height") or 0)
    return pixels > 1920 * 1200


def uses_nvenc(opts: dict, available: bool) -> bool:
    return (available and opts["gpu"] == "auto" and opts["video_codec"] in NVENC_ENCODERS
            and _pix(opts) == "yuv420p")


def _same_size(info: dict | None, w: int | None, h: int) -> bool:
    """Source 8 bits 4:2:0 en pixels carrés, non pivotée et déjà à la taille demandée (`w` None : hauteur seule) : rien à
    redimensionner, ni bande ni recadrage."""
    from mam.transcoder.gpu import video_stream
    v = video_stream(info) or {}
    try:
        sw, sh = int(v.get("width") or 0), int(v.get("height") or 0)
    except (TypeError, ValueError):
        return False
    return (sw > 0 and sh == h and (sw == w if w else sw % 2 == 0) and v.get("pix_fmt") == "yuv420p"
            and v.get("sample_aspect_ratio") in (None, "", "1:1", "0:1", "N/A")
            and not any(d.get("rotation") for d in v.get("side_data_list") or []))


def cuda_filters(opts: dict, info: dict | None = None) -> list[str] | None:
    """Filtres de la chaîne entièrement GPU (images restées sur le GPU, NVENC) : désentrelacement et cadence ; None si un
    réglage demande des filtres CPU → décodage GPU seul. Jamais de changement de taille : `scale_cuda` est moins fidèle que
    swscale, surtout en réduction (crénelage : SSIM 0,67 contre 0,95 sur une mire 1080p → 720p). La qualité d'un fichier
    livré passe avant la vitesse ; seuls les proxys réduisent l'image sur la carte.
    `info` (ffprobe) : permet de reconnaître une source déjà à la taille demandée."""
    if opts["video_codec"] not in NVENC_ENCODERS or _pix(opts) != "yuv420p":
        return None
    filters = ["bwdif_cuda=mode=send_frame:deint=interlaced"] if opts["deinterlace"] else []
    if opts["fps"] != "keep":                        # images répétées ou retirées : ce filtre ne touche pas à leur contenu
        filters.append(f"fps={FPS_EXPR.get(opts['fps'], opts['fps'])}")
    if opts["resolution"] != "keep":
        w, h = (opts["width"], opts["height"]) if opts["resolution"] == "custom" else RES_SIZES[opts["resolution"]]
        by_height = opts["scale_mode"] == "height"
        if opts["resolution"] == "sd_pal" or not _same_size(info, None if by_height else w, h):
            return None
        if not by_height:
            filters.append("setsar=1")
    return filters


def _video_args(opts: dict, nvenc: bool, threads: int, cuda: bool = False,
                info: dict | None = None) -> list[str]:
    vc = opts["video_codec"]
    if vc == "none":
        return ["-vn"]
    if vc == "copy":
        return ["-c:v", "copy"]
    if cuda and nvenc and (gpu_filters := cuda_filters(opts, info)) is not None:
        args = ["-vf", ",".join(gpu_filters)] if gpu_filters else []
        return args + _nvenc_args(opts)
    filters = []
    if opts["deinterlace"]:
        filters.append("bwdif=mode=send_frame:deint=interlaced")
    fps = "25" if vc == "xdcam" and opts["fps"] == "keep" else opts["fps"]
    if fps != "keep":
        filters.append(f"fps={FPS_EXPR.get(fps, fps)}")
    filters += _scale_filter(opts)
    pix = _pix(opts)
    if pix:
        filters.append(f"format={pix}")
    args = ["-vf", ",".join(filters)] if filters else []
    rc, crf, br = opts["rate_control"], opts["crf"], opts["video_bitrate"]
    cbr, bitrate, gop = rc == "cbr", _rate_args(opts), _gop_args(opts)
    if vc in ("h264", "h265") and nvenc:
        args += _nvenc_args(opts)
    elif vc in ("h264", "h265"):
        args += ["-c:v", "libx264" if vc == "h264" else "libx265", "-preset", opts["preset"]]
        args += ["-crf", str(crf)] if rc == "crf" else bitrate
        if vc == "h265":
            args += ["-x265-params", "log-level=error" + (":strict-cbr=1" if cbr else "")]
        elif cbr:
            args += ["-x264-params", "nal-hrd=cbr"]
        args += gop
    elif vc == "prores":
        args += ["-c:v", "prores_ks", "-profile:v", PRORES_IDS[opts["prores_profile"]][0], "-vendor", "apl0"]
    elif vc == "dnxhr":
        args += ["-c:v", "dnxhd", "-profile:v", f"dnxhr_{opts['dnxhr_profile']}"]
    elif vc == "xdcam":
        args += ["-c:v", "mpeg2video", "-b:v", "50M", "-minrate", "50M", "-maxrate", "50M", "-bufsize", "17825792",
                 "-rc_init_occupancy", "17825792", "-g", "12", "-bf", "2", "-flags", "+ildct+ilme", "-top", "1",
                 "-dc", "10", "-intra_vlc", "1", "-non_linear_quant", "1", "-qmin", "1", "-qmax", "12",
                 "-sc_threshold", "1000000000"]
    elif vc == "mpeg2":
        args += ["-c:v", "mpeg2video", *bitrate, *gop]
    elif vc == "vp9":
        args += ["-c:v", "libvpx-vp9", "-row-mt", "1", "-deadline", "good", "-cpu-used", "2"]
        args += (["-crf", str(crf), "-b:v", "0"] if rc == "crf" else bitrate) + gop
    elif vc == "av1":
        # SVT-AV1 ignore « -threads » : sans « lp », il se règle sur tous les cœurs du serveur (mémoire comprise) et non
        # sur ceux du conteneur. Au-delà de 1440p, préréglage 10 : 3 fois plus rapide et moins de mémoire.
        size = opts["height"] if opts["resolution"] == "custom" else RES_SIZES.get(opts["resolution"], (0, 0))[1]
        args += ["-c:v", "libsvtav1", "-preset", "10" if size > 1440 else "8", "-svtav1-params", f"lp={min(6, max(1, threads))}"]
        args += (["-crf", str(crf)] if rc == "crf" else ["-b:v", f"{br}k"]) + gop
    elif vc == "ffv1":
        args += ["-c:v", "ffv1", "-level", "3", "-g", "1", "-slicecrc", "1", "-slices", "16"]
    elif vc == "mjpeg":
        args += ["-c:v", "mjpeg", "-q:v", str(crf)]
    return args


def _rate_args(opts: dict) -> list[str]:
    """Débit variable (plafond : débit maximal, ou le débit cible) ou constant."""
    br = opts["video_bitrate"]
    if opts["rate_control"] == "cbr":
        return ["-b:v", f"{br}k", "-minrate", f"{br}k", "-maxrate", f"{br}k", "-bufsize", f"{br}k"]
    top = opts.get("max_bitrate") or br
    return ["-b:v", f"{br}k", "-maxrate", f"{top}k", "-bufsize", f"{2 * top}k"]


def _gop_args(opts: dict) -> list[str]:
    """Longueur du GOP et images B ; rien si « automatique » : réglage de l'encodeur. GOP de 1 : images clés seulement."""
    gop, b = opts.get("gop") or 0, opts.get("b_frames", "auto")
    return [*(["-g", str(gop)] if gop else []), *(["-bf", "0" if gop == 1 else b] if b != "auto" or (gop == 1 and opts["video_codec"] in B_CODECS) else [])]


def _nvenc_args(opts: dict) -> list[str]:
    rc, crf = opts["rate_control"], opts["crf"]
    args = ["-c:v", NVENC_ENCODERS[opts["video_codec"]], "-preset", "p5", "-tune", "hq"]
    if rc == "crf":
        args += ["-rc", "vbr", "-cq", str(crf), "-b:v", "0"]
    else:
        rate = _rate_args(opts)
        if rc == "cbr":                                   # NVENC n'emploie pas « minrate »
            del rate[2:4]
        args += ["-rc", "cbr" if rc == "cbr" else "vbr", *rate]
    gop = opts.get("gop") or 0
    if gop == 1:
        return [*args, "-g", "0"]                         # NVENC : 0 = images clés seulement (1 est refusé)
    if gop and gop < 5 and opts.get("b_frames", "auto") == "auto":
        return [*args, "-g", str(gop), "-bf", str(gop - 2)]   # le GOP doit dépasser le nombre d'images B + 1
    return args + _gop_args(opts)


def _audio_args(opts: dict) -> list[str]:
    ac = opts["audio_codec"]
    if ac == "none":
        return ["-an"]
    if ac == "copy":
        return ["-c:a", "copy"]
    encoder = {"mp3": "libmp3lame", "opus": "libopus"}.get(ac, ac)
    args = ["-c:a", encoder]
    if ac in AUDIO_BITRATE_CODECS:
        args += ["-b:a", f"{opts['audio_bitrate']}k"]
    rate = opts["sample_rate"]
    # loudnorm sort en 192 kHz ; Opus, AC-3 et MP2 n'acceptent pas toutes les fréquences : 48 kHz par défaut.
    # MXF : 48 kHz seulement (une source à 44,1 kHz faisait échouer FFmpeg).
    if opts["container"] == "mxf" or (rate == "keep" and (opts["loudness"] != "none" or ac in ("opus", "ac3", "mp2"))):
        rate = "48000"
    if rate != "keep":
        args += ["-ar", rate]
    if opts["channels"] != "keep":
        args += ["-ac", opts["channels"]]
    if opts["loudness"] != "none":
        target, peak = LOUDNESS_TARGETS[opts["loudness"]]
        args += ["-af", opts.get("gain_filter") or f"loudnorm=I={target}:TP={peak}:LRA=11"]
    return args


def transcode_args(src: str, dst: str, opts: dict, nvenc: bool = False, threads: int = 2, gpu: str | None = None,
                   info: dict | None = None) -> list[str]:
    """Arguments FFmpeg (sans le binaire) : uniquement des valeurs des listes fermées ci-dessus et des nombres.
    `gpu` (mam.transcoder.gpu) : « full » = décodage, filtres CUDA et NVENC (si les réglages le permettent, sinon
    « decode ») ; « decode » = décodage NVDEC, filtres CPU."""
    from mam.transcoder.gpu import with_hwaccel
    full = gpu == "full" and nvenc and cuda_filters(opts, info) is not None
    args = _transcode_args(src, dst, opts, nvenc, threads, full, info)
    return with_hwaccel(args, src, full) if gpu and opts["video_codec"] not in ("none", "copy") else args


def _transcode_args(src: str, dst: str, opts: dict, nvenc: bool, threads: int, full: bool,
                    info: dict | None = None) -> list[str]:
    pre = ["-ss", f"{opts['trim_start']:.3f}"] if opts["trim_start"] else []
    maps = []
    if opts["video_codec"] != "none":
        maps += ["-map", "0:v:0"]
    if opts["audio_codec"] != "none":
        maps += ["-map", "0:a?" if opts["audio_tracks"] == "all" else "0:a:0?"]
    post = ["-t", f"{opts['trim_duration']:.3f}"] if opts["trim_duration"] else []
    muxer = CONTAINERS[opts["container"]][3]
    mux = ["-movflags", "+faststart"] if muxer in ("mp4", "mov", "ipod") else []
    if opts["video_codec"] == "h265" and muxer in ("mp4", "mov"):
        mux += ["-tag:v", "hvc1"]
    return [*pre, "-i", src, *maps, "-sn", "-dn", *_video_args(opts, nvenc, threads, full, info), *_audio_args(opts), *post,
            "-threads", str(max(1, threads)), *mux, "-f", muxer, dst]


def expected_duration(opts: dict, source_duration: float | None) -> float | None:
    if not source_duration:
        return opts["trim_duration"] or None
    rest = max(0.0, source_duration - opts["trim_start"])
    return min(rest, opts["trim_duration"]) if opts["trim_duration"] else rest


# --- Contrôle qualité ----------------------------------------------------------------------------------------------

QC_CODECS = {"any": "Indifférent", "h264": "H.264", "hevc": "H.265 / HEVC", "prores": "ProRes", "dnxhd": "DNxHD / DNxHR",
             "mpeg2video": "MPEG-2 / XDCAM", "vp9": "VP9", "av1": "AV1", "ffv1": "FFV1"}
QC_RESOLUTIONS = {"any": "Indifférente", "2160": "3840 × 2160", "1080": "1920 × 1080", "720": "1280 × 720",
                  "576": "720 × 576 / 1024 × 576"}
QC_FPS = {"any": "Indifférente", "23.976": "23,976", "24": "24", "25": "25", "29.97": "29,97", "30": "30", "50": "50",
          "59.94": "59,94", "60": "60"}


def clean_qc(params: dict) -> dict:
    e: dict[str, str] = {}
    o = {"source": _choice(params, "source", "original", SOURCES, e),
         "require_video": bool(params.get("require_video", True)),
         "require_audio": bool(params.get("require_audio", True)),
         "min_duration": _float(params, "min_duration", 0, 0, 86400 * 2, e),
         "max_duration": _float(params, "max_duration", 0, 0, 86400 * 2, e),
         "video_codec": _choice(params, "video_codec", "any", QC_CODECS, e),
         "resolution": _choice(params, "resolution", "any", QC_RESOLUTIONS, e),
         "fps": _choice(params, "fps", "any", QC_FPS, e),
         "loudness": bool(params.get("loudness", False)),
         "loudness_target": _float(params, "loudness_target", -23, -40, -5, e),
         "loudness_tolerance": _float(params, "loudness_tolerance", 1, 0.1, 10, e),
         "true_peak_max": _float(params, "true_peak_max", -1, -20, 3, e),
         "max_black": _float(params, "max_black", 0, 0, 3600, e),
         "max_freeze": _float(params, "max_freeze", 0, 0, 3600, e),
         "max_silence": _float(params, "max_silence", 0, 0, 3600, e),
         "silence_db": _float(params, "silence_db", -60, -90, -20, e),
         "gamut": bool(params.get("gamut", False)),
         "gamut_tolerance": _float(params, "gamut_tolerance", 1, 0, 100, e),
         "gamut_sample": _choice(params, "gamut_sample", "full", GAMUT_SAMPLES, e)}
    if o["max_duration"] and o["min_duration"] > o["max_duration"]:
        e["max_duration"] = "inférieure à la durée minimale"
    if e:
        raise OptionError(e)
    return o


# EBU R 103 (niveaux vidéo, analyse du module PAD) : toutes les trames, ou une image clé par seconde au plus.
GAMUT_SAMPLES = {"full": "Toutes les trames (exact)", "sample": "Une image par seconde (rapide)"}


def qc_needs_decode(opts: dict) -> bool:
    return bool(opts["loudness"] or opts["max_black"] or opts["max_freeze"] or opts["max_silence"] or opts.get("gamut"))


def gamut_sampled(opts: dict) -> bool:
    """Échantillonnage des images clés seulement si aucune autre analyse vidéo (noirs, figés) n'a besoin de tout."""
    return opts.get("gamut_sample") == "sample" and not (opts["max_black"] or opts["max_freeze"])


def with_opencl(args: list[str]) -> list[str]:
    """Options globales du GPU pour l'analyse EBU R 103 par OpenCL (mam.pad.gamut_filter)."""
    from mam.pad import OPENCL_DEVICE
    return ["-init_hw_device", OPENCL_DEVICE, "-filter_hw_device", "r103", *args]


def qc_args(src: str, work: str, opts: dict, has_video: bool, has_audio: bool, threads: int = 2, engine: str = "cpu",
            size: tuple[int, int] | None = None) -> list[str] | None:
    """Un seul passage FFmpeg : noirs, images figées (vidéo), silences et sonie (1re piste son), valeurs écrites dans
    des fichiers du dossier du job (lus ensuite par evaluate_qc). None : rien à décoder. `engine` « opencl » : gamut
    EBU R 103 calculé par le GPU (même résultat au pixel près ; ajouter with_opencl) ; `size` : dimensions de l'image."""
    graphs, maps = [], []
    if has_video and (opts["max_black"] or opts["max_freeze"]):
        chain = []
        if opts["max_black"]:
            chain += [f"blackdetect=d={opts['max_black']:g}:pix_th=0.10",
                      f"metadata=mode=print:key=lavfi.black_start:file={work}/black_start.txt",
                      f"metadata=mode=print:key=lavfi.black_end:file={work}/black_end.txt"]
        if opts["max_freeze"]:
            chain += [f"freezedetect=n=0.003:d={opts['max_freeze']:g}",
                      f"metadata=mode=print:key=lavfi.freezedetect.freeze_start:file={work}/freeze_start.txt",
                      f"metadata=mode=print:key=lavfi.freezedetect.freeze_end:file={work}/freeze_end.txt"]
        graphs.append("[0:v:0]" + ",".join(chain) + "[vq]")
        maps += ["-map", "[vq]"]
    pre: list[str] = []
    if has_video and opts.get("gamut"):
        from mam.pad import gamut_filter
        sampled = gamut_sampled(opts)
        graphs.append(gamut_filter(f"{work}/gamut.txt", 1.0 if sampled else 0, engine, size=size) + "[gq]")
        maps += ["-map", "[gq]"]
        if sampled:
            pre += ["-skip_frame:v", "nokey"]
    if has_audio and (opts["max_silence"] or opts["loudness"]):
        chain = []
        if opts["max_silence"]:
            chain += [f"silencedetect=n={opts['silence_db']:g}dB:d={opts['max_silence']:g}",
                      f"ametadata=mode=print:key=lavfi.silence_start:file={work}/silence_start.txt",
                      f"ametadata=mode=print:key=lavfi.silence_end:file={work}/silence_end.txt"]
        if opts["loudness"]:
            chain += ["ebur128=peak=true:metadata=1", f"ametadata=mode=print:file={work}/r128.txt"]
        graphs.append("[0:a:0]" + ",".join(chain) + "[aq]")
        maps += ["-map", "[aq]"]
    if not graphs:
        return None
    return [*pre, "-i", src, "-filter_complex", ";".join(graphs), *maps, "-threads", str(max(1, threads)), "-f", "null", "-"]


def _values(path: str, key: str) -> list[float]:
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k == key:
                    try:
                        out.append(float(v))
                    except ValueError:
                        pass
    except FileNotFoundError:
        pass
    return out


def _segments(work: str, name: str, key: str, duration: float) -> list[tuple[float, float]]:
    starts = _values(os.path.join(work, f"{name}_start.txt"), f"{key}_start")
    ends = _values(os.path.join(work, f"{name}_end.txt"), f"{key}_end")
    segs = []
    for i, s in enumerate(starts):
        e = ends[i] if i < len(ends) else duration           # jusqu'à la fin du fichier
        segs.append((round(s, 2), round(max(s, e), 2)))
    return segs


def _rate(value) -> float:
    try:
        num, _, den = str(value).partition("/")
        return float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0


def _check(key: str, label: str, ok: bool, value, expected) -> dict:
    return {"key": key, "label": label, "ok": bool(ok), "value": value, "expected": expected}


def evaluate_qc(probe: dict, opts: dict, work: str | None = None) -> dict:
    """Rapport : liste de contrôles {key, label, ok, value, expected} et résultat global."""
    from mam.pad import parse_r128
    streams = probe.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")), None)
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    try:
        duration = float((probe.get("format") or {}).get("duration") or 0)
    except ValueError:
        duration = 0.0
    checks = [_check("readable", "Fichier lisible", bool(streams), probe.get("format", {}).get("format_name"), "lisible")]
    if opts["require_video"]:
        checks.append(_check("video", "Piste vidéo", video is not None, video.get("codec_name") if video else None, "présente"))
    if opts["require_audio"]:
        checks.append(_check("audio", "Piste son", bool(audio), len(audio), "au moins une"))
    if opts["min_duration"]:
        checks.append(_check("min_duration", "Durée minimale", duration >= opts["min_duration"], round(duration, 2),
                             f"≥ {opts['min_duration']:g} s"))
    if opts["max_duration"]:
        checks.append(_check("max_duration", "Durée maximale", duration <= opts["max_duration"], round(duration, 2),
                             f"≤ {opts['max_duration']:g} s"))
    if opts["video_codec"] != "any":
        name = video.get("codec_name") if video else None
        checks.append(_check("video_codec", "Codec vidéo", name == opts["video_codec"], name, QC_CODECS[opts["video_codec"]]))
    if opts["resolution"] != "any":
        size = (video.get("width"), video.get("height")) if video else None
        want = {"2160": {(3840, 2160)}, "1080": {(1920, 1080)}, "720": {(1280, 720)},
                "576": {(720, 576), (1024, 576)}}[opts["resolution"]]
        checks.append(_check("resolution", "Résolution", size in want, f"{size[0]} × {size[1]}" if size else None,
                             QC_RESOLUTIONS[opts["resolution"]]))
    if opts["fps"] != "any":
        fps = _rate(video.get("r_frame_rate") or video.get("avg_frame_rate")) if video else 0.0
        want = _rate(FPS_EXPR.get(opts["fps"], opts["fps"]))
        checks.append(_check("fps", "Cadence", abs(fps - want) < 0.01, round(fps, 3) if fps else None, QC_FPS[opts["fps"]]))
    if work is not None:
        if opts["max_black"] and video is not None:
            segs = _segments(work, "black", "lavfi.black", duration)
            checks.append(_check("black", "Noirs", not segs, segs[:20], f"aucun noir de {opts['max_black']:g} s ou plus"))
        if opts["max_freeze"] and video is not None:
            segs = _segments(work, "freeze", "lavfi.freezedetect.freeze", duration)
            checks.append(_check("freeze", "Images figées", not segs, segs[:20], f"aucune de {opts['max_freeze']:g} s ou plus"))
        if opts["max_silence"] and audio:
            segs = _segments(work, "silence", "lavfi.silence", duration)
            checks.append(_check("silence", "Silences", not segs, segs[:20],
                                 f"aucun de {opts['max_silence']:g} s ou plus sous {opts['silence_db']:g} dB"))
        if opts["loudness"] and audio:
            try:
                with open(os.path.join(work, "r128.txt"), encoding="utf-8", errors="replace") as f:
                    m = parse_r128(f.read())
            except FileNotFoundError:
                m = {"integrated": None, "true_peak": None}
            integ, peak = m.get("integrated"), m.get("true_peak")
            target, tol = opts["loudness_target"], opts["loudness_tolerance"]
            checks.append(_check("loudness", "Sonie intégrée", integ is not None and abs(integ - target) <= tol,
                                 None if integ is None else round(integ, 1), f"{target:g} ± {tol:g} LUFS"))
            checks.append(_check("true_peak", "Crête vraie", peak is None or peak <= opts["true_peak_max"],
                                 None if peak is None else round(peak, 1), f"≤ {opts['true_peak_max']:g} dBTP"))
        if opts.get("gamut") and video is not None:
            from mam.pad import GAMUT_HI, GAMUT_LO, parse_gamut
            try:
                with open(os.path.join(work, "gamut.txt"), encoding="utf-8", errors="replace") as f:
                    g = parse_gamut(f.read(), 1.0 if gamut_sampled(opts) else 0, opts["gamut_tolerance"] / 100)
            except FileNotFoundError:
                g = {"fields": 0, "max_ratio": None, "over": 0}
            r = g.get("max_ratio")
            how = "1 image/s" if gamut_sampled(opts) else "toutes les trames"
            value = None if r is None else (f"{r * 100:.2f} % au pire" + (f" à {g['worst_time']:.1f} s" if g.get("worst_time") is not None else "")
                                            + f", {g['over']} trame(s) hors tolérance sur {g['fields']} ({how})")
            checks.append(_check("gamut", "Niveaux vidéo (EBU R 103)", r is not None and g["over"] == 0, value,
                                 f"RGB {GAMUT_LO}–{GAMUT_HI} (10 bits), ≤ {opts['gamut_tolerance']:g} % de pixels hors plage par trame"))
    failed = [c["label"] for c in checks if not c["ok"]]
    return {"passed": not failed, "checks": checks, "failed": failed, "duration": round(duration, 3)}


# --- Service : file des travaux média ------------------------------------------------------------------------------

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# Travaux sans FFmpeg (lecture, copie ou suppression de fichiers) : un fil leur est réservé (voie rapide), pour ne pas
# attendre des minutes derrière des encodages un travail d'une seconde.
LIGHT_KINDS = ("copy", "checksum", "sidecar", "stat", "purge", "purge_files", "unarchive")
# Transferts de fichiers entiers (archiver, restaurer, déposer, livrer) : aucun encodage, mais des minutes pour un gros
# fichier. Leur propre fil : ils n'attendent pas les encodages (constaté : « Archiver » sans départ après 15 min) et ne
# retiennent pas la voie rapide. Restaurer un extrait découpe avec FFmpeg, sans réencoder, dans la limite des places.
TRANSFER_KINDS = ("archive", "restore", "restore_part", "deposit", "deliver")


class JobFailed(Exception):
    """Erreur définitive du travail (l'étape du workflow passe en échec avec ce message)."""


class Abandoned(BaseException):
    """Job annulé pendant le traitement. BaseException : aucun repli (GPU puis CPU, nouvel essai) ne doit le rattraper."""


# Travaux en cours dans CE processus : id → (fil, tentative). Le chien de garde y trouve le fil d'un travail figé (pile
# journalisée, travail repris, fil remplacé) ; la tentative sert de jeton : un fil figé qui se réveille après la reprise
# ne peut plus écrire de résultat (_finish ignoré).
_ACTIVE: dict = {}
_ACTIVE_LOCK = threading.Lock()
_CLOSING = threading.Event()             # service en cours d'arrêt : travaux rendus, plus rien n'est écrit pour eux


def hand_over(session_factory) -> int:
    """Arrêt du service (déploiement, redémarrage) : rend ses travaux en cours, repris aussitôt par le nouveau service.
    Sans cela, ils restaient affichés « en cours » jusqu'au chien de garde (STALE_SECONDS) pendant que d'autres prenaient
    leur place. À appeler juste avant la fin du processus : leurs fils ne sont pas interrompus."""
    from mam.models import WorkflowMediaJob
    _CLOSING.set()
    with _ACTIVE_LOCK:
        mine = [(job_id, attempt) for job_id, (_, attempt) in _ACTIVE.items()]
    n = 0
    with session_factory() as db:
        for job_id, attempt in mine:                     # jeton de prise : jamais le travail repris par un autre
            n += db.execute(update(WorkflowMediaJob).where(WorkflowMediaJob.id == job_id,
                                                           WorkflowMediaJob.status == "processing",
                                                           WorkflowMediaJob.attempts == attempt)
                            .values(status="pending", detail="repris après le redémarrage du service")
                            .execution_options(synchronize_session=False)).rowcount
        db.commit()
    if n:
        log.info("arrêt : %d travail(aux) média rendus, repris par le prochain service", n,
                 extra={"event": "workflow_media_handed_over", "count": n})
    return n
_CURRENT = threading.local()
CLIP_SOURCE_NAMES = ("source", "input.")          # fichier source d'un travail dans son dossier (pas logo, sous-titres…)


def is_clip_source(path) -> bool:
    return isinstance(path, str) and os.path.basename(path).startswith(CLIP_SOURCE_NAMES)


def clip_inputs(args: list[str], clip: list[float]) -> list[str]:
    """Subclip : lecture du seul segment [début, fin[ de la source (options d'entrée -ss / -to : à l'image près quand
    le flux est réencodé, sur l'image clé précédente quand il est recopié ; horodatage repartant de 0)."""
    out: list[str] = []
    i = 0
    while i < len(args):
        if args[i] == "-i" and i + 1 < len(args) and is_clip_source(args[i + 1]):
            out += ["-ss", f"{clip[0]:.3f}", "-to", f"{clip[1]:.3f}"]
        out.append(args[i])
        i += 1
    return out


def _stack_of(thread_id: int | None) -> str:
    import sys
    import traceback
    frame = sys._current_frames().get(thread_id) if thread_id else None
    return "".join(traceback.format_stack(frame))[-6000:] if frame is not None else "(fil introuvable)"


class MediaWatchdog:
    """Indépendant des fils de travail (qui peuvent être tous bloqués) : toutes les 30 s, un travail « en cours » sans
    signe de vie depuis STALE_SECONDS est remis en file ; s'il tournait dans ce processus, la pile de son fil est
    journalisée (diagnostic) et un fil de remplacement démarre (MAX_REPLACEMENTS au plus, puis redémarrage demandé)."""
    MAX_REPLACEMENTS = 8

    def __init__(self, session_factory, spawn, interval: float = 30.0):
        self.session, self.spawn, self.interval = session_factory, spawn, interval
        self.replaced = 0

    def check(self) -> int:
        from mam.models import WorkflowMediaJob
        limit = utcnow() - timedelta(seconds=STALE_SECONDS)
        with self.session() as db:
            stale = list(db.scalars(select(WorkflowMediaJob).where(WorkflowMediaJob.status == "processing",
                                                                   WorkflowMediaJob.heartbeat_at < limit)))
            for job in stale:
                n = db.execute(update(WorkflowMediaJob).where(WorkflowMediaJob.id == job.id,
                                                              WorkflowMediaJob.status == "processing",
                                                              WorkflowMediaJob.heartbeat_at < limit)
                               .values(status="pending", detail="repris : plus de signe de vie du traitement")
                               .execution_options(synchronize_session=False)).rowcount
                db.commit()
                if not n:
                    continue
                with _ACTIVE_LOCK:
                    local = _ACTIVE.pop(job.id, None)
                if local is None:                                    # autre processus arrêté : simple reprise
                    log.warning("travail média de workflow repris (service arrêté pendant le traitement)",
                                extra={"event": "workflow_media_recovered", "media_job_id": str(job.id), "kind": job.kind})
                    continue
                log.error("travail média de workflow figé : repris par un autre fil (pile du fil bloqué jointe)",
                          extra={"event": "workflow_media_stuck", "media_job_id": str(job.id), "kind": job.kind,
                                 "detail": job.detail, "progress": job.progress, "stack": _stack_of(local[0]),
                                 "action": "si le message se répète : transmettre la pile aux développeurs ; vérifier "
                                           "le réseau entre le worker et le manager (PostgreSQL, MinIO, Redis)"})
                if self.replaced < self.MAX_REPLACEMENTS:
                    self.replaced += 1
                    self.spawn(self.replaced)
                else:
                    log.error("trop de fils de travaux média figés : redémarrer le service transcoder",
                              extra={"event": "workflow_media_threads_exhausted",
                                     "action": "docker service update --force mam_transcoder"})
        return len(stale)

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.wait(self.interval):
            try:
                self.check()
            except Exception:
                log.exception("chien de garde des travaux média : erreur (nouvel essai)",
                              extra={"event": "workflow_media_watchdog_error"})


OP_LABELS = {"rewrap": "rewrap", "timecode": "timecode", "convert": "conversion", "overlay": "incrustation",
             "slate": "slate / mire", "pse": "analyse PSE (flashs)", "audiomap": "pistes audio",
             "upscale": "agrandissement", "downscale": "réduction", "transcode": "transcodage"}


def _op_ext(o: dict) -> str:
    from mam.workflows.media_ops import output_of
    return output_ext(o["enc"])[0] if o["op"] == "transcode" else output_of(o)[1]


class MediaRunner:
    def __init__(self, session_factory, storage, mount_root: str, ffmpeg=None, workspace=None, probe=None,
                 slots=None, nvenc=None, threads: int = 2, timeout: int = 86400, idle_timeout: int | None = 300,
                 require_mount: bool = True, clock=time.monotonic, script_runner=None, whisper_gpu=None, opencl=None,
                 source_cache=None):
        from mam.transcoder.ffmpeg import run_ffmpeg
        self.source_cache = source_cache                     # sources gardées d'une brique à l'autre ; None : toujours relues
        self.session = session_factory
        self.storage = storage
        self.mount_root = mount_root
        self.ffmpeg = ffmpeg or run_ffmpeg
        self.workspace = workspace or self._tempdir
        self.probe = probe
        self.slots = slots
        # Travaux qui attendent une place FFmpeg : étape affichée « en attente » ; texte de l'étape en cours, remis dès
        # que le traitement reprend (place obtenue, première progression) pour repasser « en action ».
        self._resume: dict = {}
        self._last_detail: dict = {}
        self.nvenc = nvenc
        self.threads = threads
        self.timeout = timeout
        self.idle_timeout = idle_timeout
        self.require_mount = require_mount
        self.clock = clock
        # Scripts (brique « Script ») : conteneur jetable du lanceur (sans réseau) ; None : refusés (FFMPEG_RUNNER=local).
        self.script_runner = script_runner
        # Transcription Whisper sur GPU (essai CUDA du lanceur, mam.transcoder.nvenc.NvencDetector) ; None : CPU.
        self.whisper_gpu = whisper_gpu
        # Filtres OpenCL (conversion HDR → SDR) : essai OpenCL du lanceur ; None : CPU.
        self.opencl = opencl

    @staticmethod
    @contextmanager
    def _tempdir():
        import tempfile
        with tempfile.TemporaryDirectory(prefix="mam-wf-") as d:
            yield d

    # Boucle ---------------------------------------------------------------------------------------------------------
    def run_forever(self, stop: threading.Event, idle: float = 2.0, kinds: tuple[str, ...] | None = None) -> None:
        """`kinds` : seulement ces types de travaux (voie rapide, transferts) ; None : tous."""
        log.info("travaux média des workflows : service démarré", extra={"event": "workflow_media_started"})
        while not stop.is_set():
            try:
                self.recover_stale()
                worked = self.run_once(kinds)
            except Exception:
                log.exception("travaux média des workflows : boucle interrompue (PostgreSQL injoignable ?), nouvel essai",
                              extra={"event": "workflow_media_loop_failed"})
                worked = False
            if not worked:
                if self.source_cache is not None and kinds == LIGHT_KINDS:          # un seul fil s'en charge (voie rapide)
                    self.source_cache.purge()
                stop.wait(idle)

    def recover_stale(self) -> int:
        from mam.models import WorkflowMediaJob
        limit = utcnow() - timedelta(seconds=STALE_SECONDS)
        with self.session() as db:
            n = db.execute(update(WorkflowMediaJob).where(WorkflowMediaJob.status == "processing",
                                                          WorkflowMediaJob.heartbeat_at < limit)
                           .values(status="pending", detail="repris après l'arrêt du service")).rowcount
            db.commit()
        return n

    def run_once(self, kinds: tuple[str, ...] | None = None) -> bool:
        from mam.models import WorkflowMediaJob, WorkflowRun, WorkflowStep
        with self.session() as db:
            # Priorité du job, puis exécution la plus ancienne d'abord : finir celles qui sont commencées, au lieu de les faire toutes avancer un
            # peu et finir tard. À priorité égale, aucune ne peut attendre sans fin : une
            # exécution plus récente passe toujours après.
            query = (select(WorkflowMediaJob).outerjoin(WorkflowRun, WorkflowRun.id == WorkflowMediaJob.run_id)
                     .where(WorkflowMediaJob.status == "pending", or_(WorkflowMediaJob.retry_at.is_(None), WorkflowMediaJob.retry_at <= utcnow()))
                     .order_by(case((WorkflowMediaJob.kind == "script_test", 9), else_=func.coalesce(WorkflowRun.priority, 0)).desc(),   # essai : quelqu'un attend
                                func.coalesce(WorkflowRun.created_at, WorkflowMediaJob.created_at),
                               WorkflowMediaJob.created_at).limit(20))
            jobs = list(db.scalars(query.where(WorkflowMediaJob.kind.in_(kinds)) if kinds else query))
            for job in jobs:
                step = db.get(WorkflowStep, job.step_id) if job.step_id else None
                # Étape annulée, ou exécution supprimée (workflow supprimé : run_id et step_id remis à NULL) : rien n'attend
                # plus le résultat, le travail n'est pas exécuté (constaté : des dizaines exécutées pour rien).
                orphan = job.step_id is None and job.run_id is None and job.kind not in ("purge_files", "script_test")
                if orphan or (job.step_id and (step is None or step.status not in ("running", "ready", "on_hold"))):
                    db.execute(update(WorkflowMediaJob).where(WorkflowMediaJob.id == job.id, WorkflowMediaJob.status == "pending")
                               .values(status="cancelled", finished_at=utcnow(), detail="étape annulée"))
                    db.commit()
                    continue
                if job.retry_at is not None and not outage.services_up(getattr(self.slots, "r", None), self.storage):
                    job.retry_at = utcnow() + outage.RECHECK     # toujours en panne : attendre sans user un essai
                    db.commit()
                    continue
                if (job.attempts or 0) >= MAX_CLAIMS:            # figé à chaque reprise : jamais refait sans fin
                    self._finish(job.id, "failed", error=f"travail repris {job.attempts} fois sans aboutir : abandonné")
                    log.error("travail média de workflow abandonné après %d reprises", job.attempts,
                              extra={"event": "workflow_media_failed", "media_job_id": str(job.id), "kind": job.kind,
                                     "action": "vérifier le stockage et le réseau, puis relancer le job"})
                    continue
                claimed = db.execute(update(WorkflowMediaJob).where(WorkflowMediaJob.id == job.id,
                                                                    WorkflowMediaJob.status == "pending",
                                                                    WorkflowMediaJob.attempts == job.attempts).values(
                    status="processing", attempts=WorkflowMediaJob.attempts + 1, started_at=utcnow(),
                    node=get_settings().mam_node or "local",
                    heartbeat_at=utcnow(), retry_at=None, progress=0, detail="démarrage", error=None)
                    .execution_options(synchronize_session=False)).rowcount
                db.commit()
                if claimed:
                    attempt = (job.attempts or 0) + 1
                    _CURRENT.claim = (job.id, attempt)
                    with _ACTIVE_LOCK:
                        _ACTIVE[job.id] = (threading.get_ident(), attempt)
                    try:
                        self.process(job.id)
                    finally:
                        _CURRENT.claim = None
                        self._resume.pop(job.id, None)
                        self._last_detail.pop(job.id, None)
                        with _ACTIVE_LOCK:
                            if _ACTIVE.get(job.id, (None, None))[1] == attempt:
                                _ACTIVE.pop(job.id, None)
                    return True
        return False

    # Suivi ----------------------------------------------------------------------------------------------------------
    def _step(self, job_id, detail: str | None = None, progress: float | None = None) -> None:
        from mam.models import WorkflowMediaJob
        if _CLOSING.is_set():                                    # travail rendu : il appartient au prochain service
            return
        values = {"heartbeat_at": utcnow()}
        if detail is not None:
            values["detail"] = detail
            if detail.startswith("en attente"):
                self._resume.setdefault(job_id, self._last_detail.get(job_id) or "traitement en cours")
            else:
                self._last_detail[job_id] = detail
                self._resume.pop(job_id, None)
        elif progress is not None and job_id in self._resume:
            values["detail"] = self._resume.pop(job_id)          # le traitement avance : plus en attente
        if progress is not None:
            values["progress"] = max(0, min(100, int(progress)))
        with self.session() as s:
            s.execute(update(WorkflowMediaJob).where(WorkflowMediaJob.id == job_id).values(**values))
            s.commit()

    def _beat(self, job_id):
        """Signe de vie au passage des octets (au plus un toutes les BEAT_SECONDS) : un gros fichier dont l'envoi dure
        plus de STALE_SECONDS n'est plus pris pour un travail figé et refait en boucle ; un transfert réellement
        bloqué (plus aucun octet) reste détecté."""
        last = [time.monotonic()]

        def beat(*_) -> None:
            now = time.monotonic()
            if now - last[0] >= BEAT_SECONDS:
                last[0] = now
                try:
                    self._step(job_id)
                except Exception:                         # base injoignable un instant : le transfert continue
                    log.warning("signe de vie d'un travail média non écrit", extra={"event": "workflow_media_beat_failed"})
        return beat

    def _put(self, job_id, key: str, fileobj, mime: str, keep: str | None = None) -> None:
        """`keep` : chemin du fichier envoyé, gardé sur le nœud pour la brique suivante (mam.workflows.source_cache)."""
        self.storage.put(key, _Alive(fileobj, self._beat(job_id)), mime)
        version = getattr(self.storage, "version", None)
        if keep and self.source_cache is not None and version is not None:
            try:
                self.source_cache.keep(key, *version(key), keep)
            except Exception as exc:                     # le fichier est enregistré : ce gain ne doit pas faire échouer le travail
                log.info("fichier produit non gardé pour la brique suivante", extra={"error": str(exc)[:200]})

    def _get(self, job_id, key: str, fileobj) -> None:
        self.storage.download(key, _Alive(fileobj, self._beat(job_id)))

    def _chunks(self, job_id, chunks):
        beat = self._beat(job_id)
        for data in chunks:
            beat()
            yield data

    def _abandoned(self, job_id, claimed: bool | None = None) -> bool:
        """Plus rien n'attend ce travail : job annulé ou supprimé, ou étape abandonnée par une autre branche."""
        from mam.models import WorkflowMediaJob, WorkflowStep
        if claimed is None:
            claimed = (getattr(_CURRENT, "claim", None) or (None,))[0] == job_id
        try:
            with self.session() as db:
                row = db.execute(select(WorkflowMediaJob.step_id, WorkflowStep.status, WorkflowMediaJob.kind, WorkflowMediaJob.status).outerjoin(
                    WorkflowStep, WorkflowStep.id == WorkflowMediaJob.step_id).where(WorkflowMediaJob.id == job_id)).first()
        except Exception:                                    # base injoignable un instant : on continue
            return False
        if row is not None and row[2] == "script_test":      # essai d'un script : sans exécution, arrêté par sa page
            return row[3] == "cancelled"
        if row is None or row[0] is None:                    # exécution supprimée pendant le traitement
            return claimed
        return row[1] not in ("running", "ready", "on_hold")

    @contextmanager
    def _alive(self, job_id):
        """Signe de vie pendant l'exécution d'un conteneur (script, transcription, FFmpeg sans durée connue) : sa durée
        est bornée par le lanceur (plafond et inactivité), ce n'est pas au chien de garde de l'interrompre. Job annulé :
        conteneur arrêté, sa place sert aussitôt à un autre."""
        stop, abandoned = threading.Event(), threading.Event()
        stopper = getattr(self.ffmpeg, "stopper", lambda: None)()          # None : FFmpeg local, il va à son terme
        claimed = (getattr(_CURRENT, "claim", None) or (None,))[0] == job_id

        def loop() -> None:
            beat = time.monotonic()
            while not stop.wait(min(ABANDON_SECONDS, BEAT_SECONDS)):
                if stopper is not None and (abandoned.is_set() or self._abandoned(job_id, claimed)):
                    abandoned.set()
                    stopper()                                # répété : le conteneur démarrait peut-être à cet instant
                if time.monotonic() - beat < BEAT_SECONDS:
                    continue
                beat = time.monotonic()
                try:
                    self._step(job_id)
                except Exception:
                    log.warning("signe de vie d'un travail média non écrit", extra={"event": "workflow_media_beat_failed"})
        t = threading.Thread(target=loop, name="workflow-media-beat", daemon=True)
        t.start()
        try:
            yield
        except Exception:
            if abandoned.is_set():                           # arrêté exprès : jamais un échec, même si la base ne répond plus
                raise Abandoned from None
            raise
        finally:
            stop.set()
            t.join(5)

    def _progress(self, job_id, lo: float, hi: float):
        last = [0.0]

        def on_progress(frac: float) -> None:
            if self.clock() - last[0] >= PROGRESS_SECONDS:
                last[0] = self.clock()
                self._step(job_id, progress=lo + (hi - lo) * frac)
        return on_progress

    @contextmanager
    def _slot(self, job_id):
        if self.slots is None:
            yield
            return
        token = self.slots.try_acquire()
        waited = False
        while token is None:
            if not waited:
                self._step(job_id, "en attente d'une place FFmpeg")
                waited = True
            time.sleep(0.5)
            if self._abandoned(job_id):
                raise Abandoned
            self._step(job_id)
            token = self.slots.try_acquire()
        if waited and job_id in self._resume:
            self._step(job_id, self._resume[job_id])             # place obtenue : de nouveau « en action »
        with self.slots.hold(token):
            yield

    def _launch(self, job_id, fn) -> None:
        """Lance un conteneur ; lanceur plein (429 : places prises par un grand conteneur de transcription, des proxys
        d'ingest en direct…) : place rendue, attente, nouvel essai, jusqu'à BUSY_WAIT_SECONDS. Le compteur partagé des
        places ne connaît pas le poids réel des conteneurs : sans cela la brique échouait (« capacité atteinte »)."""
        from mam.transcoder.remote import LauncherBusy, LauncherUnavailable, Turn
        deadline = self.clock() + BUSY_WAIT_SECONDS
        # Attente (compteur de places, lanceur plein) et travail du conteneur, comptés à part (métrique « phase »).
        begin, accepted = time.monotonic(), []
        turn, waited = Turn(self._run_priority(job_id), on_start=lambda: accepted.append(time.monotonic())), None
        while True:
            if self._abandoned(job_id):
                raise Abandoned
            try:
                with self._slot(job_id), self._alive(job_id), turn:
                    entered = time.monotonic()
                    try:
                        fn()
                    except LauncherBusy:
                        raise
                    except BaseException:
                        self._spent(begin, accepted[0] if accepted else entered)
                        raise
                    self._spent(begin, accepted[0] if accepted else entered)
                return
            except LauncherBusy as exc:
                down = isinstance(exc, LauncherUnavailable)
                if self.clock() >= deadline:
                    raise JobFailed(f"lanceur FFmpeg injoignable depuis {BUSY_WAIT_SECONDS // 60} min : réessayez plus tard"
                                    if down else
                                    f"lanceur FFmpeg plein depuis {BUSY_WAIT_SECONDS // 60} min : réessayez plus tard") from None
                reason = ("en attente du lanceur FFmpeg (redémarrage)" if down
                          else "en attente d'une place FFmpeg (lanceur plein)")
                if waited != reason:                               # le motif change : lanceur revenu, mais plein
                    self._step(job_id, reason)
                    waited = reason
                    log.info("lanceur FFmpeg injoignable : travail média en attente" if down
                             else "lanceur FFmpeg plein : travail média en attente d'une place",
                             extra={"event": "workflow_media_launcher_down" if down else "workflow_media_launcher_busy",
                                    "job_id": str(job_id)})
                time.sleep(turn.delay(exc))
                self._step(job_id)
                if not exc.next_in_line:
                    turn.priority = self._run_priority(job_id)         # modifiable pendant l'attente
            except Exception:
                if self._abandoned(job_id):                            # conteneur arrêté exprès : pas un échec, aucun repli
                    raise Abandoned from None
                raise

    @staticmethod
    def _spent(begin: float, started: float) -> None:
        times = getattr(_CURRENT, "times", None)
        if times is not None:
            times["wait"] += started - begin
            times["ffmpeg"] += time.monotonic() - started

    def _run_priority(self, job_id) -> int:
        from mam.models import WorkflowMediaJob, WorkflowRun
        with self.session() as db:
            return db.scalar(select(WorkflowRun.priority).join(WorkflowMediaJob, WorkflowMediaJob.run_id == WorkflowRun.id)
                             .where(WorkflowMediaJob.id == job_id)) or 0

    def _ff(self, job_id, args, duration=None, lo=5, hi=95, gpu=False, large=False) -> None:
        clip = getattr(_CURRENT, "clip", None)
        if clip:
            args = clip_inputs(args, clip)
        kw = {"on_progress": self._progress(job_id, lo, hi), "duration": duration} if duration else {}
        if self.idle_timeout:
            kw["idle_timeout"] = self.idle_timeout
        if gpu:
            kw["gpu"] = gpu                          # True (NVENC, NVDEC, CUDA) ou « opencl »
        if large:
            kw["size"] = "large"
        self._launch(job_id, lambda: self.ffmpeg(args, self.timeout, **kw))

    # GPU (décodage NVDEC, filtres CUDA / OpenCL, NVENC : mam.transcoder.gpu) ; le CPU reste le mode de repli -------
    def _gpu_ok(self) -> bool:
        return bool(self.nvenc and self.nvenc.status().available)

    def _decode_mode(self, info: dict | None, setting: str = "auto") -> str | None:
        """« full », « decode » ou None : GPU détecté (essai NVENC du lanceur), réglage de la brique, source décodable
        par NVDEC et assez longue pour amortir le démarrage du GPU."""
        from mam.transcoder import gpu
        if setting == "off" or not info or not gpu.worth_it(info) or not self._gpu_ok():
            return None
        return gpu.nvdec_mode(info)

    def _ff_attempts(self, job_id, attempts: list, duration=None, lo=5, hi=95, dst: str | None = None,
                     info: dict | None = None) -> str:
        """Exécute le premier essai qui réussit parmi [(nom, arguments, gpu)] : GPU d'abord, CPU en dernier. Un échec
        sur GPU (pilote, mémoire vidéo, flux refusé par NVDEC, lanceur qui refuse le GPU) est consigné, le fichier
        partiel supprimé, et le traitement refait entièrement avec l'essai suivant. Renvoie le nom de l'essai réussi."""
        from mam.transcoder.ffmpeg import FFmpegTimeout
        # Encodage lourd sur processeur : grand conteneur, donné sans GPU ; le décodage par la carte n'y gagnerait rien.
        heavy = heavy_encode(attempts[-1][1], info)
        if heavy:
            attempts = [a for a in attempts if not (a[2] and heavy_encode(a[1], info))]
        for i, (name, args, gpu) in enumerate(attempts):
            try:
                self._ff(job_id, args, duration, lo, hi, gpu=gpu, **({"large": True} if heavy and not gpu else {}))
                return name
            except (JobFailed, FFmpegTimeout):
                raise
            except Exception as exc:
                if i == len(attempts) - 1:
                    raise
                log.warning("traitement sur GPU en échec : nouvel essai (%s)", attempts[i + 1][0],
                            extra={"event": "workflow_media_gpu_fallback", "job_id": str(job_id), "mode": name,
                                   "next": attempts[i + 1][0], "error": " ".join(str(exc).split())[:400]})
                if name == "opencl" and self.opencl is not None:
                    self.opencl.invalidate(" ".join(str(exc).split())[:300])    # écarté jusqu'à la prochaine vérification
                if dst and os.path.exists(dst):
                    os.remove(dst)
        raise JobFailed("aucun essai")

    def _decode_attempts(self, args: list[str], src: str, info: dict | None) -> list:
        """Analyse seule (plans, contrôle qualité, PSE) : décodage NVDEC si possible, filtres CPU ; repli CPU."""
        from mam.transcoder.gpu import with_hwaccel
        mode = self._decode_mode(info)
        return ([("nvdec", with_hwaccel(args, src), True)] if mode else []) + [("cpu", args, False)]

    def _opencl_attempt(self, args: list[str]) -> list:
        """Premier essai du gamut EBU R 103 : GPU par OpenCL, s'il est réellement utilisable (sinon : aucun essai)."""
        usable = self.opencl is not None and self.opencl.status().available
        return [("opencl", with_opencl(args), "opencl")] if usable else []

    @staticmethod
    def _size(info: dict | None) -> tuple[int, int] | None:
        from mam.transcoder.gpu import video_stream
        v = video_stream(info or {}) or {}
        return (int(v["width"]), int(v["height"])) if v.get("width") and v.get("height") else None

    def _probe_quiet(self, path: str) -> dict | None:
        try:
            return self._probe(path)
        except Exception:
            return None

    def _finish(self, job_id, status: str, result: dict | None = None, error: str | None = None) -> None:
        from mam.models import WorkflowMediaJob, WorkflowStep
        with self.session() as db:
            job = db.get(WorkflowMediaJob, job_id)
            if job is None:
                return
            if not self._owns(job):
                log.warning("résultat d'un travail média ignoré : repris entre-temps par un autre fil",
                            extra={"event": "workflow_media_late_result", "media_job_id": str(job_id)})
                return
            job.status, job.finished_at, job.result = status, utcnow(), result
            job.error = (error or "")[:2000] or None
            job.progress = 100 if status == "done" else job.progress
            job.detail = "terminé" if status == "done" else "échec"
            if job.step_id:                              # l'étape qui attend reprend tout de suite
                db.execute(update(WorkflowStep).where(WorkflowStep.id == job.step_id, WorkflowStep.status == "running")
                           .values(next_attempt_at=utcnow()))
            db.commit()

    @staticmethod
    def _owns(job) -> bool:
        """Ce fil détient-il encore ce travail ? (pas de jeton : appel direct, tests)"""
        claim = getattr(_CURRENT, "claim", None)
        if not claim or claim[0] != job.id:
            return True
        return job.status == "processing" and job.attempts == claim[1]

    # Traitement -----------------------------------------------------------------------------------------------------
    def process(self, job_id) -> None:
        """Un travail, avec ses métriques (type, issue, durée) pour Grafana."""
        import time as _time

        from mam import metrics
        from mam.models import WorkflowMediaJob
        with self.session() as db:
            job = db.get(WorkflowMediaJob, job_id)
            kind = job.kind if job is not None else "other"
            if kind == "op":
                kind = str((job.params or {}).get("op") or "op")
            first = job is not None and (job.attempts or 0) <= 1 and job.started_at and job.created_at
            queued = (job.started_at - job.created_at).total_seconds() if first else 0.0
        label = kind if kind in metrics.WORKFLOW_MEDIA_KINDS else "other"
        started = _time.monotonic()
        metrics.WORKFLOW_MEDIA_RUNNING.labels(label).inc()
        outcome = "failed"
        times = _CURRENT.times = {"wait": 0.0, "ffmpeg": 0.0}
        try:
            outcome = self._process(job_id)
        finally:
            _CURRENT.times = None
            spent = {**times, "other": _time.monotonic() - started - sum(times.values())}
            if queued:                                   # avant qu'un fil du worker ne le prenne
                spent["wait"] += queued
            for phase, seconds in spent.items():
                metrics.WORKFLOW_MEDIA_TIME.labels(label, phase).inc(max(0.0, seconds))
            metrics.WORKFLOW_MEDIA_RUNNING.labels(label).dec()
            metrics.WORKFLOW_MEDIA.labels(label, outcome).inc()
            if outcome != "retry":
                metrics.WORKFLOW_MEDIA_DURATION.labels(label).observe(_time.monotonic() - started)

    def _process(self, job_id) -> str:
        clip = None
        with self.session() as db:
            from mam.models import WorkflowMediaJob
            job = db.get(WorkflowMediaJob, job_id)
            clip = (job.params or {}).get("clip") if job is not None else None
        _CURRENT.clip = [float(clip[0]), float(clip[1])] if isinstance(clip, list) and len(clip) == 2 else None
        try:
            return self._process_job(job_id)
        finally:
            _CURRENT.clip = None

    def _process_job(self, job_id) -> str:
        from mam.models import WorkflowMediaJob
        from mam.storage import StorageError
        with self.session() as db:
            job = db.get(WorkflowMediaJob, job_id)
            kind, params, attempts = job.kind, dict(job.params or {}), job.attempts
            ctx = {"media_job_id": str(job.id), "kind": kind, "run_id": str(job.run_id) if job.run_id else None}
        handler = {"transcode": self._transcode, "qc": self._qc, "copy": self._copy, "deposit": self._deposit, "stat": self._stat,
                   "purge": self._purge, "purge_files": self._purge_files, "script": self._script, "script_test": self._script,
                   "op": self._op, "analyze": self._analyze,
                   "transcribe": self._transcribe, "loudness": self._loudness, "subtitles": self._subtitles,
                   "scenes": self._scenes, "conform": self._conform, "checksum": self._checksum,
                   "sidecar": self._sidecar, "deliver": self._deliver, "archive": self._archive,
                   "restore": self._restore, "restore_part": self._restore_part, "unarchive": self._unarchive, "ocr": self._ocr,
                   "tams_send": self._tams_send, "tams_import": self._tams_import, "compare": self._compare,
                   "master": self._master, "assemble": self._assemble}.get(kind)
        try:
            if handler is None:
                raise JobFailed(f"travail inconnu : {kind}")
            result = (self._analyses(job_id, kind, params) if params.get("also") else None) or handler(job_id, params)
        except Abandoned:
            with self.session() as db:
                db.execute(update(WorkflowMediaJob).where(WorkflowMediaJob.id == job_id, WorkflowMediaJob.status == "processing",
                                                          WorkflowMediaJob.attempts == attempts)
                           .values(status="cancelled", finished_at=utcnow(), detail="étape annulée"))
                db.commit()
            log.info("travail média de workflow arrêté : job annulé", extra={"event": "workflow_media_cancelled", **ctx})
            return "cancelled"
        except JobFailed as exc:
            self._finish(job_id, "failed", error=str(exc))
            log.warning("travail média de workflow en échec : %s", exc, extra={"event": "workflow_media_failed", **ctx})
            return "failed"
        except Exception as exc:
            from mam.transcoder.ffmpeg import FFmpegError, FFmpegTimeout
            transient = not isinstance(exc, (FFmpegError, FFmpegTimeout, ValueError))
            down = outage.is_outage(exc)                             # service arrêté : attendre son retour, sans abandonner au bout de 3 essais
            if transient and attempts < (MAX_CLAIMS if down else MAX_ATTEMPTS):
                with self.session() as db:
                    db.execute(update(WorkflowMediaJob).where(WorkflowMediaJob.id == job_id,
                                                              WorkflowMediaJob.status == "processing",
                                                              WorkflowMediaJob.attempts == attempts).values(
                        status="pending", retry_at=utcnow() + outage.delay(attempts),
                        detail=outage.WAITING if down else f"nouvel essai automatique ({attempts}/{MAX_ATTEMPTS})",
                        error=f"{type(exc).__name__}: {exc}"[:2000]))
                    db.commit()
                log.warning("travail média de workflow interrompu : nouvel essai", exc_info=True,
                            extra={"event": "workflow_media_retry", **ctx})
                return "retry"
            message = " ".join(str(exc).split())[:600] if isinstance(exc, (FFmpegError, FFmpegTimeout, StorageError, ValueError)) \
                else f"erreur interne : {type(exc).__name__}: {str(exc)[:300]}"
            self._finish(job_id, "failed", error=message)
            log.error("travail média de workflow en échec", exc_info=not isinstance(exc, FFmpegError),
                      extra={"event": "workflow_media_failed", "error": message[:300], **ctx})
            return "failed"
        self._finish(job_id, "done", result=result)
        log.info("travail média de workflow terminé", extra={"event": "workflow_media_done", **ctx})
        return "done"

    def _fetch(self, job_id, key: str, dst: str, lo: float = 0, hi: float = 5, shared: bool = True) -> None:
        """`shared` : copie en lecture seule, gardée pour les briques suivantes (mam.workflows.source_cache)."""
        self._step(job_id, "lecture de la source", lo)
        _CURRENT.source = None
        version = getattr(self.storage, "version", None)
        if shared and self.source_cache is not None and version is not None:
            tag, size = version(key)
            _CURRENT.source = (key, tag)
            self.source_cache.fetch(key, tag, size, dst, lambda f: self._get(job_id, key, f), lambda: self._step(job_id))
        else:
            with open(dst, "wb") as f:
                self._get(job_id, key, f)
        clip = getattr(_CURRENT, "clip", None)
        if clip and is_clip_source(dst):
            from mam.clip_source import prepare
            from mam.indexer.probe import run_ffprobe
            _CURRENT.clip = None                         # recopie de la partie utile : arguments laissés tels quels
            try:
                clip = prepare(dst, clip, lambda args: self._ff(job_id, args), lambda path: (self.probe or run_ffprobe)(path, 120))
            finally:
                _CURRENT.clip = clip
        self._step(job_id, progress=hi)

    def _probe(self, path: str) -> dict:
        from mam.indexer.probe import run_ffprobe
        info = (self.probe or run_ffprobe)(path, 120)
        clip = getattr(_CURRENT, "clip", None)
        if clip and is_clip_source(path) and isinstance(info, dict):
            # Subclip : durée du segment (progression, analyse, contrôle qualité, durée du slate collé…).
            info = {**info, "format": {**(info.get("format") or {}), "duration": f"{clip[1] - clip[0]:.3f}"}}
        return info

    def _transcode(self, job_id, p: dict) -> dict:
        opts = clean_transcode(p["options"])
        ext, mime = output_ext(opts)
        key = p["output_key"]
        nvenc_ok = bool(self.nvenc and self.nvenc.status().available)
        with self.workspace() as work:
            src = os.path.join(work, "source")
            dst = os.path.join(work, f"output.{ext}")
            self._fetch(job_id, p["source_key"], src)
            duration = expected_duration(opts, p.get("duration"))
            source = self._probe_quiet(src) if opts["video_codec"] not in ("none", "copy") else None
            heard = source or (self._probe_quiet(src) if opts["loudness"] != "none" else None)
            title, before, grouped = f"transcodage {CONTAINERS[opts['container']][0]}", p.get("before") or [], []

            def encode(path, info, o, chain=None, lo=5) -> tuple[bool, str]:
                from mam.workflows.grouping import join_encodes
                if path == src:
                    o = self._steady_gain(job_id, o, path, heard, work)
                nvenc = uses_nvenc(o, nvenc_ok)
                mode = self._decode_mode(source if chain else info, o["gpu"])

                def args(nv, gpu=None):
                    made = transcode_args(path, dst, o, nv, self.threads, None if chain else gpu, info)
                    if not chain:
                        return made
                    from mam.transcoder.gpu import with_hwaccel
                    made = join_encodes(chain, made, len(before))
                    return with_hwaccel(made, path) if gpu else made
                # Essais : chaîne entièrement GPU (ou décodage GPU), puis NVENC avec décodage CPU, puis CPU seul.
                attempts = []
                if mode:
                    full = not chain and mode == "full" and nvenc and cuda_filters(o, info) is not None
                    attempts.append(("gpu" if full else "nvdec", args(nvenc, "full" if full else "decode"), True))
                if nvenc:
                    attempts.append(("nvenc", args(True), True))
                attempts.append(("cpu", args(False), False))
                self._step(job_id, title + (" (GPU)" if mode or nvenc else ""), lo)
                return nvenc, self._ff_attempts(job_id, attempts, duration, lo, 90, dst, info)
            if before:
                duration = duration or self._seconds(source)
                (nvenc, used), grouped = self._after(job_id, work, src, source, before, opts, encode)
            else:
                nvenc, used = encode(src, source, opts)
            nvenc = nvenc and used != "cpu"
            if not os.path.isfile(dst) or os.path.getsize(dst) == 0:
                raise JobFailed("FFmpeg n'a produit aucun fichier")
            info = self._probe(dst)
            if not info.get("streams"):
                raise JobFailed("fichier produit illisible")
            size = os.path.getsize(dst)
            self._step(job_id, "enregistrement du fichier produit", 92)
            with open(dst, "rb") as f:
                self._put(job_id, key, f, mime, keep=dst)
        try:
            out_duration = float((info.get("format") or {}).get("duration") or 0) or None
        except ValueError:
            out_duration = None
        return {"file": {"key": key, "size": size, "ext": ext, "mime": mime, "duration": out_duration,
                         "name": p.get("filename") or f"output.{ext}", "label": CONTAINERS[opts["container"]][0]},
                "encoder": "nvenc" if nvenc else "cpu", "decoder": "gpu" if used in ("gpu", "nvdec") else "cpu",
                **({"grouped": grouped} if grouped else {})}

    @staticmethod
    def _seconds(info: dict | None) -> float | None:
        try:
            return float(((info or {}).get("format") or {}).get("duration") or 0) or None
        except (TypeError, ValueError):
            return None

    # Encodages regroupés (mam.workflows.grouping) -------------------------------------------------------------------
    def _after(self, job_id, work: str, src: str, info: dict | None, before: list[dict], enc: dict, encode) -> tuple:
        """Traitements confiés par les briques précédentes (`before`), puis celui de cette brique : `encode(source, infos,
        réglages, chaîne)`. En un seul passage ; si ce passage échoue, l'un après l'autre comme sans regroupement."""
        from mam.transcoder.ffmpeg import FFmpegTimeout
        if not info or not info.get("streams"):
            raise JobFailed("source illisible (aucune piste)")
        labels = [OP_LABELS[b["op"]] for b in before]
        try:
            chain, seen, last = self._chain(job_id, work, src, info, before)
            return encode(src, seen, self._merged(last, enc), chain, 8), labels
        except (JobFailed, FFmpegTimeout):
            raise
        except Exception as exc:
            log.warning("encodages regroupés en échec : refaits l'un après l'autre",
                        extra={"event": "workflow_media_ungrouped", "job_id": str(job_id), "error": " ".join(str(exc).split())[:400]})
        share = 60 // len(before)
        for i, b in enumerate(before):
            o, extra = self._prepared(job_id, work, b, f"seul{i}_")
            dst = os.path.join(work, f"etape{i}.{_op_ext(o)}")
            if o["op"] == "transcode":
                gpu = uses_nvenc(o["enc"], self._gpu_ok())
                attempts = [(n, transcode_args(src, dst, o["enc"], g, self.threads, None, info), g) for n, g in
                            ([("nvenc", True)] if gpu else []) + [("cpu", False)]]
                self._ff_attempts(job_id, attempts, self._seconds(info), 5 + i * share, 5 + (i + 1) * share, dst, info)
            else:
                self._encode_op(job_id, o, src, dst, work, info, extra, 5 + i * share, 5 + (i + 1) * share)
            if i:
                os.remove(src)                           # fichier intermédiaire précédent (jamais la source)
            src, info = dst, self._probe(dst)
        return encode(src, info, enc, None, 65), []

    @staticmethod
    def _merged(first: dict | None, second: dict) -> dict:
        from mam.workflows.grouping import merge_audio
        out = merge_audio(first, second) if first else second
        if out is None:
            raise ValueError("réglages du son incompatibles")
        return out

    def _chain(self, job_id, work: str, src: str, info: dict, before: list[dict]) -> tuple[list[str], dict, dict]:
        """(arguments d'un passage qui fait tous les traitements `before`, infos du fichier qu'il donnerait, réglages de
        sortie). Ces infos (taille, cadence, timecode…) viennent d'un essai d'une seconde, pas d'un calcul."""
        from mam.workflows import grouping
        from mam.workflows import media_ops as ops
        chain, enc = None, None
        for i, b in enumerate(before):
            o, extra = self._prepared(job_id, work, b, f"{i}_")
            o = {**o, "enc": self._merged(enc, o["enc"])}
            peek = os.path.join(work, f"apercu{i}.{_op_ext(o)}")
            args = (transcode_args(src, peek, o["enc"], False, self.threads, None, info) if o["op"] == "transcode"
                    else ops.op_args(o, src, peek, work, info, extra, self.threads))
            chain = grouping.join_encodes(chain, args, i) if chain else args
            self._step(job_id, "préparation de l'encodage regroupé", 6)
            self._ff_attempts(job_id, [("cpu", grouping.preview(chain, peek), False)], None, 6, 7, peek, info)
            seen, seconds = self._probe(peek), ops.op_duration(o, info)
            os.remove(peek)
            info = {**seen, "format": {**(seen.get("format") or {}), "duration": str(seconds or 0)}}
            enc = o["enc"]
        return chain, info, enc

    def _prepared(self, job_id, work: str, p: dict, prefix: str = "") -> tuple[dict, dict]:
        """(réglages nettoyés, textes et logo écrits dans le dossier du travail) d'un traitement."""
        from mam.workflows import media_ops as ops
        try:
            o = ({"op": "transcode", "enc": clean_transcode(p["options"])} if p["op"] == "transcode"
                 else ops.clean_op(p["op"], p["options"]))
        except OptionError as exc:
            raise JobFailed("réglages invalides : " + "; ".join(f"{k} : {v}" for k, v in exc.errors.items())) from None
        extra: dict = {}
        for name in ("text", "lines"):
            if ((p.get("texts") or {}).get(name) or "").strip():
                path = os.path.join(work, f"{prefix}{name}.txt")
                with open(path, "w", encoding="utf-8") as f:
                    f.write(p["texts"][name].replace("\r", ""))
                extra[f"{name}_file"] = path
        if o["op"] == "overlay" and o["logo"]:
            extra["logo"] = os.path.join(work, f"{prefix}logo.{p.get('logo_ext') or 'png'}")
            source = getattr(_CURRENT, "source", None)
            self._fetch(job_id, p["logo_key"], extra["logo"], 5, 6)
            _CURRENT.source = source                     # la source du travail reste la vidéo (mesures de sonie)
        return o, extra

    def _encode_op(self, job_id, o: dict, src: str | None, dst: str, work: str, info: dict, extra: dict, lo=7, hi=92,
                   chain: list[str] | None = None, source: dict | None = None) -> None:
        """Lance un traitement. GPU : décodage NVDEC de la source, encodage NVENC (profil H.264 / H.265 4:2:0), conversion
        HDR → SDR en OpenCL ; repli : le même traitement entièrement sur CPU. `chain` : traitements à faire avant, dans le
        même passage ; `info` décrit alors leur résultat, et `source` le fichier lu."""
        from mam.workflows import media_ops as ops
        from mam.workflows.grouping import join_encodes
        decodes = src is not None and o["op"] in ("convert", "overlay", "slate", "pse", "upscale", "downscale")
        enc = o.get("enc") or {}
        setting = enc.get("gpu", "auto")
        mode = self._decode_mode(source or info, setting) if decodes else None
        nvenc = bool(enc) and o["op"] != "pse" and setting == "auto" and uses_nvenc(enc, self._gpu_ok())
        opencl = (ops.opencl_tonemap(o) and setting == "auto" and bool(self.opencl)
                  and self.opencl.status().available)

        def build(**kw):
            args = ops.op_args(o, src, dst, work, info, extra, self.threads, **kw)
            return join_encodes(chain, args, 99) if chain else args
        try:
            args = build()
        except ValueError as exc:                     # ex. canal son absent de la source (Pistes audio)
            raise JobFailed(str(exc)) from None
        attempts = []
        if mode or nvenc or opencl:
            gargs = build(nvenc=nvenc, opencl=opencl)
            if mode:
                from mam.transcoder.gpu import with_hwaccel
                gargs = with_hwaccel(gargs, src)
            if mode == "full" and nvenc and not chain and (whole := ops.gpu_args(o, src, dst, work, info, extra, self.threads)):
                attempts.append(("gpu-full", whole, True))
            attempts.append(("gpu", gargs, "opencl" if opencl else True))
        self._step(job_id, OP_LABELS[o["op"]] + (" (GPU)" if attempts else ""), lo)
        attempts.append(("cpu", args, False))
        self._ff_attempts(job_id, attempts, ops.op_duration(o, info), lo, hi, dst, info)

    def _qc(self, job_id, p: dict) -> dict:
        opts = clean_qc(p["options"])
        with self.workspace() as work:
            src = os.path.join(work, "source")
            self._fetch(job_id, p["source_key"], src)
            self._step(job_id, "analyse de la structure", 6)
            try:
                info = self._probe(src)
            except Exception as exc:
                info = {"streams": [], "format": {}, "error": str(exc)[:300]}
            streams = info.get("streams") or []
            has_video = any(s.get("codec_type") == "video" for s in streams)
            has_audio = any(s.get("codec_type") == "audio" for s in streams)
            make = lambda engine: qc_args(src, work, opts, has_video, has_audio, self.threads, engine, self._size(info))
            args = make("cpu") if streams and qc_needs_decode(opts) else None
            if args:
                try:
                    duration = float((info.get("format") or {}).get("duration") or 0) or None
                except ValueError:
                    duration = None
                self._step(job_id, "analyse du contenu (noirs, figés, silences, sonie, niveaux)", 8)
                gpu = self._opencl_attempt(make("opencl")) if has_video and opts.get("gamut") else []
                self._ff_attempts(job_id, gpu + self._decode_attempts(args, src, info if has_video else None), duration, 8, 98)
            return evaluate_qc(info, opts, work if args else None)

    def _op(self, job_id, p: dict) -> dict:
        """Traitement FFmpeg d'une brique avancée (rewrap, timecode, conversion, incrustation, slate, PSE)."""
        from mam.workflows import media_ops as ops
        try:
            o = ops.clean_op(p["op"], p["options"])
        except OptionError as exc:
            raise JobFailed("réglages invalides : " + "; ".join(f"{k} : {v}" for k, v in exc.errors.items())) from None
        texts = p.get("texts") or {}
        needs_source = not (o["op"] == "slate" and o["mode"] != "prepend")
        with self.workspace() as work:
            src, info = None, {"streams": [], "format": {}}
            if needs_source:
                src = os.path.join(work, f"source.{p.get('source_ext') or 'bin'}")
                self._fetch(job_id, p["source_key"], src)
                info = self._probe(src)
                if not info.get("streams"):
                    raise JobFailed("source illisible (aucune piste)")
            _, extra = self._prepared(job_id, work, p)
            if o["op"] == "slate":
                extra.setdefault("lines_file", os.path.join(work, "lines.txt"))
                if not os.path.exists(extra["lines_file"]):
                    open(extra["lines_file"], "w").close()
            if o["op"] == "timecode":
                fps = ops.probe_fps(info) or 25
                try:
                    if o["mode"] == "set":
                        tc = texts.get("timecode", "").strip()
                        ops.tc_to_frames(tc, fps)
                    elif o["mode"] == "shift":
                        tc = ops.tc_shift(ops.probe_tc(info), o["shift"], fps, o["negative"])
                    else:
                        tc = ops.probe_tc(info)
                        if not tc:
                            raise JobFailed("la source n'a pas de timecode à reprendre")
                except ValueError as exc:
                    raise JobFailed(str(exc)) from None
                extra["timecode"] = tc
            container, ext, mime = ops.output_of(o, (p.get("source_ext") or "").lower())
            dst = os.path.join(work, f"output.{ext}")
            label, grouped = OP_LABELS[o["op"]], []
            if p.get("before"):
                def encode(path, seen, enc, chain, lo):
                    nonlocal info
                    info = seen
                    if path == src:
                        enc = self._steady_gain(job_id, enc, path, source, work)
                    self._encode_op(job_id, {**o, "enc": enc}, path, dst, work, seen, extra, lo, 92, chain, source)
                source = info
                _, grouped = self._after(job_id, work, src, info, p["before"], o["enc"], encode)
            else:
                if src and o.get("enc"):
                    o = {**o, "enc": self._steady_gain(job_id, o["enc"], src, info, work)}
                self._encode_op(job_id, o, src, dst, work, info, extra)
            if o["op"] == "pse":
                return {"pse": self._pse_result(job_id, o, src, work, info)}
            if not os.path.isfile(dst) or os.path.getsize(dst) == 0:
                raise JobFailed("FFmpeg n'a produit aucun fichier")
            out_info = self._probe(dst) if ext != "png" else {"streams": [{}], "format": {}}
            if not out_info.get("streams"):
                raise JobFailed("fichier produit illisible")
            size = os.path.getsize(dst)
            self._step(job_id, "enregistrement du fichier produit", 94)
            with open(dst, "rb") as f:
                self._put(job_id, p["output_key"], f, mime, keep=dst)
        try:
            out_duration = float((out_info.get("format") or {}).get("duration") or 0) or None
        except ValueError:
            out_duration = None
        result = {"file": {"key": p["output_key"], "size": size, "ext": ext, "mime": mime, "duration": out_duration,
                           "name": p.get("filename") or f"output.{ext}", "label": label}}
        if grouped:
            result["grouped"] = grouped
        if o["op"] == "timecode":
            result["timecode"] = extra["timecode"]
        if o["op"] in ("upscale", "downscale"):
            v = next((s for s in out_info.get("streams") or [] if s.get("codec_type") == "video"), {})
            result.update(width=v.get("width"), height=v.get("height"), resized=ops.scale_size(o, info) is not None)
        return result

    def _analyze(self, job_id, p: dict) -> dict:
        """Propriétés techniques (ffprobe) et, si demandé, sonie EBU R 128 de la 1re piste son."""
        from mam.pad import parse_r128
        from mam.workflows import media_ops as ops
        with self.workspace() as work:
            src = os.path.join(work, "source")
            self._fetch(job_id, p["source_key"], src, 0, 10)
            self._step(job_id, "analyse de la structure", 12)
            info = self._probe(src)
            if not info.get("streams"):
                raise JobFailed("fichier illisible : aucune piste trouvée")
            size = os.path.getsize(src)
            r128 = None
            if p.get("measure") == "loudness" and any(s.get("codec_type") == "audio" for s in info["streams"]):
                try:
                    duration = float((info.get("format") or {}).get("duration") or 0) or None
                except ValueError:
                    duration = None
                r128 = self._known_r128(info, "first")
                if r128 is None:
                    self._step(job_id, "mesure de la sonie (EBU R 128)", 15)
                    self._ff(job_id, ops.analyze_args(src, work, self.threads), duration, 15, 98)
                    try:
                        with open(os.path.join(work, "r128.txt"), encoding="utf-8", errors="replace") as f:
                            r128 = parse_r128(f.read())
                        self._keep_r128(info, "first", r128)
                    except FileNotFoundError:
                        r128 = None
        return {"vars": ops.analyze_vars(info, r128, size)}

    def _transcribe(self, job_id, p: dict) -> dict:
        """Transcription Whisper dans un grand conteneur jetable (sans réseau) ; sous-titres SRT / VTT et texte
        enregistrés comme fichiers de travail du workflow."""
        import json
        from mam.workflows import whisper_job
        if self.script_runner is None:
            raise JobFailed("transcription indisponible : il faut les conteneurs dédiés (FFMPEG_RUNNER=docker)")
        # GPU NVIDIA obligatoire (essai CUDA réel du lanceur) : sur CPU, une transcription occupait un grand
        # conteneur (2 CPU, 3 Go) plusieurs fois plus longtemps et saturait le worker.
        status = self.whisper_gpu.status() if self.whisper_gpu else None
        if status is None or not status.available:
            reason = status.reason if status else "conteneurs dédiés (FFMPEG_RUNNER=docker) et GPU NVIDIA requis"
            raise JobFailed(f"transcription impossible : un GPU NVIDIA détecté est obligatoire ({reason[:300]})")
        with self.workspace() as work:
            src = os.path.join(work, f"input.{p.get('source_ext') or 'bin'}")
            self._fetch(job_id, p["source_key"], src, 0, 8)
            if getattr(_CURRENT, "clip", None):
                # Subclip : son du seul segment (Whisper lit le fichier lui-même) ; sous-titres à partir de 0.
                seg = os.path.join(work, "segment.wav")
                self._step(job_id, "extraction du son du subclip", 8)
                self._ff(job_id, ["-i", src, "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
                                  "-f", "wav", seg], None, 8, 10)
                os.remove(src)
                src = seg
            with open(os.path.join(work, "wrapper.py"), "w", encoding="utf-8") as f:
                f.write(whisper_job.WRAPPER)
            with open(os.path.join(work, "params.json"), "w", encoding="utf-8") as f:
                json.dump({"input": src, "model": p.get("model", "base"), "language": p.get("language", "auto"),
                           "vad": p.get("vad", True), "device": "cuda"}, f)
            os.chmod(work, 0o777)
            timeout = int(p.get("timeout") or 4 * 3600)
            self._step(job_id, f"transcription Whisper ({p.get('model', 'base')}) sur GPU", 10)
            try:
                self._launch(job_id, lambda: self.script_runner(work, timeout, size="large", gpu=True))
            except Exception as exc:
                from mam.transcoder.ffmpeg import FFmpegTimeout
                if isinstance(exc, FFmpegTimeout):
                    raise JobFailed("transcription trop longue : arrêtée (durée maximale)") from None
                if not os.path.exists(os.path.join(work, "result.json")):
                    logtxt = ""
                    try:
                        with open(os.path.join(work, "output.log"), encoding="utf-8", errors="replace") as f:
                            logtxt = f.read()[-600:]
                    except FileNotFoundError:
                        pass
                    if "code 137" in str(exc):                  # conteneur tué par le système
                        raise JobFailed("transcription en échec : mémoire du conteneur épuisée (code 137) ; augmentez "
                                        "FFMPEG_CONTAINER_MEMORY_GPU") from None
                    raise JobFailed(f"transcription en échec : {' '.join(str(exc).split())[:300]} {logtxt}".strip()) from None
            try:
                with open(os.path.join(work, "result.json"), encoding="utf-8") as f:
                    result = json.load(f)
            except (FileNotFoundError, ValueError):
                raise JobFailed("la transcription n'a rendu aucun résultat (mémoire épuisée ?)") from None
            self._step(job_id, "enregistrement des sous-titres", 95)
            files = {}
            for ext, mime in (("srt", "application/x-subrip"), ("vtt", "text/vtt"), ("txt", "text/plain")):
                path = os.path.join(work, f"transcript.{ext}")
                if not os.path.isfile(path):
                    continue
                key = f"{p['output_prefix']}.{ext}"
                with open(path, "rb") as f:
                    self._put(job_id, key, f, mime)
                files[ext] = {"key": key, "size": os.path.getsize(path), "ext": ext, "mime": mime,
                              "name": f"{p.get('filename') or 'transcription'}.{ext}", "label": f"sous-titres {ext.upper()}"}
        result["files"] = files
        return result

    # --- Briques de livraison (mam.workflows.delivery_ops) ---------------------------------------------------------

    def _known_r128(self, info: dict, name: str) -> dict | None:
        """Sonie de la source déjà mesurée (pendant son proxy ou par une autre brique) ; None : à mesurer. Un subclip n'est
        qu'une partie du fichier : toujours mesuré."""
        from mam.workflows.source_cache import loudness_name
        source = getattr(_CURRENT, "source", None)
        if self.source_cache is None or not source or getattr(_CURRENT, "clip", None):
            return None
        return self.source_cache.measure(*source, loudness_name(info, name))

    def _keep_r128(self, info: dict, name: str, r128: dict) -> None:
        from mam.workflows.source_cache import loudness_name
        source = getattr(_CURRENT, "source", None)
        if self.source_cache is not None and source and not getattr(_CURRENT, "clip", None):
            self.source_cache.remember(*source, loudness_name(info, name), r128)

    def _r128(self, job_id, path: str, work: str, info: dict, name: str, lo: float, hi: float) -> dict:
        from mam import pad
        try:
            duration = float((info.get("format") or {}).get("duration") or 0) or None
        except ValueError:
            duration = None
        self._ff(job_id, pad.loudness_args(path, work, info, name), duration, lo, hi)
        try:
            with open(os.path.join(work, f"{name}.txt"), encoding="utf-8", errors="replace") as f:
                return pad.parse_r128(f.read())
        except FileNotFoundError:
            return {}

    def _steady_gain(self, job_id, enc: dict, src: str, info: dict | None, work: str) -> dict:
        """Sonie d'un encodage : quand un gain constant suffit (crêtes sous la limite, plage de sonie de 11 LU au plus), il
        remplace `loudnorm`, qui fait varier le niveau au fil du son et coûte trois fois plus. Même règle que le mode linéaire
        de `loudnorm`. Une seule piste, stéréo à 48 kHz et entière ; sinon, ou au moindre doute, `loudnorm` comme avant."""
        from mam.transcoder.ffmpeg import FFmpegTimeout
        from mam.workflows import delivery_ops as dops
        tracks = [s for s in (info or {}).get("streams") or [] if s.get("codec_type") == "audio"]
        if (enc.get("loudness", "none") == "none" or enc["audio_codec"] in ("none", "copy") or enc["channels"] not in ("keep", "2")
                or enc.get("trim_start") or enc.get("trim_duration") or len(tracks) != 1
                or str(tracks[0].get("channels")) != "2" or str(tracks[0].get("sample_rate")) != "48000"):
            return enc
        try:
            r128 = self._known_r128(info, "main")
            if r128 is None:
                self._step(job_id, "mesure de la sonie (EBU R 128)", 5)
                r128 = self._r128(job_id, src, work, info, "gain", 5, 7)
                self._keep_r128(info, "main", r128)
            plan = dops.loudness_plan(r128, *LOUDNESS_TARGETS[enc["loudness"]], 48000)
        except (JobFailed, FFmpegTimeout):
            raise
        except Exception as exc:
            log.info("sonie non mesurée : normalisation habituelle", extra={"job_id": str(job_id), "error": " ".join(str(exc).split())[:300]})
            return enc
        steady = (plan["method"] == "linear" and r128.get("true_peak") is not None and r128.get("lra") is not None
                  and r128["lra"] <= 11 and abs(plan["gain"]) <= 20)
        return {**enc, "gain_filter": plan["filter"]} if steady else enc

    def _pse_result(self, job_id, o: dict, src: str, work: str, info: dict) -> dict:
        """Résultat de la détection de flashs. Trop près du seuil pour une image réduite : analyse refaite sur l'image
        entière, le verdict est donc toujours celui de l'image entière."""
        from mam.workflows import media_ops as ops

        def read() -> dict:
            try:
                with open(os.path.join(work, "pse.txt"), encoding="utf-8", errors="replace") as f:
                    return ops.parse_pse(f.read(), ops.probe_fps(info) or 25)
            except FileNotFoundError:
                return ops.parse_pse("", 25)
        result = read()
        if ops.pse_reduced(info) and abs(result["worst"] - 1) <= ops.PSE_MARGIN:
            self._step(job_id, "flashs proches du seuil : analyse de l'image entière", 60)
            args = ops.op_args(o, src, "", work, info, {"exact": True}, self.threads)
            self._ff_attempts(job_id, self._decode_attempts(args, src, info), self._seconds(info), 60, 98)
            result = read()
        return result

    def _loudness(self, job_id, p: dict) -> dict:
        """Correction de sonie : mesure du mixage principal, gain (et limiteur si besoin), vérification du résultat."""
        from mam.workflows import delivery_ops as dops
        from mam.workflows import media_ops as ops
        target, peak = float(p["target"]), float(p["true_peak"])
        with self.workspace() as work:
            src = os.path.join(work, f"source.{p.get('source_ext') or 'bin'}")
            self._fetch(job_id, p["source_key"], src)
            info = self._probe(src)
            audio = next((s for s in info.get("streams") or [] if s.get("codec_type") == "audio"), None)
            if audio is None:
                raise JobFailed("aucune piste son à corriger")
            self._step(job_id, "mesure de la sonie (EBU R 128)", 6)
            before = self._known_r128(info, "main")
            if before is None:
                before = self._r128(job_id, src, work, info, "before", 6, 35)
                self._keep_r128(info, "main", before)
            try:
                plan = dops.loudness_plan(before, target, peak, int(audio.get("sample_rate") or 48000))
            except ValueError as exc:
                raise JobFailed(str(exc)) from None
            ext, muxer, mime = dops.loudness_output(p, p.get("source_ext"))
            dst = os.path.join(work, f"output.{ext}")
            self._step(job_id, f"correction ({plan['gain']:+.1f} dB" + (", limiteur de crêtes)" if plan["method"] == "limiter" else ")"), 36)
            try:
                duration = float((info.get("format") or {}).get("duration") or 0) or None
            except ValueError:
                duration = None
            self._ff(job_id, dops.loudness_args(src, dst, info, plan, ext, muxer, ops.probe_tc(info), self.threads), duration, 36, 75)
            if not os.path.isfile(dst) or os.path.getsize(dst) == 0:
                raise JobFailed("FFmpeg n'a produit aucun fichier")
            out_info = self._probe(dst)
            self._step(job_id, "vérification de la sonie corrigée", 76)
            after = self._r128(job_id, dst, work, out_info, "after", 76, 95)
            size = os.path.getsize(dst)
            with open(dst, "rb") as f:
                self._put(job_id, p["output_key"], f, mime, keep=dst)
        r = lambda v: None if v is None else round(v, 1)  # noqa: E731
        i_after = r(after.get("integrated"))
        ok = i_after is not None and abs(i_after - target) <= float(p.get("tolerance", 1)) and \
            (after.get("true_peak") is None or after["true_peak"] <= peak + 0.3)
        return {"file": {"key": p["output_key"], "size": size, "ext": ext, "mime": mime, "duration": duration,
                         "name": p.get("filename") or f"output.{ext}", "label": "sonie corrigée"},
                "loudness": {"ok": ok, "target": target, "true_peak_max": peak, "gain_db": plan["gain"], "method": plan["method"],
                             "loudness_before": r(before.get("integrated")), "true_peak_before": r(before.get("true_peak")),
                             "lra_before": r(before.get("lra")), "loudness_after": i_after,
                             "true_peak_after": r(after.get("true_peak")), "lra_after": r(after.get("lra"))}}

    def _subtitles(self, job_id, p: dict) -> dict:
        """Sous-titres : incrustation (réencodée), piste intégrée (flux copiés) ou conversion de format."""
        from mam.workflows import delivery_ops as dops
        from mam.workflows import media_ops as ops
        from mam.workflows import subtitle_formats as sf
        o = p["options"]
        with self.workspace() as work:
            src, info = None, {"streams": [], "format": {}}
            mode = nvenc = None
            if not p.get("sub_key"):
                src = os.path.join(work, f"source.{p.get('source_ext') or 'bin'}")
                self._fetch(job_id, p["source_key"], src, 0, 6)
                info = self._probe(src)
                sub = self._embedded_subtitles(job_id, src, info, work, o.get("page") or "")
            else:
                sub = os.path.join(work, f"subs.{p['sub_ext']}")
                self._fetch(job_id, p["sub_key"], sub, 0, 2)
                sub = self._readable_subtitles(sub, p["sub_ext"], o.get("sub_start") or "")
            with open(sub, "rb") as f:
                if not dops.has_cues(f.read(4 * 1024 * 1024)):
                    return {"empty": True}                 # aucune réplique (transcription sans parole) : rien à faire
            if o["mode"] != "convert" and src is None:
                src = os.path.join(work, f"source.{p.get('source_ext') or 'bin'}")
                self._fetch(job_id, p["source_key"], src, 2, 8)
                info = self._probe(src)
            if o["mode"] != "convert" and not any(s.get("codec_type") == "video" for s in info.get("streams") or []):
                raise JobFailed("la source n'a pas d'image")
            if o["mode"] == "burn":
                enc = clean_transcode(p["enc"])
                container, ext, mime = enc["container"], CONTAINERS[enc["container"]][1], CONTAINERS[enc["container"]][2]
                has_audio = any(s.get("codec_type") == "audio" for s in info.get("streams") or [])
                aargs = _audio_args(enc) if has_audio and enc["audio_codec"] != "none" else ["-an"]
                dst = os.path.join(work, f"output.{ext}")
                args = dops.subtitles_args(o, src, sub, dst, ext, ops.encode_parts(enc, self.threads), aargs, self.threads)
                args = args[:-1] + ops._mux(container, enc["video_codec"]) + [dst]
                # GPU : décodage NVDEC et encodage NVENC ; rendu des sous-titres (libass) sur CPU.
                mode = self._decode_mode(info, enc["gpu"])
                nvenc = uses_nvenc(enc, self._gpu_ok())
                if mode or nvenc:
                    tail, vcodec = ops.encode_parts(enc, self.threads, nvenc)
                    gargs = dops.subtitles_args(o, src, sub, dst, ext, (tail, vcodec), aargs, self.threads)
                    gargs = gargs[:-1] + ops._mux(container, enc["video_codec"]) + [dst]
                    if mode:
                        from mam.transcoder.gpu import with_hwaccel
                        gargs = with_hwaccel(gargs, src)
                    attempts = [("gpu", gargs, True)]
            else:
                try:
                    ext, mime = dops.subtitle_output(o, p.get("source_ext"))
                except ValueError as exc:
                    raise JobFailed(str(exc)) from None
                dst = os.path.join(work, f"output.{ext}")
                args = dops.subtitles_args(o, src, sub, dst, ext, threads=self.threads)
            try:
                duration = float((info.get("format") or {}).get("duration") or 0) or None
            except ValueError:
                duration = None
            self._step(job_id, dops.SUB_MODES[o["mode"]].split(" (")[0].lower(), 9)
            attempts = (attempts if o["mode"] == "burn" and (mode or nvenc) else []) + [("cpu", args, False)]
            self._ff_attempts(job_id, attempts, duration, 9, 93, dst, info)
            if not os.path.isfile(dst) or os.path.getsize(dst) == 0:
                raise JobFailed("FFmpeg n'a produit aucun fichier")
            if o["mode"] == "convert" and ext in dops.SUB_WRITTEN:
                with open(dst, encoding="utf-8", errors="replace") as f:
                    text = f.read()
                try:
                    data = sf.from_srt(text, ext, start=o.get("tc_start") or "", fps=int(o.get("stl_fps") or 25),
                                       display=o.get("stl_display") or "teletext", language=o.get("language") or "fra",
                                       title=os.path.splitext(p.get("filename") or "")[0])
                except ValueError as exc:
                    raise JobFailed(str(exc)) from None
                with open(dst, "wb") as f:
                    f.write(data)
            size = os.path.getsize(dst)
            with open(dst, "rb") as f:
                self._put(job_id, p["output_key"], f, mime, keep=dst)
        return {"file": {"key": p["output_key"], "size": size, "ext": ext, "mime": mime, "duration": duration,
                         "name": p.get("filename") or f"output.{ext}", "label": "sous-titres"}}

    @staticmethod
    def _readable_subtitles(path: str, ext: str, start: str) -> str:
        """EBU-STL et SCC réécrits en SRT (temps depuis le début du programme) ; les autres sont lus tels quels par FFmpeg."""
        from mam.workflows import subtitle_formats as sf
        with open(path, "rb") as f:
            try:
                cues = sf.to_cues(f.read(16 * 1024 * 1024), ext, start)
            except ValueError as exc:
                raise JobFailed(str(exc)) from None
        if cues is None:
            return path
        out = os.path.join(os.path.dirname(path), "subs_lus.srt")
        with open(out, "w", encoding="utf-8") as f:
            f.write(sf.write_srt(cues))
        return out

    def _embedded_subtitles(self, job_id, src: str, info: dict, work: str, page: str) -> str:
        """Sous-titres contenus dans la vidéo, extraits en SRT."""
        from mam.workflows import delivery_ops as dops
        from mam.workflows import subtitle_formats as sf
        out = os.path.join(work, "subs_video.srt")
        found = dops.embedded_subtitles_args(info, src, out, page)
        if found is None:
            raise JobFailed("la vidéo ne contient pas de sous-titres lisibles (Teletext d'un MPEG-TS, CEA-608, piste texte)")
        args, raw_clock = found
        spoken = next((str((s.get("tags") or {}).get("language") or "") for s in info.get("streams") or []
                       if s.get("codec_name") == "dvb_teletext"), "")
        if "-txt_page" in args and "," in spoken and not page:
            from mam.indexer.probe import teletext_pages
            pages = teletext_pages(src)
            if len({n for _, n in pages}) != 1:                    # une seule page de sous-titres : prise sans la demander
                listed = ", ".join(f"{lang} {n}".strip() for lang, n in pages) or spoken.replace(",", ", ")
                raise JobFailed(f"plusieurs sous-titres Teletext dans cette vidéo ({listed}) : indiquez la page")
        self._step(job_id, "extraction des sous-titres", 7)
        self._ff(job_id, args, self._seconds(info), 7, 9)
        with open(out, encoding="utf-8", errors="replace") as f:
            cues = sf.parse_srt(f.read())
        for c, after in zip(cues, [*cues[1:], None]):      # Teletext : dernière page jamais effacée, durée sans fin
            if c.end - c.start > 60:
                c.end = min(c.start + 8, after.start if after and after.start > c.start else c.start + 8)
        if raw_clock:                                      # filtre « movie » : heures du fichier, subclip non appliqué
            clip = getattr(_CURRENT, "clip", None)
            begin = float((info.get("format") or {}).get("start_time") or 0) + (clip[0] if clip else 0)
            length = clip[1] - clip[0] if clip else float("inf")
            cues = [sf.Cue(max(0.0, c.start - begin), min(length, c.end - begin), c.lines) for c in cues
                    if c.end > begin and c.start - begin < length]
        with open(out, "w", encoding="utf-8") as f:
            f.write(sf.write_srt(cues))
        return out

    # Analyses regroupées (mam.workflows.grouping) -------------------------------------------------------------------
    def _analyses(self, job_id, kind: str, p: dict) -> dict | None:
        """Analyse de cette brique et de celles qui suivront sur le même fichier (`also`), en un seul décodage :
        résultat de la première, avec ceux des autres dans « also » ({brique: résultat}). None : à faire seule."""
        from mam.transcoder.ffmpeg import FFmpegTimeout
        from mam.transcoder.gpu import video_stream
        from mam.workflows.grouping import join_analyses
        try:
            with self.workspace() as work:
                src = os.path.join(work, f"source.{p.get('source_ext') or 'bin'}")
                self._fetch(job_id, p["source_key"], src)
                info = self._probe(src)
                v = video_stream(info) or {}
                if not v or int(v.get("width") or 0) * int(v.get("height") or 0) > 1920 * 1200:   # mémoire d'un conteneur
                    return None
                parts, on_gpu, finish = [], [], {}
                for i, (node, k, q) in enumerate([(None, kind, p)] + [(a["node"], a["kind"], a["params"]) for a in p["also"]]):
                    sub = os.path.join(work, f"analyse{i}")
                    os.makedirs(sub)
                    made = self._analysis(job_id, k, q, src, sub, info)
                    if made and join_analyses([*parts, made[0]]):
                        parts.append(made[0])
                        finish[node] = made[1]
                        gamut = k == "qc" and clean_qc(q["options"]).get("gamut")
                        on_gpu.append(self._analysis(job_id, k, q, src, sub, info, "opencl")[0] if gamut else made[0])
                    elif node is None:
                        return None
                if len(parts) < 2:
                    return None
                self._step(job_id, f"{len(parts)} analyses en un seul passage", 8)
                gpu = self._opencl_attempt(join_analyses(on_gpu)) if on_gpu != parts else []
                self._ff_attempts(job_id, gpu + self._decode_attempts(join_analyses(parts), src, info), self._seconds(info), 8, 98)
                results = {node: done() for node, done in finish.items()}
                return {**results.pop(None), "also": results}
        except (JobFailed, FFmpegTimeout):
            raise
        except Exception as exc:
            log.warning("analyses regroupées en échec : refaites séparément",
                        extra={"event": "workflow_media_ungrouped", "job_id": str(job_id), "error": " ".join(str(exc).split())[:400]})
            return None

    def _analysis(self, job_id, kind: str, p: dict, src: str, work: str, info: dict, engine: str = "cpu"):
        """(arguments FFmpeg, lecture du résultat) d'une analyse : les mêmes que la brique seule ; None : rien à décoder."""
        from mam.pad import parse_r128
        from mam.workflows import delivery_ops as dops
        from mam.workflows import media_ops as ops
        audio = any(s.get("codec_type") == "audio" for s in info["streams"])

        def text(name: str) -> str:
            try:
                with open(os.path.join(work, name), encoding="utf-8", errors="replace") as f:
                    return f.read()
            except FileNotFoundError:
                return ""
        if kind == "op" and p.get("op") == "pse":
            o = ops.clean_op("pse", p["options"])
            return (ops.op_args(o, src, "", work, info, {}, self.threads),
                    lambda: {"pse": self._pse_result(job_id, o, src, work, info)})
        if kind == "qc":
            opts = clean_qc(p["options"])
            args = qc_args(src, work, opts, True, audio, self.threads, engine, self._size(info)) if qc_needs_decode(opts) else None
            return (args, lambda: evaluate_qc(info, opts, work)) if args else None
        if kind == "scenes":
            return (dops.scenes_args(src, work, float(p.get("threshold", 0.4)), self.threads),
                    lambda: {"scenes": dops.parse_scenes(text("scenes.txt"))})
        if kind == "analyze" and p.get("measure") == "loudness" and audio:
            size = os.path.getsize(src)
            return (ops.analyze_args(src, work, self.threads),
                    lambda: {"vars": ops.analyze_vars(info, parse_r128(t) if (t := text("r128.txt")) else None, size)})
        return None

    def _scenes(self, job_id, p: dict) -> dict:
        from mam.workflows import delivery_ops as dops
        with self.workspace() as work:
            src = os.path.join(work, f"source.{p.get('source_ext') or 'bin'}")
            self._fetch(job_id, p["source_key"], src)
            info = self._probe(src)
            if not any(s.get("codec_type") == "video" for s in info.get("streams") or []):
                return {"scenes": []}
            try:
                duration = float((info.get("format") or {}).get("duration") or 0) or None
            except ValueError:
                duration = None
            self._step(job_id, "détection des changements de plan", 8)
            args = dops.scenes_args(src, work, float(p.get("threshold", 0.4)), self.threads)
            attempts = self._decode_attempts(args, src, info)
            halves = 2 if (h := (self._size(info) or (0, 0))[1]) >= 720 else 1 if h >= 480 else 0      # petite image : rien à gagner
            if halves and self._decode_mode(info) == "full":
                from mam.transcoder.gpu import with_hwaccel
                attempts.insert(0, ("gpu-full", with_hwaccel(dops.scenes_args(src, work, float(p.get("threshold", 0.4)), self.threads,
                                                                              halves), src, True), True))
            self._ff_attempts(job_id, attempts, duration, 8, 98)
            try:
                with open(os.path.join(work, "scenes.txt"), encoding="utf-8", errors="replace") as f:
                    return {"scenes": dops.parse_scenes(f.read())}
            except FileNotFoundError:
                return {"scenes": []}

    def _compare(self, job_id, p: dict) -> dict:
        """Fichier comparé à une référence : structure, puis image (SSIM, PSNR) ou égalité exacte des flux décodés."""
        from mam.workflows import compare_ops as cmp
        o = p["options"]
        with self.workspace() as work:
            ref = os.path.join(work, f"source.{p.get('source_ext') or 'bin'}")       # « source » : coupée au subclip
            other = os.path.join(work, f"compare.{p.get('other_ext') or 'bin'}")
            self._fetch(job_id, p["source_key"], ref, 0, 5)
            self._fetch(job_id, p["other_key"], other, 5, 10)
            infos = [self._probe(x) for x in (ref, other)]
            a, b = (cmp.describe(i) for i in infos)
            if not infos[0].get("streams") or not infos[1].get("streams"):
                raise JobFailed("un des deux fichiers est illisible : aucune piste trouvée")
            measured = hashes = None
            if o["mode"] == "visual" and a["video"] and b["video"] and abs(a["fps"] - b["fps"]) < 0.02:
                self._step(job_id, "comparaison des images", 12)
                self._ff(job_id, cmp.visual_args(ref, other, work, a, self.threads, b), a["duration"] or None, 12, 98)
                text = []
                for name in ("ssim.txt", "psnr.txt"):
                    with open(os.path.join(work, name), encoding="utf-8", errors="replace") as f:
                        text.append(f.read())
                measured = cmp.measures(*text, a["fps"])
            elif o["mode"] == "exact":
                found = []
                for i, (path, info) in enumerate(((ref, a), (other, b))):
                    self._step(job_id, "empreinte de l'image et du son décodés", 12 + 43 * i)
                    dst = os.path.join(work, f"empreinte{i}.txt")
                    self._ff(job_id, cmp.hash_args(path, dst, info, self.threads), info["duration"] or None, 12 + 43 * i, 55 + 43 * i)
                    with open(dst, encoding="utf-8") as f:
                        found.append(f.read())
                hashes = tuple(found)
            return {"report": cmp.evaluate(a, b, o, measured, hashes), "measures": measured or {}}

    def _master(self, job_id, p: dict) -> dict:
        from mam.workflows import master_run
        return master_run.master(self, job_id, p)

    def _assemble(self, job_id, p: dict) -> dict:
        from mam.workflows import master_run
        return master_run.assemble(self, job_id, p)

    def _conform(self, job_id, p: dict) -> dict:
        """Conformité de livraison : MediaConch (lecture de la structure par MediaInfo, aucun décodage)."""
        import shutil
        import subprocess
        from mam.workflows import delivery_ops as dops
        exe = shutil.which("mediaconch")
        if exe is None:
            raise JobFailed("MediaConch absent de l'image du transcoder (image mam-media à reconstruire)")
        with self.workspace() as work:
            src = os.path.join(work, f"source.{p.get('source_ext') or 'bin'}")
            self._fetch(job_id, p["source_key"], src, 0, 60)
            policy = os.path.join(work, "policy.xml")
            with open(policy, "w", encoding="utf-8") as f:
                f.write(dops.policy_xml(p.get("name") or "Theia", p["rules"]))
            self._step(job_id, "contrôle MediaConch", 65)
            try:
                # Base SQLite de MediaConch propre à ce contrôle (dans le dossier de travail, supprimée avec lui) : la
                # base commune (/tmp/MediaConch) donnait « database is locked » avec plusieurs contrôles en parallèle.
                env = {**os.environ, "HOME": work, "XDG_DATA_HOME": os.path.join(work, ".local", "share")}
                out = subprocess.run([exe, "-mc", "-fj", "-pv", "1", "-p", policy, src], capture_output=True, text=True,
                                     timeout=900, env=env)
            except subprocess.TimeoutExpired:
                raise JobFailed("MediaConch : contrôle trop long (15 min)") from None
            try:
                return {"conform": dops.parse_mediaconch(out.stdout)}
            except (ValueError, KeyError, IndexError):
                raise JobFailed(f"MediaConch : rapport illisible ({(out.stderr or out.stdout)[:300]})") from None

    def _checksum(self, job_id, p: dict) -> dict:
        """Empreinte d'un fichier (stockage objet ou stockage SMB/NFS), calculée à la lecture, sans copie locale."""
        from mam.workflows import delivery_ops as dops
        h = dops.new_hasher(p["algo"])
        total = p.get("size") or 0
        last = [0.0]

        class _Hash:
            n = 0

            def write(_self, data) -> int:
                h.update(data)
                _self.n += len(data)
                if total and self.clock() - last[0] >= PROGRESS_SECONDS:
                    last[0] = self.clock()
                    self._step(job_id, progress=98 * _self.n / total)
                return len(data)
        w = _Hash()
        self._step(job_id, f"calcul {dops.HASH_ALGOS[p['algo']].split(' ')[0]}", 0)
        self._get(job_id, p["source_key"], w)
        return {"checksum": {"algo": p["algo"], "hash": h.hexdigest(), "size": w.n}}

    def _sidecar(self, job_id, p: dict) -> dict:
        """Fichier compagnon : premier candidat présent, lu entier (5 Mo au plus)."""
        from mam.storage import ObjectNotFound
        from mam.workflows.delivery_ops import SIDECAR_MAX

        class _Limited(io.BytesIO):
            def write(_self, data) -> int:
                if _self.tell() + len(data) > SIDECAR_MAX:
                    raise JobFailed("fichier compagnon trop gros (5 Mo au plus)")
                return super().write(data)
        for key in p["candidates"]:
            buf = _Limited()
            try:
                self._get(job_id, key, buf)
            except (ObjectNotFound, FileNotFoundError):
                continue
            return {"found": True, "key": key, "text": buf.getvalue().decode("utf-8-sig", errors="replace")}
        return {"found": False}

    def _copy(self, job_id, p: dict) -> dict:
        """Copies [{src, dst}] vers le stockage objet : côté serveur si la source y est, sinon lue sur le montage."""
        from mam.storages.files import parse_key
        pairs = p.get("pairs") or []
        copied = 0
        for i, pair in enumerate(pairs):
            src, dst = pair["src"], pair["dst"]
            self._step(job_id, f"copie {i + 1}/{len(pairs)}", 100 * i / max(1, len(pairs)))
            if parse_key(src) is None:
                s3 = getattr(self.storage, "s3", self.storage)
                s3.copy(src, dst, self._beat(job_id))
            else:
                obj = self.storage.open(src)
                try:
                    self._put(job_id, dst, _Reader(self._chunks(job_id, obj.chunks)), pair.get("mime") or "application/octet-stream")
                finally:
                    obj.close()
            copied += 1
        return {"copied": copied}

    def _deposit(self, job_id, p: dict) -> dict:
        """Dépôt d'un ou plusieurs fichiers (`files` : liste de {source_key, size, filename}, ex. sidecar et rapport
        d'un Send to) ; résultat du premier, et `files` : résultats de tous. Tous les noms sont vérifiés avant la
        première écriture : un nom déjà pris n'en laisse pas la moitié sur le stockage."""
        if p.get("package"):
            from mam.workflows import master_run
            return master_run.deposit(self, job_id, p)
        items = [{**p, **f} for f in p["files"]] if p.get("files") else [p]
        for item in items:
            name, sid, base, directory = self._deposit_dir(item)
            self._check_deposit(job_id, item, name, sid, base, directory)
        results = [self._deposit_one(job_id, item) for item in items]
        return {**results[0], "files": results} if p.get("files") else results[0]

    def _deposit_dir(self, p: dict) -> tuple[str, uuid.UUID, str, str]:
        """(nom du stockage, identifiant, racine du montage, dossier de dépôt) ; refus si le stockage n'accepte plus
        d'écriture."""
        from mam.models import Storage
        from mam.storages.files import is_mounted, mount_dir
        with self.session() as db:
            storage = db.get(Storage, uuid.UUID(p["storage_id"]))
            if storage is None or not storage.enabled or storage.read_only:
                raise JobFailed("stockage de destination supprimé, désactivé ou en lecture seule")
            name, sid = storage.name, storage.id
        if not is_mounted(self.mount_root, sid, self.require_mount):
            raise RuntimeError(f"stockage « {name} » non monté")          # passager : nouvel essai
        base = os.path.realpath(mount_dir(self.mount_root, sid))
        directory = os.path.realpath(os.path.join(base, p.get("subdir") or ""))
        if os.path.commonpath([base, directory]) != base:
            raise JobFailed("sous-dossier hors du stockage")
        return name, sid, base, directory

    def _check_deposit(self, job_id, p: dict, name: str, sid, base: str, directory: str) -> bool:
        """Nom déjà pris : refus selon la règle choisie. Renvoie vrai si ce travail a déjà écrit ce fichier annexe
        (reprise après une coupure)."""
        final = os.path.join(directory, p["filename"])
        if not os.path.exists(final):
            return False
        policy = p.get("conflict", "fail")
        if p.get("companion") or p.get("not_media"):
            from mam.models import Asset, StorageCompanionFile
            rel = os.path.relpath(final, base)
            with self.session() as db:
                if db.scalar(select(StorageCompanionFile.id).where(
                        StorageCompanionFile.storage_id == sid, StorageCompanionFile.path == rel,
                        StorageCompanionFile.job_id == job_id)) and os.path.getsize(final) == (p.get("size") or -1):
                    return True
                # Partage SMB : « Film.MXF » et « film.mxf » sont le même fichier.
                media_there = db.scalar(select(Asset.id).where(Asset.storage_id == sid,
                                                               func.lower(Asset.location_path) == func.lower(rel)).limit(1))
            if media_there is not None and policy == "overwrite" and p.get("companion"):
                raise JobFailed(f"« {p['filename']} » est un média de Theia sur « {name} » : jamais remplacé par un fichier "
                                "annexe ; choisissez un autre nom ou « Renommer »")
        if policy == "fail":
            raise JobFailed(f"« {p['filename']} » existe déjà sur « {name} »")
        return False

    def _register_companion(self, job_id, sid, rel: str, attached: bool = True) -> None:
        """Fichier noté AVANT son écriture : un scan qui passe à cet instant ne l'indexe pas. `attached` : fichier annexe,
        supprimé avec le média ; sinon (« Déposer » sur un stockage choisi) livraison gardée quand le média est supprimé."""
        from mam.models import StorageCompanionFile, WorkflowMediaJob
        with self.session() as db:
            job = db.get(WorkflowMediaJob, job_id)
            row = db.scalar(select(StorageCompanionFile).where(StorageCompanionFile.storage_id == sid,
                                                               StorageCompanionFile.path == rel))
            if row is None:
                row = StorageCompanionFile(storage_id=sid, path=rel)
                db.add(row)
            row.job_id, row.written_at = job_id, datetime.now(timezone.utc)
            row.asset_id, row.size, row.mtime = job.asset_id if job and attached else None, None, None
            db.commit()

    def _companion_written(self, sid, rel: str, size: int, mtime: float) -> None:
        from mam.models import StorageCompanionFile
        with self.session() as db:
            db.execute(update(StorageCompanionFile).where(StorageCompanionFile.storage_id == sid, StorageCompanionFile.path == rel)
                       .values(size=size, mtime=mtime))
            db.commit()

    def _deposit_one(self, job_id, p: dict) -> dict:
        """Dépôt d'un fichier sur un stockage SMB/NFS en écriture : fichier caché temporaire, taille vérifiée, puis
        renommage atomique vers le nom final (jamais de fichier partiel sous le nom final)."""
        name, sid, base, directory = self._deposit_dir(p)
        os.makedirs(directory, exist_ok=True)
        filename = p["filename"]
        final = os.path.join(directory, filename)
        if self._check_deposit(job_id, p, name, sid, base, directory):
            return {"storage": name, "path": os.path.relpath(final, base), "size": os.path.getsize(final),
                    "mtime": os.path.getmtime(final)}
        if os.path.exists(final) and p.get("conflict") == "rename":
            from mam.send import suggest_name
            filename = suggest_name(directory, filename)
            final = os.path.join(directory, filename)
        tmp = os.path.join(directory, f"{DEPOSIT_TMP}{job_id}.tmp")
        done = [0]
        total = p.get("size") or 0
        last = [0.0]

        def written(n: int) -> None:
            done[0] = n
            if total and self.clock() - last[0] >= PROGRESS_SECONDS:
                last[0] = self.clock()
                self._step(job_id, progress=95 * n / total)
        try:
            self._step(job_id, f"copie vers « {name} »", 0)
            with open(tmp, "wb") as fh:
                self._get(job_id, p["source_key"], _Counter(fh, written))
                fh.flush()
                os.fsync(fh.fileno())
            size = os.path.getsize(tmp)
            if total and size != total:
                raise JobFailed(f"copie incomplète ({size} octets sur {total})")
            if p.get("companion") or p.get("not_media"):
                self._register_companion(job_id, sid, os.path.relpath(final, base), bool(p.get("companion")))
            os.replace(tmp, final)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    log.warning("fichier temporaire de dépôt non supprimé", extra={"event": "workflow_deposit_tmp_left"})
        rel, mtime = os.path.relpath(final, base), os.path.getmtime(final)
        if p.get("companion") or p.get("not_media"):
            self._companion_written(sid, rel, size, mtime)
        return {"storage": name, "path": rel, "size": size, "mtime": mtime}

    def _deliver(self, job_id, p: dict) -> dict:
        """Envoi d'un fichier vers une destination distante (SFTP, FTPS, FTP, S3) : lu en flux depuis le stockage,
        envoyé sous un nom temporaire puis renommé. Réseau coupé : nouvel essai automatique ; refus (identifiants, clé
        du serveur, nom déjà pris) : échec avec la raison."""
        from mam.workflows import transfer
        with self.session() as db:
            target = transfer.get_target(db, p["target_id"])
        if target is None:
            raise JobFailed("destination supprimée (Paramètres → Destinations)")
        total = p.get("size") or 0
        last = [0.0]

        def sent(n: int) -> None:
            if total and self.clock() - last[0] >= PROGRESS_SECONDS:
                last[0] = self.clock()
                self._step(job_id, progress=min(99, 100 * n / total))
        self._step(job_id, f"connexion à « {target['name']} »", 0)
        try:
            with transfer.connect(target) as remote:
                path = transfer.remote_path(target, p["path"])
                if p.get("package"):
                    from mam.workflows import master_run
                    return master_run.deliver(self, job_id, p, remote, path, target)
                self._step(job_id, f"envoi vers « {target['name']} »", 1)
                obj = self.storage.open(p["source_key"])
                try:
                    r = remote.put(_Reader(self._chunks(job_id, obj.chunks)), path, p.get("size"), p.get("conflict", "fail"), sent)
                finally:
                    obj.close()
        except transfer.TransferError as exc:
            raise JobFailed(str(exc)) from None
        except ConnectionError as exc:
            raise RuntimeError(str(exc)) from None            # passager : nouvel essai automatique
        return {"target": target["name"], "path": r["path"], "size": r["size"]}

    def _archive(self, job_id, p: dict) -> dict:
        """Archivage vers une destination distante : comme « Livrer », avec la classe de stockage S3 dans le résultat."""
        from mam.workflows import transfer
        r = self._deliver(job_id, p)
        with self.session() as db:
            t = transfer.get_target(db, p["target_id"]) or {}
        return {**r, "storage_class": t.get("storage_class") or None}

    def _restore(self, job_id, p: dict) -> dict:
        """Original rapatrié dans le stockage objet (`dest_key`) depuis une destination distante ou un stockage SMB/NFS ;
        taille vérifiée. La copie archivée est supprimée à part, une fois l'asset enregistré (_unarchive). S3 froid : {cold: True}."""
        from mam.workflows import transfer
        total = p.get("size") or 0
        last = [0.0]
        beat = self._beat(job_id)

        def got(n: int) -> None:
            beat()
            if total and self.clock() - last[0] >= PROGRESS_SECONDS:
                last[0] = self.clock()
                self._step(job_id, progress=min(90, 90 * n / total))
        with self.workspace() as work:
            local = os.path.join(work, "original")
            if p.get("target_id"):
                with self.session() as db:
                    target = transfer.get_target(db, p["target_id"])
                if target is None:
                    raise JobFailed("destination de l'archive supprimée (Paramètres → Destinations)")
                self._step(job_id, f"lecture de l'archive « {target['name']} »", 0)
                try:
                    with transfer.connect(target) as remote, open(local, "wb") as fh:
                        remote.get(p["path"], fh, got)
                except transfer.ColdObject as exc:
                    return {"cold": True, "message": str(exc)}
                except transfer.TransferError as exc:
                    raise JobFailed(str(exc)) from None
                except ConnectionError as exc:
                    raise RuntimeError(str(exc)) from None
            else:
                self._step(job_id, "lecture de l'archive (stockage)", 0)
                self._fetch(job_id, p["source_key"], local, 0, 90, shared=False)
            size = os.path.getsize(local)
            if total and size != total:
                raise JobFailed(f"archive incomplète ({size} octets sur {total})")
            self._step(job_id, "enregistrement de l'original", 92)
            with open(local, "rb") as fh:
                self._put(job_id, p["dest_key"], fh, p.get("mime") or "application/octet-stream")
        return {"size": size}

    def _restore_part(self, job_id, p: dict) -> dict:
        """Extrait [start, end] (secondes) d'un original, archivé à distance (`target_id`, `path`) ou lisible (`source_key`), recopié
        sans réencodage. Archive : seuls l'index et les octets utiles sont lus (mam.partial_restore)."""
        from mam import partial_restore as pr
        from mam.workflows import transfer
        a, b = float(p["start"]), float(p["end"])
        ext = (p.get("ext") or "mov").lower()
        with self.workspace() as work:
            local, piece = os.path.join(work, f"original.{ext}"), os.path.join(work, f"morceau.{ext}")
            if not p.get("target_id"):
                self._fetch(job_id, p["source_key"], local, 0, 60, shared=False)
                size = read = os.path.getsize(local)
                src, start, end, why = local, a, b, None
                with open(local, "rb") as fh:
                    kind = pr.kind_of(fh.read(1024))
            else:
                with self.session() as db:
                    target = transfer.get_target(db, p["target_id"])
                if target is None:
                    raise JobFailed("destination de l'archive supprimée (Paramètres → Destinations)")
                self._step(job_id, f"lecture de l'index sur « {target['name']} »", 0)
                try:
                    with transfer.connect(target) as remote:
                        src, start, end, size, read, kind, why = self._part(job_id, p, remote, local, piece, a, b)
                except transfer.ColdObject as exc:
                    return {"cold": True, "message": str(exc)}
                except transfer.TransferError as exc:
                    raise JobFailed(str(exc)) from None
            info = self._probe(src) or {}
            if not any(s.get("codec_type") in ("video", "audio") for s in info.get("streams") or []):
                raise JobFailed("original illisible : aucune piste image ou son")
            if kind in ("ts", "ps"):
                from mam.clip_source import prepare
                start, end = prepare(src, [start, end], lambda args: self._ff(job_id, args), self._probe)
            out, name = self._cut(job_id, work, src, info, start, end, a, kind)
            made = self._probe(out)
            got = self._seconds(made) or 0
            if got < (end - start) - 0.5:
                raise JobFailed(f"extrait incomplet : {got:.1f} s sur {end - start:.1f} s (l'extrait dépasse-t-il la fin du média ?)")
            size_out = os.path.getsize(out)
            self._step(job_id, "enregistrement de l'extrait", 95)
            key = f"{os.path.splitext(p['output_key'])[0]}.{name}"
            mime = {"mov": "video/quicktime", "mp4": "video/mp4", "mxf": "application/mxf", "mkv": "video/x-matroska", "ts": "video/mp2t"}[name]
            with open(out, "rb") as fh:
                self._put(job_id, key, fh, mime, keep=out)
        return {"file": {"key": key, "size": size_out, "ext": name, "mime": mime, "duration": got, "label": "extrait",
                         "name": f"{os.path.splitext(p.get('filename') or 'extrait')[0]}.{name}"},
                "read": read, "total": size, **({"whole": why} if why else {})}

    def _part(self, job_id, p: dict, remote, local: str, piece: str, a: float, b: float) -> tuple:
        """(fichier, début et fin de l'extrait dans ce fichier, taille de l'original, octets lus, format, raison d'une lecture entière)."""
        from mam import partial_restore as pr
        beat = self._beat(job_id)
        size = remote.size(p["path"])
        if p.get("size") and size != p["size"]:
            raise JobFailed(f"archive différente de l'original archivé ({size} octets au lieu de {p['size']})")

        class Writer:
            def __init__(self, fh):
                self.fh = fh

            def write(self, data):
                beat()
                return self.fh.write(data)
        kind = None
        with pr.Sparse(local, size, lambda at, n, fh: remote.get_range(p["path"], at, n, Writer(fh))) as src:
            try:
                kind = pr.kind_of(src.bytes(0, 1024))
                self._step(job_id, "lecture de l'extrait dans l'archive", 10)
                if kind == "mov":
                    pr.mov_ranges(src, a, b)
                    return local, a, b, size, src.read, kind, None
                if kind == "mxf":                        # pas de liste de montage en MXF : l'extrait commence à l'image clé
                    return local, pr.mxf_ranges(src, a, b), b, size, src.read, kind, None
                if kind in ("ts", "ps"):
                    return (*self._stream_part(src, piece, float(p.get("duration") or 0), a, b), size, src.read, kind, None)
                raise pr.Whole("format sans index connu")
            except pr.Whole as exc:
                why = str(exc)
            except (IndexError, ValueError, struct.error) as exc:
                why = f"index illisible ({type(exc).__name__})"
            self._step(job_id, f"lecture du fichier entier : {why}", 15)
            log.info("restauration partielle impossible, fichier entier lu : %s", why, extra={"event": "partial_restore_whole", "path": p["path"]})
            step = 64 * 1024 * 1024
            for at in range(0, size, step):
                src.need([(at, at + step)])
                self._step(job_id, progress=15 + 55 * min(1, (at + step) / max(1, size)))
            return local, a, b, size, src.read, kind, why

    def _stream_part(self, src, piece: str, duration: float, a: float, b: float) -> tuple[str, float, float]:
        from mam import partial_restore as pr

        def span(x: int, y: int) -> tuple[float, float] | None:
            src.need([(x, y)])
            with open(piece, "wb") as out:
                src.file.seek(x)
                left = y - x
                while left and (data := src.file.read(min(left, 4 * 1024 * 1024))):
                    out.write(data)
                    left -= len(data)
            f = (self._probe(piece) or {}).get("format") or {}
            try:
                return float(f["start_time"]), float(f["start_time"]) + float(f["duration"])
            except (KeyError, TypeError, ValueError):
                return None
        head = span(0, min(src.size, 4 * 1024 * 1024))
        if head is None:
            raise pr.Whole("début du flux illisible")
        origin, last = head[0], [0.0]

        def probe(x: int, y: int):
            got = span(x, y)
            if got is None or got[0] < origin:           # horodatages remis à zéro au milieu
                return None
            last[0] = got[0] - origin
            return got[0] - origin, got[1] - origin
        pr.stream_piece(src.size, duration, a, b, probe)
        return piece, a - last[0], b - last[0]

    def _cut(self, job_id, work: str, src: str, info: dict, start: float, end: float, wanted: float, kind: str | None) -> tuple[str, str]:
        """Recopie sans réencodage, dans le format d'origine si possible, sinon MOV puis Matroska. Timecode de l'extrait gardé."""
        from mam.transcoder.ffmpeg import FFmpegError
        from mam.workflows.media_ops import frames_to_tc, probe_fps, probe_tc, tc_to_frames
        tc, fps, args = probe_tc(info), probe_fps(info), []
        begin = start if kind not in ("ts", "ps") else wanted
        if tc and fps:
            args = ["-timecode", frames_to_tc(tc_to_frames(tc, fps) + round(begin * fps), fps)]
        first = os.path.splitext(src)[1].lstrip(".")
        names = [n for n in dict.fromkeys((first if first in ("mov", "mp4", "mxf") else "ts" if kind == "ts" else "mov", "mov", "mkv"))]
        muxers = {"mov": "mov", "mp4": "mp4", "mxf": "mxf", "mkv": "matroska", "ts": "mpegts"}
        for name in names:
            dst = os.path.join(work, f"extrait.{name}")
            try:
                self._ff(job_id, ["-ss", f"{start:.3f}", "-i", src, "-t", f"{end - start:.3f}", "-map", "0:v?", "-map", "0:a?", "-c", "copy",
                                  *(args if name != "ts" else []), "-f", muxers[name], dst], end - start, 75, 94)
                if os.path.getsize(dst):
                    return dst, name
            except FFmpegError as exc:
                error = exc
                log.info("extrait impossible en %s : format suivant", name, extra={"error": str(exc)[:200]})
        raise JobFailed(f"extrait impossible à recopier : {error}")

    def _unarchive(self, job_id, p: dict) -> dict:
        """Copie archivée supprimée APRÈS le retour de l'original, enregistré en base (« Restaurer » sans garder la
        copie). Un échec n'est pas grave : la copie reste, l'étape réussit."""
        from mam.workflows import transfer
        try:
            if p.get("target_id"):
                with self.session() as db:
                    target = transfer.get_target(db, p["target_id"])
                if target is None:
                    raise JobFailed("destination supprimée")
                with transfer.connect(target) as remote:
                    remote.delete(p["path"])
                return {"removed": True}
            return {"removed": bool(self._purge(job_id, p)["removed"])}
        except Exception as exc:
            log.warning("copie archivée non supprimée après restauration : %s", exc,
                        extra={"event": "workflow_archive_left", "path": p.get("path")})
            return {"removed": False}

    def _tams_send(self, job_id, p: dict) -> dict:
        from mam.workflows.tams import run_send
        return run_send(self, job_id, p)

    def _tams_import(self, job_id, p: dict) -> dict:
        from mam.workflows.tams import run_import
        return run_import(self, job_id, p)

    def _ocr(self, job_id, p: dict) -> dict:
        """Texte à l'image : images extraites par FFmpeg (conteneur de job), lues une à une par Tesseract (CPU, un fil)."""
        from mam.workflows import ocr
        with self.workspace() as work:
            src = os.path.join(work, f"source.{p.get('source_ext') or 'bin'}")
            self._fetch(job_id, p["source_key"], src)
            info = self._probe(src)
            if not any(s.get("codec_type") == "video" for s in info.get("streams") or []):
                return {"segments": [], "frames": 0}
            asked = p.get("interval", 2)
            try:
                duration = float((info.get("format") or {}).get("duration") or 0) or None
            except ValueError:
                duration = None
            if p.get("mode") == "interval":             # média long : images espacées pour le lire jusqu'au bout
                p = {**p, "interval": ocr.fit_interval(float(asked), duration)}
            os.makedirs(os.path.join(work, "frames"), exist_ok=True)
            self._step(job_id, "extraction des images", 6)
            self._ff(job_id, ocr.ocr_args(src, work, p, self.threads), duration, 6, 30)
            try:
                with open(os.path.join(work, "frames.txt"), encoding="utf-8", errors="replace") as f:
                    times = ocr.frame_times(f.read())
            except FileNotFoundError:
                times = []
            frames = sorted(x for x in os.listdir(os.path.join(work, "frames")) if x.endswith(".png"))
            if p.get("mode") == "interval":              # fps=1/N : une image à 0, N, 2N… (aucune métadonnée à lire)
                times = [round(i * float(p.get("interval", 2)), 3) for i in range(len(frames))]
            else:
                times = (times + [times[-1] if times else 0.0] * len(frames))[:len(frames)]
            texts: list[str] = []
            last = 0.0
            for i, name in enumerate(frames):
                if self.clock() - last >= PROGRESS_SECONDS:
                    last = self.clock()
                    self._step(job_id, f"lecture des textes ({i + 1}/{len(frames)})", 30 + 68 * i / max(1, len(frames)))
                try:
                    texts.append(ocr.parse_tsv(ocr.run_tesseract(os.path.join(work, "frames", name), p.get("languages", "fra+eng")),
                                               float(p.get("min_conf", 60))))
                except FileNotFoundError as exc:
                    raise JobFailed(str(exc)) from None
                except (subprocess.TimeoutExpired, RuntimeError) as exc:
                    log.warning("image illisible par Tesseract : %s", exc, extra={"event": "workflow_ocr_frame_failed"})
                    texts.append("")
            step = float(p.get("interval", 2)) if p.get("mode") == "interval" else 1.0
            out = {"segments": ocr.merge(times, texts, step), "frames": len(frames)}
            if p.get("mode") == "interval":
                if p["interval"] != float(asked):
                    out["interval"] = p["interval"]
            elif len(frames) >= ocr.MAX_FRAMES:
                out["truncated_at"] = times[-1] if times else None
            return out

    def _stat(self, job_id, p: dict) -> dict:
        """Présence d'un fichier sur un stockage monté (brique « Attendre un événement ») : taille et date, sans lire."""
        from mam.models import Storage
        from mam.storages.files import is_mounted, mount_dir
        with self.session() as db:
            storage = db.get(Storage, uuid.UUID(p["storage_id"]))
            if storage is None or not storage.enabled:
                raise JobFailed("stockage surveillé supprimé ou désactivé")
            name = storage.name
        if not is_mounted(self.mount_root, storage.id, self.require_mount):
            raise RuntimeError(f"stockage « {name} » non monté")          # passager : nouvel essai
        base = os.path.realpath(mount_dir(self.mount_root, storage.id))
        path = os.path.realpath(os.path.join(base, p.get("subdir") or "", p["filename"]))
        if os.path.commonpath([base, path]) != base:
            raise JobFailed("chemin hors du stockage")
        try:
            st = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return {"exists": False, "storage": name}
        import stat as stat_mod
        if not stat_mod.S_ISREG(st.st_mode):
            return {"exists": False, "storage": name}
        return {"exists": True, "storage": name, "size": st.st_size, "mtime": st.st_mtime}

    def _purge(self, job_id, p: dict) -> dict:
        """Suppression d'un fichier original sur un stockage SMB/NFS en écriture (brique « Supprimer », choix
        « l'asset et ses fichiers »). Chemin vérifié dans le montage ; un fichier déjà absent n'est pas une erreur."""
        from mam.models import Storage
        from mam.storage import ObjectNotFound
        from mam.storages.files import resolve
        with self.session() as db:
            storage = db.get(Storage, uuid.UUID(p["storage_id"]))
            if storage is None:
                raise JobFailed("stockage supprimé")
            if storage.read_only:
                raise JobFailed(f"« {storage.name} » est en lecture seule : fichier non supprimé")
            name = storage.name
        try:
            path = resolve(self.mount_root, storage.id, p["path"], self.require_mount)
        except ObjectNotFound:
            raise JobFailed("chemin invalide") from None
        self._step(job_id, f"suppression sur « {name} »", 10)
        try:
            os.remove(path)
        except FileNotFoundError:
            return {"storage": name, "path": p["path"], "removed": False, "message": "fichier déjà absent"}
        except PermissionError as exc:
            raise JobFailed(f"suppression refusée par « {name} » (droits du partage) : {exc.strerror}") from None
        return {"storage": name, "path": p["path"], "removed": True}

    def _purge_files(self, job_id, p: dict) -> dict:
        """Média supprimé : fichiers que Theia avait écrits à côté de l'original. Un fichier modifié depuis, devenu un
        média, ou sur un stockage passé en lecture seule est gardé ; un partage injoignable : nouvel essai."""
        from mam.models import Asset, Storage, StorageCompanionFile
        from mam.storages.files import resolve
        removed, kept, offline = [], [], None
        for f in p.get("files") or []:
            sid = uuid.UUID(f["storage_id"])
            with self.session() as db:
                storage = db.get(Storage, sid)
                row = db.get(StorageCompanionFile, uuid.UUID(f["id"]))
                is_asset = db.scalar(select(Asset.id).where(Asset.storage_id == sid, Asset.location_path == f["path"]).limit(1))
                if storage is None or row is None:            # stockage supprimé, ou déjà fait (reprise)
                    continue
                name, read_only = storage.name, storage.read_only
            label = f"{name} › {f['path']}"
            try:
                if is_asset is not None or read_only:
                    kept.append(label)
                    continue
                path = resolve(self.mount_root, sid, f["path"], self.require_mount)
                st = os.stat(path)
                if f.get("size") is None or st.st_size != f["size"] or abs(st.st_mtime - (f.get("mtime") or 0)) > 2:
                    kept.append(label)                         # corrigé à la main depuis : jamais supprimé
                    continue
                os.remove(path)
                removed.append(label)
            except FileNotFoundError:
                pass
            except PermissionError:
                kept.append(label)
                continue
            except Exception as exc:
                offline = exc
                continue
            with self.session() as db:
                db.execute(delete(StorageCompanionFile).where(StorageCompanionFile.id == uuid.UUID(f["id"])))
                db.commit()
        if offline is not None:
            raise RuntimeError(f"stockage injoignable : {offline}") from offline
        if kept:
            log.warning("média supprimé : %d fichier(s) gardé(s) à côté de l'original", len(kept),
                        extra={"event": "companion_files_kept", "files": kept[:50], "title": p.get("title"),
                               "action": "fichiers modifiés depuis leur écriture, ou stockage en lecture seule : les supprimer à la main si besoin"})
        return {"removed": removed, "kept": kept}


    def _script(self, job_id, p: dict) -> dict:
        """Script Python d'un administrateur : dossier du job (script, contexte, fichier éventuel) exécuté par
        `script_runner` dans un conteneur jetable ; résultat lu dans result.json, journal dans output.log."""
        import json
        if self.script_runner is None:
            raise JobFailed("scripts indisponibles : il faut les conteneurs dédiés (FFMPEG_RUNNER=docker) pour les isoler")
        with self.workspace() as work:
            context = dict(p.get("context") or {})
            if p.get("source_key"):
                path = os.path.join(work, f"input.{p.get('source_ext') or 'bin'}")
                self._fetch(job_id, p["source_key"], path, 0, 20, shared=False)
                context["file"] = path
            for name, content in (("wrapper.py", SCRIPT_WRAPPER), ("script.py", p["code"]),
                                  ("context.json", json.dumps(context, default=str))):
                with open(os.path.join(work, name), "w", encoding="utf-8") as f:
                    f.write(content)
            os.chmod(work, 0o777)                 # écrit par l'utilisateur du conteneur (result.json, output.log)
            network = p.get("network") or "none"
            options = {}
            if network in ("hosts", "free"):
                from mam.script_proxy import job_credentials
                # Signé pour le dossier de travail : c'est l'identifiant que le lanceur connaît et compare.
                options = {"network": "egress", "proxy_auth": job_credentials(os.path.basename(work), network)}
            self._step(job_id, "exécution du script" + (" (réseau par le proxy journalisé)" if options else
                                                         " (conteneur sans réseau)"), 25)
            timed_out = False
            try:
                self._launch(job_id, lambda: self.script_runner(work, int(p.get("timeout") or 60), **options))
            except Exception as exc:
                from mam.transcoder.ffmpeg import FFmpegTimeout
                if isinstance(exc, FFmpegTimeout):
                    timed_out = True
                elif not os.path.exists(os.path.join(work, "result.json")):
                    raise JobFailed(f"script non exécuté : {' '.join(str(exc).split())[:400]}") from None
            logtxt = ""
            try:
                with open(os.path.join(work, "output.log"), encoding="utf-8", errors="replace") as f:
                    logtxt = f.read(64 * 1024)
            except FileNotFoundError:
                pass
            if timed_out:
                raise JobFailed(f"durée maximale dépassée ({p.get('timeout')} s) : script arrêté. Journal : {logtxt[-500:]}")
            try:
                with open(os.path.join(work, "result.json"), encoding="utf-8") as f:
                    result = json.load(f)
            except (FileNotFoundError, ValueError):
                raise JobFailed(f"le script n'a rendu aucun résultat (mémoire épuisée ?). Journal : {logtxt[-500:]}") from None
        result["log"] = logtxt[-4000:]
        if p.get("network") in ("hosts", "free"):
            from mam.script_proxy import job_calls
            result["calls"] = job_calls(os.path.basename(work))
        if not isinstance(result.get("result"), dict):
            result["result"] = {}
        try:
            if len(json.dumps(result["result"], default=str)) > 256 * 1024:
                raise JobFailed("résultat du script trop volumineux (256 Ko au plus)")
        except TypeError:
            raise JobFailed("résultat du script non sérialisable") from None
        return result


def local_script_runner(work: str, timeout: int, **_options) -> None:
    """Tests seulement : exécution locale (aucune isolation). Jamais utilisée par le service en production."""
    import subprocess
    from mam.transcoder.ffmpeg import FFmpegTimeout
    try:
        subprocess.run(["python3", "-I", "-B", os.path.join(work, "wrapper.py")], cwd=work, timeout=timeout,
                       capture_output=True, check=False)
    except subprocess.TimeoutExpired as exc:
        raise FFmpegTimeout("délai dépassé") from exc


class _Reader:
    """Objet lu en flux (StoredObject) présenté comme un fichier pour upload_fileobj."""

    def __init__(self, chunks):
        self.it = iter(chunks)
        self.buf = b""

    def read(self, n: int = -1) -> bytes:
        # Morceaux assemblés une seule fois : « buf += morceau » recopiait tout à chaque morceau (3 Mo/s pour des parties
        # de 64 Mo vers S3).
        parts, size = [self.buf], len(self.buf)
        while n < 0 or size < n:
            try:
                chunk = next(self.it)
            except StopIteration:
                break
            parts.append(chunk)
            size += len(chunk)
        data = b"".join(parts)
        if n < 0:
            self.buf = b""
            return data
        self.buf = data[n:]
        return data[:n]


class _Alive:
    """Fichier dont chaque lecture ou écriture donne un signe de vie ; le reste (seek, tell…) est délégué."""

    def __init__(self, fh, beat):
        self._fh, self._beat = fh, beat

    def __getattr__(self, name):
        return getattr(self._fh, name)

    def read(self, *args) -> bytes:
        self._beat()
        return self._fh.read(*args)

    def write(self, data) -> int:
        self._beat()
        return self._fh.write(data)


class _Counter:
    def __init__(self, fh, on_written):
        self.fh, self.on_written, self.n = fh, on_written, 0

    def write(self, data) -> int:
        n = self.fh.write(data)
        self.n += len(data)
        self.on_written(self.n)
        return n
