"""Brique « Assembler » : plusieurs médias bout à bout, dans l'ordre d'une liste ou d'une EDL (CMX 3600). Fonctions pures.

Chaque plan est encodé une seule fois dans le format final, à un nombre d'images exact, puis les plans sont mis bout à bout
sans réencodage ; le son est monté en PCM et encodé une seule fois."""
from __future__ import annotations

import re
from fractions import Fraction

from mam.workflows import master_ops as mo

MAX_CLIPS = 200
# clé : (libellé, extension, type, codec de l'image, pixels, extension des plans, codec du son, une piste par canal ?)
FORMATS = {
    "prores": ("ProRes 422 HQ (MOV, PCM 24 bits)", "mov", "video/quicktime", ["-c:v", "prores_ks", "-profile:v", "3", "-vendor", "apl0"],
               "yuv422p10le", "mov", ["-c:a", "pcm_s24le"], False),
    "dnxhr": ("DNxHR HQX (MOV, PCM 24 bits)", "mov", "video/quicktime", ["-c:v", "dnxhd", "-profile:v", "dnxhr_hqx"],
              "yuv422p10le", "mov", ["-c:a", "pcm_s24le"], False),
    "xdcam": ("XDCAM HD422 50 Mb/s (MXF, 1920 × 1080)", "mxf", "application/mxf",
              ["-c:v", "mpeg2video", "-b:v", "50M", "-minrate", "50M", "-maxrate", "50M", "-bufsize", "17825792", "-rc_init_occupancy", "17825792",
               "-g", "12", "-bf", "2", "-sc_threshold", "1000000000", "-intra_vlc", "1", "-non_linear_quant", "1", "-qmin", "1", "-qmax", "12", "-dc", "10"],
              "yuv422p", "mxf", ["-c:a", "pcm_s24le"], True),
    "h264": ("H.264 haute qualité (MP4, AAC)", "mp4", "video/mp4", ["-c:v", "libx264", "-preset", "medium", "-crf", "16"], "yuv420p", "mov",
             ["-c:a", "aac", "-b:a", "320k"], False),
}
SIZES = {"first": ("Celle du premier plan", None), "1080": ("1920 × 1080", (1920, 1080)), "720": ("1280 × 720", (1280, 720)),
         "2160": ("3840 × 2160", (3840, 2160)), "1080v": ("1080 × 1920 (vertical)", (1080, 1920))}
FPS = {"first": "Celle du premier plan", "24000/1001": "23,976", "24": "24", "25": "25", "30000/1001": "29,97", "30": "30", "50": "50",
       "60000/1001": "59,94", "60": "60"}
CHANNELS = {"2": "2 (stéréo)", "4": "4", "8": "8", "16": "16"}
EFFECTS = {"refuse": "Refuser l'EDL", "cut": "Les remplacer par une coupe"}


class AssembleError(ValueError):
    """Montage impossible : raison lisible."""


# --- EDL CMX 3600 --------------------------------------------------------------------------------------------------------

_TC = r"\d{2}[:;.]\d{2}[:;.]\d{2}[:;.]\d{2}"
_EVENT = re.compile(rf"^\s*(\d{{1,6}})\s+(\S+)\s+(\S+)\s+(C|D|W\d*|K\s?[BO]?)\s*(\d+)?\s+({_TC})\s+({_TC})\s+({_TC})\s+({_TC})\s*$", re.I)
_NAME = re.compile(r"^\*\s*(TO|FROM) CLIP NAME\s*:\s*(.+?)\s*$", re.I)
_FILE = re.compile(r"^\*\s*SOURCE FILE\s*:\s*(.+?)\s*$", re.I)
_SPEED = re.compile(rf"^M2\s+\S+\s+(-?[\d.]+)\s+{_TC}", re.I)


def tc_frames(tc: str, base: int, drop: bool = False) -> int:
    """Timecode → numéro d'image ; `drop` : comptage « drop frame » (29,97 et 59,94)."""
    h, m, s, f = (int(x) for x in re.split(r"[:;.]", tc))
    if f >= base or s > 59 or m > 59:
        raise AssembleError(f"timecode {tc} impossible à {base} images/s")
    n = ((h * 60 + m) * 60 + s) * base + f
    minutes = h * 60 + m
    return n - (base // 15) * (minutes - minutes // 10) if drop and base in (30, 60) else n


def frames_tc(n: int, base: int, drop: bool = False) -> str:
    if drop and base in (30, 60):
        lost = base // 15
        ten, rest = divmod(n, base * 600 - 9 * lost)
        n += 9 * lost * ten + (lost * ((rest - lost) // (base * 60 - lost)) if rest > lost else 0)
    s, f = divmod(n, base)
    return f"{s // 3600 % 24:02d}:{s // 60 % 60:02d}:{s % 60:02d}{';' if drop and base in (30, 60) else ':'}{f:02d}"


def parse_edl(text: str, effects: str = "refuse") -> dict:
    """{"title", "drop", "events": [{number, names (pour retrouver le média), in, out, rec_in, rec_out}], "notes"}. Seule l'image
    est lue : le son suit l'image. Timecodes gardés en texte : la cadence n'est connue qu'avec les médias."""
    title, drop, events, notes, current = "", False, [], [], None
    for line in text.replace("\ufeff", "").splitlines():
        if m := re.match(r"^\s*TITLE\s*:\s*(.+?)\s*$", line, re.I):
            title = m[1]
        elif re.match(r"^\s*FCM\s*:", line, re.I):
            drop = "NON" not in line.upper()
        elif m := _EVENT.match(line):
            number, reel, track, kind = m[1], m[2], m[3].upper(), m[4].upper()
            current = None
            if not (track.startswith(("V", "B")) or track.endswith("/V")):
                notes.append(f"événement {number} : son seul, ignoré (le son suit l'image)")
                continue
            if m[6] == m[7]:                                      # plan sortant d'un fondu : longueur nulle
                continue
            if kind != "C":
                if effects != "cut":
                    raise AssembleError(f"événement {number} : fondu ou volet, seules les coupes sont montées (réglage « Fondus et volets »)")
                notes.append(f"événement {number} : fondu ou volet remplacé par une coupe")
            current = {"number": number, "names": [reel], "in": m[6], "out": m[7], "rec_in": m[8], "rec_out": m[9]}
            events.append(current)
        elif current is not None and (m := _NAME.match(line)):
            # Fondu : FROM = plan sortant, TO = plan entrant (celui de l'événement).
            current["to" if m[1].upper() == "TO" else "from"] = m[2]
        elif current is not None and (m := _FILE.match(line)):
            current["names"].insert(0, m[1])
        elif current is not None and (m := _SPEED.match(line)):
            raise AssembleError(f"événement {current['number']} : changement de vitesse (M2 {m[1]}), non pris en charge")
    for e in events:
        name = e.pop("to", None) or e.get("from")
        e.pop("from", None)
        if name:
            e["names"].insert(0, name)
        e["names"] = [n for i, n in enumerate(e["names"]) if n.upper() not in ("AX", "BL", "BLACK") and n not in e["names"][:i]]
    if not events:
        raise AssembleError("aucun plan d'image dans cette EDL (format CMX 3600 attendu)")
    if len(events) > MAX_CLIPS:
        raise AssembleError(f"{len(events)} plans : {MAX_CLIPS} au plus")
    return {"title": title, "drop": drop, "events": events, "notes": notes}


# --- Fabrication ---------------------------------------------------------------------------------------------------------

def target(o: dict, info: dict) -> dict:
    """Taille, cadence et trames du montage, d'après les réglages et le premier plan."""
    v = mo.video(info)
    size = SIZES[o["size"]][1] or (int(v.get("width") or 0) // 2 * 2, int(v.get("height") or 0) // 2 * 2)
    if o["format"] == "xdcam":
        size = (1920, 1080)
    r = mo.rate_of(info) if o["fps"] == "first" else Fraction(o["fps"])
    if o["format"] == "xdcam" and r in mo.FAST:
        r /= 2
        inter = r != 30
    else:
        inter = o["format"] in ("xdcam", "prores") and mo.interlaced(v) and size[1] == 1080 and r in (Fraction(25), Fraction(30000, 1001))
    if r not in (*mo.RATES, *mo.FAST):
        raise AssembleError(f"cadence {float(r):g} images/s : choisissez celle du montage dans la brique")
    return {"width": size[0], "height": size[1], "rate": r, "interlaced": inter, "channels": int(o["channels"])}


def start_of(info: dict, base: int) -> tuple[int, bool]:
    """Première image du fichier d'après son timecode (0 sans timecode), et s'il est en « drop frame »."""
    tags = [s.get("tags") or {} for s in [*(info.get("streams") or []), info.get("format") or {}]]
    tc = next((v for t in tags for k, v in t.items() if k.lower() == "timecode" and re.fullmatch(_TC, str(v))), None)
    return (tc_frames(tc, base, ";" in tc), ";" in tc) if tc else (0, False)


def cut(event: dict, info: dict, seconds: float, drop: bool, name: str) -> tuple[float, float]:
    """Début et durée (secondes) du plan dans son fichier."""
    r = mo.rate_of(info)
    base = round(r)
    # EDL à 25 pour un fichier à 50 (et 30 pour 60) : les timecodes comptent les images de la cadence moitié.
    if r in mo.FAST:
        r, base = r / 2, base // 2
    first, file_drop = start_of(info, round(mo.rate_of(info)))
    if mo.rate_of(info) in mo.FAST:
        first //= 2
    a, b = (tc_frames(event[k], base, drop or file_drop) for k in ("in", "out"))
    if a < first and a >= 0 and b - first <= 0:                   # timecodes comptés depuis le début du fichier
        first = 0
    start, length = float((a - first) / r), float((b - a) / r)
    if start < 0 or length <= 0 or start + length > seconds + 0.1:
        raise AssembleError(f"événement {event['number']} : {event['in']} → {event['out']} n'est pas dans « {name} » "
                            f"(commence à {frames_tc(first, base, drop or file_drop)}, dure {seconds:.2f} s)")
    return start, length


def _join(graph: str, n: int) -> str:
    return graph + ";" + "".join(f"[w{k}]" for k in range(n)) + f"amerge=inputs={n}[a]"


def segment_args(o: dict, t: dict, src: str, info: dict, frames: int, start: float, out_v: str, out_a: str, threads: int) -> list[str]:
    fmt, r = FORMATS[o["format"]], t["rate"]
    vf = ",".join(mo.video_filters(info, t["width"], t["height"], r, t["interlaced"], fmt[4]))
    found = mo.channels(info)
    pick = [found[k] if k < len(found) else None for k in range(t["channels"])]
    if len(found) == 1:                                           # mono : à gauche et à droite
        pick[1] = found[0]
    graph, _ = mo.audio_graph(info, pick, frames, r, [])
    flags = ("+ildct+ilme" if t["interlaced"] else "") + ("+cgop" if o["format"] == "xdcam" else "")
    return [*(["-ss", f"{start:.6f}"] if start else []), "-i", src, "-filter_complex", f"[0:v:0]setpts=PTS-STARTPTS,{vf}[v];{_join(graph, len(pick))}",
            "-map", "[v]", "-frames:v", str(frames), *fmt[3], *(["-flags", flags] if flags else []),
            "-threads", str(max(1, threads)), "-an", out_v, "-map", "[a]", "-c:a", "pcm_s24le", "-rf64", "auto", "-f", "wav", out_a]


def black_args(o: dict, t: dict, frames: int, out_v: str, out_a: str, threads: int) -> list[str]:
    fmt, r = FORMATS[o["format"]], t["rate"]
    samples, n = round(frames * 48000 / r), t["channels"]
    graph = (f"color=black:s={t['width']}x{t['height']}:r={r},format={fmt[4]},setfield={'tff' if t['interlaced'] else 'prog'},"
             "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709[v];"
             + ";".join(f"anullsrc=r=48000:cl=mono,atrim=end_sample={samples}[w{k}]" for k in range(n)))
    flags = ("+ildct+ilme" if t["interlaced"] else "") + ("+cgop" if o["format"] == "xdcam" else "")
    return ["-filter_complex", _join(graph, n), "-map", "[v]", "-frames:v", str(frames), *fmt[3], *(["-flags", flags] if flags else []),
            "-threads", str(max(1, threads)), "-an", out_v, "-map", "[a]", "-c:a", "pcm_s24le", "-rf64", "auto", "-f", "wav", out_a]


def final_args(o: dict, t: dict, video_list: str, audio_list: str, dst: str, tc: str) -> list[str]:
    _, ext, _, _, _, _, audio, split = FORMATS[o["format"]]
    n = t["channels"]
    sound = (["-filter_complex", f"[1:a]asplit={n}" + "".join(f"[s{k}]" for k in range(n)) + ";"
              + ";".join(f"[s{k}]pan=mono|c0=c{k}[w{k}]" for k in range(n)), "-map", "0:v", *[x for k in range(n) for x in ("-map", f"[w{k}]")]]
             if split else ["-map", "0:v", "-map", "1:a"])
    return ["-f", "concat", "-i", video_list, "-f", "concat", "-i", audio_list, *sound, "-c:v", "copy", *audio, "-ar", "48000",
            "-timecode", tc, *(["-movflags", "+faststart"] if ext == "mp4" else []), dst]
