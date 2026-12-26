"""Traitements média des briques avancées, exécutés par le service transcoder (worker FFmpeg, jamais le manager).

- Analyse : propriétés techniques (ffprobe) et mesure de la sonie (EBU R 128), en variables.
- Rewrap : changement de conteneur sans réencodage (flux copiés).
- Timecode : imposer ou recaler le timecode de départ (flux copiés).
- Conversion : cadence (25 ↔ 29,97…) et couleur (HDR → SDR, BT.601 ↔ BT.709), réencodée.
- Agrandir / Réduire : taille de l'image (filtre CPU de haute qualité), proportions gardées, réencodée.
- Incrustation : logo, texte (variables) et BITC (timecode incrusté), réencodée.
- Slate / mire : barres + 1 kHz, carton d'identification, noir ; seul, ou collé devant le média.
- PSE : flashs lumineux (filtre libre `photosensitivity`) ; résultat INDICATIF, non certifié Harding / ITU-R BT.1702.

Les arguments FFmpeg ne viennent que de listes fermées, de nombres et de fichiers du dossier du job (textes écrits
dans des fichiers, jamais insérés dans le graphe de filtres).
"""
from __future__ import annotations

import math
import os
import re

from mam.encode_profiles import VALUES, is_own, usable_as_output
from mam.logos import FROM_ASSET
from mam.workflows import media
from mam.workflows.media import (CONTAINERS, FPS_EXPR, PROFILES, OptionError, _audio_args, _choice, _float, _int,
                                 _video_args, clean_transcode)

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
FONT_MONO = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"
TC_RE = re.compile(r"^(\d{2}):([0-5]\d):([0-5]\d)[:;.](\d{2})$")
HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}

# Format de sortie des traitements réencodés : profils du transcodeur qui ont une image.
OUTPUT_PROFILES = {k: lbl for k, (lbl, v) in PROFILES.items()
                   if k != "custom" and not CONTAINERS[v.get("container", "mp4")][4]}
REWRAP_CONTAINERS = {"mov": "QuickTime (MOV)", "mxf": "MXF OP1a", "mp4": "MP4", "mkv": "Matroska (MKV)", "ts": "MPEG-TS"}
TC_MODES = {"set": "Imposer un timecode", "shift": "Décaler le timecode actuel", "source": "Reprendre celui de la source"}
TC_CONTAINERS = {"same": "Même conteneur que la source", **REWRAP_CONTAINERS}
CONVERT_FPS = {"keep": "Conserver", "23.976": "23,976", "24": "24", "25": "25", "29.97": "29,97", "30": "30",
               "50": "50", "59.94": "59,94", "60": "60"}
FPS_METHODS = {"drop": "Images dupliquées / supprimées (net)", "blend": "Fondu entre images (fluide)",
               "motion": "Interpolation de mouvement (lent)"}
COLOR_CONVERSIONS = {"none": "Aucune", "hdr_sdr": "HDR (PQ / HLG) → SDR BT.709", "bt601_709": "BT.601 → BT.709",
                     "bt709_601": "BT.709 → BT.601"}
TONEMAPS = {"hable": "Hable (naturel)", "mobius": "Möbius (préserve les couleurs)", "reinhard": "Reinhard (doux)"}
POSITIONS = {"tl": "En haut à gauche", "tr": "En haut à droite", "bl": "En bas à gauche", "br": "En bas à droite",
             "tc": "En haut au centre", "bc": "En bas au centre", "center": "Au centre"}
SLATE_SIZES = {"1080": (1920, 1080), "720": (1280, 720), "2160": (3840, 2160), "576": (1024, 576)}
SLATE_LABELS = {"1080": "1920 × 1080", "720": "1280 × 720", "2160": "3840 × 2160", "576": "1024 × 576 (SD 16:9)"}
SLATE_FPS = {"25": "25", "50": "50", "29.97": "29,97", "59.94": "59,94", "23.976": "23,976", "24": "24", "30": "30"}
SLATE_MODES = {"alone": "Seul (fichier slate)", "prepend": "Collé devant le média", "image": "Image fixe du carton (PNG)"}
PSE_SENSITIVITY = {"1": "Normale", "0.7": "Stricte", "1.5": "Tolérante"}
AUDIOMAP_CONTAINERS = {"same": "Même conteneur que la source", "mov": "QuickTime (MOV)", "mxf": "MXF OP1a",
                       "mp4": "MP4", "mkv": "Matroska (MKV)", "wav": "WAV (son seul, une piste)"}
AUDIOMAP_CODECS = {"pcm": "PCM 24 bits 48 kHz (non compressé)", "aac": "AAC 256 kbit/s"}
AUDIOMAP_VIDEO = {"copy": "Gardée telle quelle (copiée)", "none": "Retirée (son seul)"}
AUDIOMAP_MAX_TRACKS = 32
UPSCALE_SIZES = {"2160": "4K UHD (3840 × 2160)", "1440": "QHD (2560 × 1440)", "1080": "Full HD (1920 × 1080)", "720": "HD (1280 × 720)"}
DOWNSCALE_SIZES = {"1440": "QHD (2560 × 1440)", "1080": "Full HD (1920 × 1080)", "720": "HD (1280 × 720)",
                   "576": "SD (1024 × 576)", "480": "854 × 480", "360": "640 × 360"}
SCALE_FILTERS = {"lanczos": "Lanczos (le plus net)", "spline": "Spline (net, contours plus doux)", "bicubic": "Bicubique (doux)"}
SHARPEN = {"none": "Aucune", "light": "Légère", "medium": "Moyenne"}
SHARPEN_FILTERS = {"light": "unsharp=5:5:0.4:5:5:0", "medium": "unsharp=5:5:0.8:5:5:0"}
# Formats des briques Agrandir / Réduire : débit élevé, taille et son gardés (aucune normalisation de sonie cachée).
SCALE_OUTPUTS = {
    "h264": ("H.264 haute qualité (MP4, AAC)", {"container": "mp4", "video_codec": "h264", "crf": 16, "preset": "medium",
                                              "audio_codec": "aac", "audio_bitrate": 320}),
    "h265": ("H.265 haute qualité (MP4, AAC)", {"container": "mp4", "video_codec": "h265", "crf": 18, "preset": "medium",
                                              "audio_codec": "aac", "audio_bitrate": 320}),
    "h265_10": ("H.265 10 bits (MP4, AAC), lent", {"container": "mp4", "video_codec": "h265", "crf": 18, "preset": "medium",
                                                  "pix_fmt": "yuv420p10le", "audio_codec": "aac", "audio_bitrate": 320}),
    "av1": ("AV1 haute qualité (MP4, AAC), lent", {"container": "mp4", "video_codec": "av1", "crf": 23,
                                                 "audio_codec": "aac", "audio_bitrate": 320}),
    "av1_10": ("AV1 10 bits haute qualité (MP4, AAC), lent", {"container": "mp4", "video_codec": "av1", "crf": 23,
                                                            "pix_fmt": "yuv420p10le", "audio_codec": "aac", "audio_bitrate": 320}),
    **{k: PROFILES[k] for k in ("prores_hq", "prores_422", "dnxhr_hq_mxf", "ffv1_archive")},
}
AUDIOMAP_LAYOUTS = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}


def tc_to_frames(tc: str, fps: float) -> int:
    m = TC_RE.match(tc.strip())
    if not m:
        raise ValueError(f"timecode invalide « {tc} » (attendu HH:MM:SS:II)")
    h, mi, s, f = map(int, m.groups())
    base = round(fps)
    if f >= base:
        raise ValueError(f"image {f} impossible à {fps:g} images/s")
    total = ((h * 60 + mi) * 60 + s) * base + f
    if m.group(0)[8] == ";" or abs(fps - 29.97) < 0.01 or abs(fps - 59.94) < 0.01:       # drop frame
        drop = 2 if base == 30 else 4
        minutes = h * 60 + mi
        total -= drop * (minutes - minutes // 10)
    return total


def frames_to_tc(frames: int, fps: float) -> str:
    base = round(fps)
    drop_frame = abs(fps - 29.97) < 0.01 or abs(fps - 59.94) < 0.01
    frames %= base * 86400
    if drop_frame:
        drop = 2 if base == 30 else 4
        per10 = base * 600 - drop * 9
        d, m = divmod(frames, per10)
        frames += drop * 9 * d + (drop * ((m - drop) // (base * 60 - drop)) if m > drop else 0)
    f = frames % base
    s = frames // base
    sep = ";" if drop_frame else ":"
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}{sep}{f:02d}"


def _profile_opts(params: dict, e: dict, key: str = "output", default: str = "h264_web") -> dict:
    own = params.get(VALUES) if is_own(params.get(key)) else None              # profil de Paramètres → Profils d'encodage
    prof = params[key] if own else _choice(params, key, default, OUTPUT_PROFILES, e)
    try:
        if own and not usable_as_output(own):
            raise OptionError({key: "ce profil ne peut pas servir de format de sortie (image non réencodée ou son copié)"})
        return clean_transcode({**(own or PROFILES[prof][1]), "profile": prof})
    except OptionError as exc:
        e.update(exc.errors)
        return clean_transcode(PROFILES[default][1])


def encode_parts(opts: dict, threads: int, nvenc: bool = False) -> tuple[list[str], list[str]]:
    """(filtres vidéo du profil, arguments d'encodage vidéo) : les filtres se placent en fin de graphe. `nvenc` :
    encodage NVENC (GPU NVIDIA vérifié, profil H.264 / H.265 4:2:0 : media.uses_nvenc)."""
    args = _video_args(opts, nvenc, threads)
    if args[:1] == ["-vf"]:
        return args[1].split(","), args[2:]
    return [], args


def _mux(opts_container: str, ext_codec: str | None = None) -> list[str]:
    muxer = CONTAINERS[opts_container][3]
    mux = ["-movflags", "+faststart"] if muxer in ("mp4", "mov") else []
    if ext_codec == "h265" and muxer in ("mp4", "mov"):
        mux += ["-tag:v", "hvc1"]
    return [*mux, "-f", muxer]


def probe_tc(info: dict) -> str | None:
    tags = (info.get("format") or {}).get("tags") or {}
    for src in [tags, *[(s.get("tags") or {}) for s in info.get("streams") or []]]:
        for k, v in src.items():
            if k.lower() == "timecode" and TC_RE.match(str(v)):
                return str(v)
    return None


def probe_fps(info: dict) -> float:
    v = next((s for s in info.get("streams") or [] if s.get("codec_type") == "video"), None)
    return media._rate(v.get("avg_frame_rate") or v.get("r_frame_rate")) if v else 0.0


# --- Nettoyage des options (validation à l'enregistrement, revérifiées sur le worker) --------------------------------

def clean_op(op: str, params: dict) -> dict:
    e: dict[str, str] = {}
    src = _choice(params, "source", "original", media.SOURCES, e)
    o: dict = {"op": op, "source": src}
    if op == "rewrap":
        o["container"] = _choice(params, "container", "mov", REWRAP_CONTAINERS, e)
        o["subtitles"] = bool(params.get("subtitles", False))
    elif op == "timecode":
        o["mode"] = _choice(params, "mode", "set", TC_MODES, e)
        o["container"] = _choice(params, "container", "same", TC_CONTAINERS, e)
        o["timecode"] = str(params.get("timecode") or "10:00:00:00").strip()[:200]
        o["shift"] = str(params.get("shift") or "00:00:00:00").strip()[:20]
        o["negative"] = bool(params.get("negative", False))
        if o["mode"] == "shift" and not TC_RE.match(o["shift"]):
            e["shift"] = "décalage attendu HH:MM:SS:II"
        if o["mode"] == "set" and "{" not in o["timecode"] and not TC_RE.match(o["timecode"]):
            e["timecode"] = "timecode attendu HH:MM:SS:II (ou une variable)"
    elif op == "convert":
        o["fps"] = _choice(params, "fps", "keep", CONVERT_FPS, e)
        o["fps_method"] = _choice(params, "fps_method", "drop", FPS_METHODS, e)
        o["color"] = _choice(params, "color", "none", COLOR_CONVERSIONS, e)
        o["tonemap"] = _choice(params, "tonemap", "hable", TONEMAPS, e)
        o["peak"] = _int(params, "peak", 100, 48, 1000, e)
        if o["fps"] == "keep" and o["color"] == "none":
            e["fps"] = "choisissez une cadence ou une conversion de couleur"
        o["enc"] = _profile_opts(params, e)
    elif op in ("upscale", "downscale"):
        sizes = UPSCALE_SIZES if op == "upscale" else DOWNSCALE_SIZES
        o["size"] = _choice(params, "size", "1080" if op == "upscale" else "720", sizes, e)
        o["filter"] = _choice(params, "filter", "lanczos", SCALE_FILTERS, e)
        o["sharpen"] = _choice(params, "sharpen", "none", SHARPEN, e) if op == "upscale" else "none"
        out = _choice(params, "output", "h264", SCALE_OUTPUTS, e)
        o["enc"] = clean_transcode(SCALE_OUTPUTS[out][1])
    elif op == "overlay":
        o["logo"] = bool(params.get("logo"))
        o["logo_asset"] = str(params.get("logo_asset") or "").strip()[:64]
        o["logo_id"] = str(params.get("logo_id") or "").strip()[:32] or (FROM_ASSET if o["logo_asset"] else "")   # avant « Logos » : ID seul
        o["logo_position"] = _choice(params, "logo_position", "tr", POSITIONS, e)
        o["logo_width"] = _int(params, "logo_width", 12, 2, 100, e)
        o["logo_opacity"] = _int(params, "logo_opacity", 80, 5, 100, e)
        o["text"] = str(params.get("text") or "")[:500]
        o["text_position"] = _choice(params, "text_position", "bc", POSITIONS, e)
        o["text_size"] = _int(params, "text_size", 4, 1, 20, e)
        o["bitc"] = bool(params.get("bitc"))
        o["bitc_position"] = _choice(params, "bitc_position", "tc", POSITIONS, e)
        o["bitc_start"] = str(params.get("bitc_start") or "").strip()[:20]
        o["margin"] = _int(params, "margin", 3, 0, 20, e)
        o["box"] = bool(params.get("box", True))
        if o["bitc_start"] and not TC_RE.match(o["bitc_start"]):
            e["bitc_start"] = "timecode attendu HH:MM:SS:II (vide : celui de la source)"
        if o["logo"] and not o["logo_id"]:
            e["logo_id"] = "choisissez un logo (Paramètres → Logos)"
        if o["logo"] and o["logo_id"] == FROM_ASSET and not o["logo_asset"]:
            e["logo_asset"] = "indiquez l'ID du média image du logo (ex. A1B2C3)"
        if not (o["logo"] or o["text"].strip() or o["bitc"]):
            e["text"] = "choisissez au moins un logo, un texte ou le timecode incrusté"
        o["enc"] = _profile_opts(params, e)
    elif op == "slate":
        o["mode"] = _choice(params, "mode", "alone", SLATE_MODES, e)
        o["size"] = _choice(params, "size", "1080", SLATE_LABELS, e)
        o["fps"] = _choice(params, "fps", "25", SLATE_FPS, e)
        o["bars"] = _float(params, "bars", 30, 0, 600, e)
        o["tone"] = bool(params.get("tone", True))
        o["slate"] = _float(params, "slate", 10, 0, 600, e)
        o["black"] = _float(params, "black", 2, 0, 60, e)
        o["lines"] = str(params.get("lines") or "")[:2000]
        if o["mode"] != "image" and not (o["bars"] or o["slate"] or o["black"]):
            e["bars"] = "durée totale nulle : indiquez une durée de mire, de carton ou de noir"
        o["enc"] = _profile_opts(params, e, default="prores_hq")
    elif op == "audiomap":
        o["layout"] = str(params.get("layout") or "").strip()[:2000]
        o["split"] = bool(params.get("split", False))
        o["video"] = _choice(params, "video", "copy", AUDIOMAP_VIDEO, e)
        o["container"] = _choice(params, "container", "same", AUDIOMAP_CONTAINERS, e)
        o["audio_codec"] = _choice(params, "audio_codec", "pcm", AUDIOMAP_CODECS, e)
        try:
            tracks = parse_audio_layout(o["layout"])
        except ValueError as exc:
            e["layout"] = str(exc)
        else:
            outputs = sum(len(t) if (o["split"] and t != ["stereo"]) else 1 for t in tracks)
            wav = o["container"] == "wav" or (o["container"] == "same" and o["video"] == "none")
            if wav and outputs > 1:
                e["layout"] = "WAV : une seule piste (une ligne, sans « une piste par canal »)"
        if o["container"] == "mp4" and o["audio_codec"] == "pcm":
            e["audio_codec"] = "MP4 : son AAC seulement"
    elif op == "pse":
        o["sensitivity"] = _choice(params, "sensitivity", "1", PSE_SENSITIVITY, e)
        o["window"] = _int(params, "window", 30, 4, 240, e)
    else:
        e["op"] = "traitement inconnu"
    if e:
        raise OptionError(e)
    return o


def parse_audio_layout(text: str) -> list[list]:
    """Pistes de sortie, une ligne par piste : canaux source numérotés à partir de 1 (toutes les pistes son de la
    source à la suite), séparés par « + » ; « stereo » : mixage stéréo de tous les canaux ; « silence » : piste mono
    muette. Ex. « 1+2 », « 3 », « stereo ». Lève ValueError (message lisible)."""
    tracks: list[list] = []
    for n, raw in enumerate((text or "").replace(",", "+").splitlines(), 1):
        line = raw.strip().lower().replace(" ", "")
        if not line or line.startswith("#"):
            continue
        if line in ("stereo", "stéréo", "mix"):
            tracks.append(["stereo"])
            continue
        if line in ("silence", "muet"):
            tracks.append(["silence"])
            continue
        parts = line.split("+")
        if not all(p.isdigit() and 1 <= int(p) <= 64 for p in parts):
            raise ValueError(f"ligne {n} « {raw.strip()[:30]} » : canaux attendus (ex. 1+2), « stereo » ou « silence »")
        if len(parts) > 8:
            raise ValueError(f"ligne {n} : 8 canaux au plus par piste")
        tracks.append([int(p) for p in parts])
    if not tracks:
        raise ValueError("indiquez au moins une piste de sortie (ex. 1+2)")
    if len(tracks) > AUDIOMAP_MAX_TRACKS:
        raise ValueError(f"{AUDIOMAP_MAX_TRACKS} pistes de sortie au plus")
    return tracks


def audio_channels(info: dict) -> list[int]:
    """Nombre de canaux de chaque piste son de la source, dans l'ordre."""
    return [int(s.get("channels") or 1) for s in info.get("streams") or [] if s.get("codec_type") == "audio"]


def _stereo_mix(total: int) -> str:
    if total == 1:
        return "c0=c0|c1=c0"
    if total == 6:                                   # 5.1 (FL FR FC LFE BL BR) : LFE écarté
        return "c0<c0+0.707*c2+0.707*c4|c1<c1+0.707*c2+0.707*c5"
    left = "+".join(f"c{i}" for i in range(0, total, 2))
    right = "+".join(f"c{i}" for i in range(1, total, 2))
    return f"c0<{left}|c1<{right}"


def audiomap_filter(tracks: list[list], channels: list[int], split: bool) -> tuple[str, int]:
    """(filter_complex, nombre de pistes produites [o0]…[oN-1]). Lève ValueError si un canal n'existe pas."""
    total = sum(channels)
    if not total:
        raise ValueError("la source n'a aucune piste son")
    outs: list[str] = []
    for t in tracks:
        if t == ["stereo"]:
            outs.append(f"pan=stereo|{_stereo_mix(total)}")
        elif t == ["silence"]:
            outs.append("pan=mono|c0=0*c0")
        else:
            if bad := [c for c in t if c > total]:
                raise ValueError(f"canal {bad[0]} absent : la source a {total} canal(aux) son")
            if split:
                outs += [f"pan=mono|c0=c{c - 1}" for c in t]
            else:
                layout = AUDIOMAP_LAYOUTS.get(len(t), f"{len(t)}c")
                outs.append(f"pan={layout}|" + "|".join(f"c{i}=c{c - 1}" for i, c in enumerate(t)))
    n = len(channels)
    # Pistes réunies telles quelles (amerge : un rééchantillonnage avant empêche FFmpeg de choisir les formats),
    # disposition explicite « Nc » (5 canaux, 3 canaux… n'ont pas de nom) ; 48 kHz à la sortie (-ar).
    chain = ["".join(f"[0:a:{k}]" for k in range(n)) + (f"amerge=inputs={n}," if n > 1 else "")
             + f"aformat=channel_layouts={total}c[all]"]
    chain.append("[all]" + (f"asplit={len(outs)}" + "".join(f"[s{i}]" for i in range(len(outs))) if len(outs) > 1 else "anull[s0]"))
    chain += [f"[s{i}]{f}[o{i}]" for i, f in enumerate(outs)]
    return ";".join(chain), len(outs)


def scale_size(o: dict, info: dict) -> tuple[int, int] | None:
    """Taille produite par Agrandir / Réduire : la plus grande qui tient dans le cadre choisi (tourné pour une image
    verticale), proportions affichées gardées (pixels non carrés compris). None : la source est déjà assez grande
    (Agrandir) ou assez petite (Réduire), sa taille est gardée."""
    v = next((s for s in info.get("streams") or [] if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")), None) or {}
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    if not w or not h:
        raise ValueError("la source n'a pas d'image")
    num, _, den = str(v.get("sample_aspect_ratio") or "1:1").partition(":")
    sar = int(num) / int(den) if num.isdigit() and den.isdigit() and int(num) and int(den) else 1.0
    dw, dh = w * sar, float(h)
    if any(abs(int(float(d.get("rotation") or 0))) % 180 == 90 for d in v.get("side_data_list") or []):
        dw, dh = dh, dw
    box = media.RES_SIZES[o["size"]]
    if dh > dw:
        box = box[::-1]
    ratio = min(box[0] / dw, box[1] / dh)
    # Écart d'arrondi (854 × 480, 1366 × 768…) : pas un vrai changement de taille.
    if (ratio < 1.005) if o["op"] == "upscale" else (ratio > 0.995):
        return None
    return max(2, round(dw * ratio / 2) * 2), max(2, round(dh * ratio / 2) * 2)


def output_of(o: dict, source_ext: str | None = None) -> tuple[str, str, str]:
    """(conteneur, extension, MIME) du fichier produit (PSE : aucun fichier, rapport seulement)."""
    if o["op"] == "pse":
        return "", "txt", "text/plain"
    if o["op"] == "audiomap":
        c = "wav" if o["video"] == "none" and o["container"] == "same" else o["container"]
        if c == "same":
            c = source_ext if source_ext in ("mov", "mxf", "mp4", "mkv") else "mov"
        return c, CONTAINERS[c][1], CONTAINERS[c][2]
    if o["op"] == "slate" and o["mode"] == "image":
        return "png", "png", "image/png"
    if o["op"] in ("rewrap", "timecode"):
        c = o["container"]
        if c == "same":
            c = source_ext if source_ext in REWRAP_CONTAINERS else "mov"
        return c, CONTAINERS[c][1], CONTAINERS[c][2]
    c = o["enc"]["container"]
    return c, CONTAINERS[c][1], CONTAINERS[c][2]


def _pos(pos: str, margin: str, w: str = "w", h: str = "h", W: str = "W", H: str = "H") -> tuple[str, str]:
    x = {"l": margin, "r": f"{W}-{w}-{margin}", "c": f"({W}-{w})/2"}
    y = {"t": margin, "b": f"{H}-{h}-{margin}", "c": f"({H}-{h})/2"}
    if pos == "center":
        return x["c"], y["c"]
    return x[{"l": "l", "r": "r", "c": "c"}[pos[1]]], y[pos[0]]


def _text_xy(pos: str) -> tuple[str, str]:
    m = "(h*{m}/100)"
    return _pos(pos, m, "tw", "th", "w", "h")


def _drawtext(textfile: str, pos: str, size_pct: int, margin: int, box: bool, font: str = FONT, extra: str = "") -> str:
    x, y = _text_xy(pos)
    x, y = x.replace("{m}", str(margin)), y.replace("{m}", str(margin))
    boxes = ":box=1:boxcolor=black@0.55:boxborderw=12" if box else ":borderw=2:bordercolor=black@0.8"
    return (f"drawtext=fontfile={font}:textfile={textfile}:reload=0:fontcolor=white:fontsize=h*{size_pct}/100"
            f"{boxes}:x={x}:y={y}{extra}")


# --- Arguments FFmpeg --------------------------------------------------------------------------------------------

OVERLAY_FORMATS = {"yuv420p": "yuv420", "yuv420p10le": "yuv420p10", "yuv422p": "yuv422", "yuv422p10le": "yuv422p10", "yuv444p": "yuv444"}


def opencl_tonemap(o: dict) -> bool:
    """Conversion HDR → SDR possible sur GPU (tonemap_opencl : ~4 fois plus rapide que zscale + tonemap sur CPU) :
    luminance nominale de 100 cd/m² seulement (référence fixe du filtre OpenCL ; sinon résultat différent du CPU)."""
    return o["op"] == "convert" and o["color"] == "hdr_sdr" and o["peak"] == 100


def op_args(o: dict, src: str | None, dst: str, work: str, info: dict, extra: dict, threads: int = 2,
            nvenc: bool = False, opencl: bool = False) -> list[str]:
    """Arguments FFmpeg (sans le binaire) d'un traitement ; `info` : ffprobe de la source ; `extra` : textes rendus
    (`text`, `lines`, `timecode`) et chemins (`logo`). `nvenc` : encodage NVENC ; `opencl` : conversion HDR → SDR
    sur GPU (opencl_tonemap)."""
    th = ["-threads", str(max(1, threads))]
    container, _, _ = output_of(o, os.path.splitext(src or "")[1].lstrip(".").lower() if src else None)
    if o["op"] == "rewrap":
        maps = ["-map", "0:v?", "-map", "0:a?"] + (["-map", "0:s?"] if o["subtitles"] else [])
        tc = probe_tc(info)
        # MXF : son PCM 48 kHz seulement (norme SMPTE) → son converti en PCM 24 bits, image toujours copiée telle quelle.
        codecs = ["-c", "copy"] + (["-c:a", "pcm_s24le", "-ar", "48000"] if container == "mxf" else [])
        return ["-i", src, *maps, *codecs, "-map_metadata", "0", *(["-timecode", tc] if tc else []), *th,
                *_mux(container), dst]
    if o["op"] == "timecode":
        return ["-i", src, "-map", "0:v?", "-map", "0:a?", "-c", "copy", "-map_metadata", "0",
                "-timecode", extra["timecode"], *th, *_mux(container), dst]
    if o["op"] == "audiomap":
        graph, n = audiomap_filter(parse_audio_layout(o["layout"]), audio_channels(info), o["split"])
        video = container != "wav" and o["video"] == "copy"
        pcm = o["audio_codec"] == "pcm" and container != "mp4"
        acodec = ["-c:a", "pcm_s24le", "-ar", "48000"] if pcm else ["-c:a", "aac", "-b:a", "256k", "-ar", "48000"]
        tc = probe_tc(info)
        return ["-i", src, "-filter_complex", graph, *(["-map", "0:v:0?", "-c:v", "copy"] if video else []),
                *[a for i in range(n) for a in ("-map", f"[o{i}]")], *acodec, "-map_metadata", "0",
                *(["-timecode", tc] if tc and video else []), *th, *_mux(container), dst]
    if o["op"] == "pse":
        thr = float(o["sensitivity"])
        # Le filtre travaille en RVB. Depuis le format rendu par NVDEC (nv12), FFmpeg convertit par un chemin lent : 19,8 s
        # au lieu de 8,3 s par minute de 720p. Passage par yuv420p, sans perte : mêmes valeurs que le décodage CPU.
        v = next((s for s in info.get("streams") or [] if s.get("codec_type") == "video"), {})
        fmt = "format=yuv420p," if v.get("pix_fmt") == "yuv420p" else ""
        if pse_reduced(info) and not extra.get("exact"):
            fmt = PSE_SCALE + fmt
        return ["-i", src, "-map", "0:v:0", "-vf",
                f"{fmt}photosensitivity=frames={o['window']}:threshold={thr:g}:bypass=1,"
                f"metadata=mode=print:key=lavfi.photosensitivity.badness:file={work}/pse.txt", *th, "-f", "null", "-"]
    enc = o["enc"]
    tail, vcodec = encode_parts(enc, threads, nvenc)
    has_audio = any(s.get("codec_type") == "audio" for s in info.get("streams") or [])
    if o["op"] == "convert":
        chain, pre = [], []
        if o["color"] == "hdr_sdr" and opencl and opencl_tonemap(o):
            pre = ["-init_hw_device", "opencl=tm:,device_type=gpu", "-filter_hw_device", "tm"]
            chain += ["format=p010", "hwupload", f"tonemap_opencl=tonemap={o['tonemap']}:desat=0:t=bt709:m=bt709:p=bt709:"
                      "r=tv:format=nv12", "hwdownload", "format=nv12"]
        elif o["color"] == "hdr_sdr":
            chain += [f"zscale=t=linear:npl={o['peak']}", "format=gbrpf32le", "zscale=p=bt709",
                      f"tonemap=tonemap={o['tonemap']}:desat=0", "zscale=t=bt709:m=bt709:r=tv"]
        elif o["color"] == "bt601_709":
            chain += ["colorspace=all=bt709:iall=bt601-6-625:fast=0"]
        elif o["color"] == "bt709_601":
            chain += ["colorspace=all=bt601-6-625:iall=bt709:fast=0"]
        if o["fps"] != "keep":
            rate = FPS_EXPR.get(o["fps"], o["fps"])
            chain += {"drop": [f"fps={rate}"], "blend": [f"framerate=fps={rate}"],
                      "motion": [f"minterpolate=fps={rate}:mi_mode=mci:mc_mode=aobmc:vsbmc=1"]}[o["fps_method"]]
        tail = [f for f in tail if not f.startswith("fps=")]
        vf = ",".join(chain + tail)
        return [*pre, "-i", src, "-map", "0:v:0", *(["-map", "0:a?"] if enc["audio_codec"] != "none" else []), "-sn", "-dn",
                "-vf", vf, *vcodec, *(_audio_args(enc) if has_audio else ["-an"]), *th, *_mux(container, enc["video_codec"]), dst]
    if o["op"] in ("upscale", "downscale"):
        size = scale_size(o, info)
        if size and size[0] * size[1] > 2560 * 1440 and "libsvtav1" in vcodec:     # comme media._video_args
            vcodec = [*vcodec]
            vcodec[vcodec.index("-preset") + 1] = "10"
        chain = ["bwdif=mode=send_frame:deint=interlaced"]           # images entrelacées seulement
        if size:
            chain += [f"scale={size[0]}:{size[1]}:flags={o['filter']}+accurate_rnd+full_chroma_int", "setsar=1"]
            chain += [SHARPEN_FILTERS[o["sharpen"]]] if o["sharpen"] != "none" else []
        else:
            chain.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")         # dimensions paires ; sinon image inchangée
        tc = probe_tc(info)
        return ["-i", src, "-map", "0:v:0", "-map", "0:a?", "-sn", "-dn", "-vf", ",".join(chain + tail), *vcodec,
                *(_audio_args(enc) if has_audio else ["-an"]), "-map_metadata", "0", *(["-timecode", tc] if tc else []),
                *th, *_mux(container, enc["video_codec"]), dst]
    if o["op"] == "overlay":
        inputs, graph, last = ["-i", src], [], "[0:v:0]"
        if o["logo"]:
            inputs += ["-loop", "1", "-i", extra["logo"]]
            x, y = _pos(o["logo_position"], f"main_h*{o['margin']}/100", "overlay_w", "overlay_h", "main_w", "main_h")
            # scale2ref : « iw » est la largeur de la vidéo (référence), « main_w » et « main_h » la taille du logo lui-même.
            graph.append(f"[1:v][0:v:0]scale2ref=w=trunc(iw*{o['logo_width']}/200)*2:h=trunc(ow*main_h/main_w/2)*2[lg][base]")
            graph.append(f"[lg]format=rgba,colorchannelmixer=aa={o['logo_opacity'] / 100:.2f}[lga]")
            # Mélange dans le format de la source : « auto » passait toute l'image par le RVB, avec une perte de netteté des couleurs.
            pix = (next((s for s in info.get("streams") or [] if s.get("codec_type") == "video"), {}).get("pix_fmt") or "")
            graph.append(f"[base][lga]overlay=x={x}:y={y}:shortest=1:format={OVERLAY_FORMATS.get(pix, 'auto')}[o1]")
            last = "[o1]"
        texts = []
        if extra.get("text_file"):
            texts.append(_drawtext(extra["text_file"], o["text_position"], o["text_size"], o["margin"], o["box"]))
        if o["bitc"]:
            fps = probe_fps(info) or 25
            start = o["bitc_start"] or probe_tc(info) or "00:00:00:00"
            start = start.replace(";", ":") if abs(fps - 29.97) > 0.01 else start
            esc = start.replace(":", r"\:").replace(";", r"\;")
            texts.append(_drawtext("", o["bitc_position"], 5, o["margin"], True, FONT_MONO,
                                   f":timecode='{esc}':rate={FPS_EXPR.get(f'{fps:g}', f'{fps:g}')}")
                         .replace("textfile=:reload=0:", ""))
        chain = texts + tail
        graph.append(f"{last}{','.join(chain) if chain else 'null'}[vout]")
        return [*inputs, "-filter_complex", ";".join(graph), "-map", "[vout]",
                *(["-map", "0:a?"] if enc["audio_codec"] != "none" else []), "-sn", "-dn",
                *vcodec, *(_audio_args(enc) if has_audio else ["-an"]), *th, *_mux(container, enc["video_codec"]), dst]
    if o["op"] == "slate":
        w, h = SLATE_SIZES[o["size"]]
        rate = FPS_EXPR.get(o["fps"], o["fps"])
        card = (f"color=c=0x101418:s={w}x{h}:r={rate}," +
                _drawtext(extra["lines_file"], "center", 4, 0, False) + f":line_spacing={max(1, round(h * 0.012))}")
        # line_spacing : entier en pixels (pas d'expression, contrairement à fontsize)
        if o["mode"] == "image":
            return ["-f", "lavfi", "-i", card, "-frames:v", "1", "-update", "1", *th, "-f", "image2", dst]
        # Sources générées DANS le graphe (et non en entrées -f lavfi) : concat les tire une à une, à la demande. En
        # entrées séparées, FFmpeg les produisait toutes en même temps et gardait en mémoire les images 1080p des
        # segments pas encore assemblés → conteneur tué faute de mémoire (code 137, constaté en production).
        graph, segs, inputs, n, count = [], "", [], 0, 0
        for kind, dur in (("bars", o["bars"]), ("slate", o["slate"]), ("black", o["black"])):
            if not dur:
                continue
            video = {"bars": f"smptehdbars=s={w}x{h}:r={rate}:d={dur:g}", "slate": card.replace(
                         f"color=c=0x101418:s={w}x{h}:r={rate}", f"color=c=0x101418:s={w}x{h}:r={rate}:d={dur:g}", 1),
                     "black": f"color=c=black:s={w}x{h}:r={rate}:d={dur:g}"}[kind]
            audio = (f"sine=frequency=1000:sample_rate=48000:d={dur:g}" if kind == "bars" and o["tone"]
                     else f"anullsrc=r=48000:cl=stereo,atrim=duration={dur:g}")
            graph.append(f"{video},format=yuv420p[sv{count}]")
            graph.append(f"{audio},aformat=sample_rates=48000:channel_layouts=stereo[sa{count}]")
            segs += f"[sv{count}][sa{count}]"
            count += 1
        if o["mode"] == "prepend":
            inputs += ["-i", src]
            graph.append(f"[{n}:v:0]scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,"
                         f"setsar=1,fps={rate}[mv]")
            if has_audio:
                graph.append(f"[{n}:a:0]aformat=sample_rates=48000:channel_layouts=stereo[ma]")
            else:
                dur = float((info.get("format") or {}).get("duration") or 0) or 1
                graph.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={dur:.3f}[ma]")
            segs += "[mv][ma]"
            count += 1
        # Normalisation de sonie du profil (-af loudnorm) : jamais sur la mire de son ni les silences (signal de référence
        # à niveau fixe, que la normalisation fausserait) ; seulement sur le son du média collé derrière, avant
        # l'assemblage. Appliquée après l'assemblage, son retard (~3 s) faisait garder en mémoire les images 1080p en
        # attente : pic doublé (≈ 1 Go), conteneur tué (code 137).
        aargs = _audio_args(enc) if enc["audio_codec"] != "none" else ["-an"]
        if "-af" in aargs:
            i = aargs.index("-af")
            loud = aargs[i + 1]
            aargs = aargs[:i] + aargs[i + 2:]
            if o["mode"] == "prepend" and has_audio:
                graph = [g.replace("channel_layouts=stereo[ma]", f"channel_layouts=stereo,{loud},aresample=48000[ma]")
                         if g.endswith("[ma]") else g for g in graph]
        graph.append(f"{segs}concat=n={count}:v=1:a=1[cv][ca]")
        graph.append(f"[cv]{','.join(tail) if tail else 'null'}[vout]")
        return [*inputs, "-filter_complex", ";".join(graph), "-map", "[vout]", "-map", "[ca]", *vcodec, *aargs, *th,
                *_mux(container, enc["video_codec"]), dst]
    raise ValueError(f"traitement inconnu : {o['op']}")


def gpu_args(o: dict, src: str, dst: str, work: str, info: dict, extra: dict, threads: int = 2) -> list[str] | None:
    """Changement de cadence sans sortir l'image de la carte NVIDIA (source « full » de mam.transcoder.gpu, NVENC) ; None si
    un réglage demande des filtres CPU, dont tout changement de taille (media.cuda_filters)."""
    from mam.transcoder.gpu import with_hwaccel
    if o["op"] != "convert" or o["color"] != "none" or not (o["fps"] == "keep" or o["fps_method"] == "drop"):
        return None
    filters = media.cuda_filters({**o["enc"], "fps": o["fps"]}, info)
    if filters is None:
        return None
    args = op_args(o, src, dst, work, info, extra, threads, nvenc=True)
    args[args.index("-vf") + 1] = ",".join(filters) or "null"
    return with_hwaccel(args, src, True)


def op_duration(o: dict, info: dict) -> float | None:
    try:
        src = float((info.get("format") or {}).get("duration") or 0) or None
    except ValueError:
        src = None
    if o["op"] == "slate":
        own = o["bars"] + o["slate"] + o["black"]
        return own + (src or 0) if o["mode"] == "prepend" else own or None
    return src


# --- Analyse -------------------------------------------------------------------------------------------------------

ANALYZE_MEASURES = {"none": "Propriétés seulement (rapide)", "loudness": "Avec la mesure de sonie (EBU R 128)"}


def analyze_vars(info: dict, r128: dict | None, size: int | None) -> dict:
    """Variables d'analyse (simples : texte, nombre, oui / non)."""
    fmt = info.get("format") or {}
    streams = info.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")), None)
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]

    def num(x):
        try:
            f = float(x)
            return int(f) if f.is_integer() else round(f, 3)
        except (TypeError, ValueError):
            return None
    out: dict = {"container": (fmt.get("format_name") or "").split(",")[0], "duration": num(fmt.get("duration")),
                 "bitrate_kbps": round(num(fmt.get("bit_rate")) / 1000) if num(fmt.get("bit_rate")) else None,
                 "size": size, "timecode": probe_tc(info), "has_video": v is not None, "has_audio": bool(audios),
                 "audio_tracks": len(audios), "subtitle_tracks": len(subs)}
    if v:
        fps = media._rate(v.get("avg_frame_rate") or v.get("r_frame_rate"))
        pix = v.get("pix_fmt") or ""
        depth = num(v.get("bits_per_raw_sample")) or (10 if "10" in pix else 12 if "12" in pix else 8 if pix else None)
        transfer = v.get("color_transfer") or ""
        out.update(video_codec=v.get("codec_name"), video_profile=v.get("profile"), width=v.get("width"),
                   height=v.get("height"), resolution=f"{v.get('width')}x{v.get('height')}", fps=round(fps, 3) if fps else None,
                   pix_fmt=pix or None, bit_depth=depth, chroma="4:4:4" if "444" in pix else "4:2:2" if "422" in pix else "4:2:0" if pix else None,
                   scan=v.get("field_order") or "progressive", interlaced=(v.get("field_order") or "progressive") not in ("progressive", "unknown"),
                   dar=v.get("display_aspect_ratio"), color_primaries=v.get("color_primaries"),
                   color_transfer=transfer or None, color_space=v.get("color_space"), hdr=transfer in HDR_TRANSFERS,
                   hdr_format={"smpte2084": "PQ (HDR10)", "arib-std-b67": "HLG"}.get(transfer, "SDR"))
    if audios:
        a = audios[0]
        out.update(audio_codec=a.get("codec_name"), channels=a.get("channels"), channel_layout=a.get("channel_layout"),
                   sample_rate=num(a.get("sample_rate")), audio_bit_depth=num(a.get("bits_per_raw_sample")) or None,
                   channels_total=sum(int(s.get("channels") or 0) for s in audios),
                   audio_layout=" + ".join(f"{s.get('channels')}ch" for s in audios))
    if r128:
        out.update(loudness=None if r128.get("integrated") is None else round(r128["integrated"], 1),
                   lra=None if r128.get("lra") is None else round(r128["lra"], 1),
                   true_peak=None if r128.get("true_peak") is None else round(r128["true_peak"], 1),
                   short_term_max=None if r128.get("short_term_max") is None else round(r128["short_term_max"], 1))
        if out["loudness"] is not None:
            out["loudness_offset_r128"] = round(-23 - out["loudness"], 1)        # gain pour atteindre −23 LUFS
    return {k: val for k, val in out.items() if val is not None}


def analyze_args(src: str, work: str, threads: int = 2) -> list[str]:
    return ["-i", src, "-map", "0:a:0", "-af", f"ebur128=peak=true:metadata=1,ametadata=mode=print:file={work}/r128.txt",
            "-threads", str(max(1, threads)), "-f", "null", "-"]


# --- PSE -------------------------------------------------------------------------------------------------------------

# Le filtre ne garde que la couleur moyenne de chaque case d'une grille de 8 × 8 : une image réduite par moyenne donne les mêmes
# valeurs (écart mesuré : 0,07 au plus), quatre fois plus vite en 1080p. Dimensions multiples de 8 : mêmes cases.
PSE_SCALE = "scale=480:272:flags=area,"
PSE_MARGIN = 0.15                                    # si près du seuil (1), l'image entière tranche


def pse_reduced(info: dict) -> bool:
    v = next((s for s in info.get("streams") or [] if s.get("codec_type") == "video"), {})
    return min(int(v.get("width") or 0), int(v.get("height") or 0)) >= 544


PSE_DISCLAIMER = ("Analyse INDICATIVE (filtre libre FFmpeg « photosensitivity ») : ni certifiée Harding, ni conforme "
                  "ITU-R BT.1702 au sens d'un certificat de diffusion. « Probablement conforme » ne vaut pas validation ; "
                  "« À vérifier » demande un contrôle humain ou un outil certifié.")


def parse_pse(text: str, fps: float) -> dict:
    """Trames au-dessus du seuil (valeur normalisée > 1), regroupées en passages (secondes)."""
    frame, pts = 0, 0.0
    worst, worst_at = 0.0, None
    segs: list[list[float]] = []
    for line in text.splitlines():
        if line.startswith("frame:"):
            m = re.search(r"pts_time:([0-9.]+)", line)
            pts = float(m.group(1)) if m else frame / (fps or 25)
            frame += 1
            continue
        key, _, val = line.partition("=")
        if key != "lavfi.photosensitivity.badness":
            continue
        try:
            bad = float(val)
        except ValueError:
            continue
        if bad > worst:
            worst, worst_at = bad, pts
        if bad > 1:
            if segs and pts - segs[-1][1] <= 1.0:
                segs[-1][1] = pts
            else:
                segs.append([pts, pts])
    flagged = [(round(a, 2), round(b + 1 / (fps or 25), 2)) for a, b in segs]
    return {"probably_ok": not flagged, "worst": round(worst, 2), "worst_at": None if worst_at is None else round(worst_at, 2),
            "segments": flagged[:50], "flagged_seconds": round(sum(b - a for a, b in flagged), 2),
            "disclaimer": PSE_DISCLAIMER}


def fmt_seconds(s: float) -> str:
    s = max(0.0, float(s))
    return f"{int(s // 3600):02d}:{int(s // 60 % 60):02d}:{s % 60:06.3f}"


def tc_shift(start: str | None, shift: str, fps: float, negative: bool) -> str:
    base = tc_to_frames(start or "00:00:00:00", fps)
    delta = tc_to_frames(shift, fps)
    return frames_to_tc(base - delta if negative else base + delta, fps)


__all__ = ["clean_op", "op_args", "output_of", "analyze_vars", "analyze_args", "parse_pse", "OUTPUT_PROFILES",
           "tc_to_frames", "frames_to_tc", "math"]
