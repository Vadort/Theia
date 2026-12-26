"""Fichiers maîtres (brique « Fichier maître ») : formats, contrôles de la source et plan de fabrication exécuté dans le
conteneur du travail (mam.workflows.master_job). Fonctions pures. Outils : FFmpeg, raw2bmx (EBU, BSD), OpenJPEG (BSD), asdcplib (BSD)."""
from __future__ import annotations

import math
import re
import uuid
from fractions import Fraction

SOURCE = "source"                         # nom de la source dans le dossier du travail (extension ajoutée)
RATES = (Fraction(24000, 1001), Fraction(24), Fraction(25), Fraction(30000, 1001), Fraction(30))
FAST = (Fraction(50), Fraction(60000, 1001), Fraction(60))
# clé : (libellé, famille, dossier à plusieurs fichiers ?)
FORMATS = {
    "avci100": ("AVC-Intra 100 (MXF OP1a, 4:2:2 10 bits)", "mxf", False),
    "avci50": ("AVC-Intra 50 (MXF OP1a, 4:2:0 10 bits)", "mxf", False),
    "j2k": ("JPEG 2000 (MXF OP1a, 4:2:2 10 bits)", "mxf", False),
    "as11_dpp": ("AS-11 UK DPP HD (AVC-Intra 100, 1080i25)", "as11", False),
    "avid_dnxhd120": ("Avid : DNxHD 120 / 145 (OP-Atom, 8 bits)", "avid", True),
    "avid_dnxhd185x": ("Avid : DNxHD 185x / 220x (OP-Atom, 10 bits)", "avid", True),
    "avid_dnxhd36": ("Avid : DNxHD 36 / 45, montage hors ligne (OP-Atom)", "avid", True),
    "avid_avci100": ("Avid : AVC-Intra 100 (OP-Atom, 10 bits)", "avid", True),
    "imf": ("IMF application 2E (JPEG 2000, HD)", "imf", True),
    "dcp": ("DCP cinéma 2K (JPEG 2000, SMPTE)", "dcp", True),
}
SCANS = {"auto": "Comme la source", "interlaced": "Entrelacé (trame haute d'abord)", "progressive": "Progressif"}
TRACKS = {"auto": "Autant que la source (nombre pair)", "2": "2", "4": "4", "8": "8", "16": "16"}
DCP_SIZES = {"flat": ("Flat 1,85 (1998 × 1080)", 1998, 1080), "scope": ("Scope 2,39 (2048 × 858)", 2048, 858),
             "full": ("Conteneur entier (2048 × 1080)", 2048, 1080)}
DCP_KINDS = {"feature": "Long métrage", "short": "Court métrage", "trailer": "Bande-annonce", "advertisement": "Publicité",
             "test": "Essai", "transitional": "Transition", "psa": "Message d'intérêt général"}
DCP_FPS = {"auto": "Celle de la source (24, 25 ou 30)", "24": "24 (vitesse du son ajustée)"}
# AS-11 : codes du champ AudioTrackLayout (EBU R 48 et R 123), tels que nommés par la norme.
AS11_LAYOUTS = {"3": "EBU R 48 : 2a (4 pistes)", "28": "EBU R 123 : 4b (4 pistes)", "29": "EBU R 123 : 4c (4 pistes)",
                "49": "EBU R 123 : 16c (16 pistes)", "50": "EBU R 123 : 16d (16 pistes)", "52": "EBU R 123 : 16f (16 pistes)"}
AS11_FIELDS = ("series", "programme", "episode", "production", "synopsis", "originator", "distributor", "copyright_year", "language",
               "contact_email", "contact_phone")
DCI_RATE = 250_000_000                    # débit maximal d'une image DCP 2K
AVID_VC3 = {"avid_dnxhd120": {24: "115M", 25: "120M", 30: "145M"}, "avid_dnxhd185x": {24: "175M", 25: "185M", 30: "220M"},
            "avid_dnxhd36": {24: "36M", 25: "36M", 30: "45M"}}
LUT = "dci.cube"
# Paramètres JPEG 2000 du cinéma 2K (ISO/IEC 15444-1 Amd 1). Pas « -cinema2K » : figé à 24 images/s, il dépasse la limite à 25.
DCI_J2K = ["-n", "6", "-c", "[256,256],[256,256],[256,256],[256,256],[256,256],[128,128]", "-b", "32,32", "-p", "CPRL", "-I",
           "-mct", "1", "-TP", "C", "-GuardBits", "1", "-TLM"]


class MasterError(ValueError):
    """Source impossible à livrer dans ce format : raison lisible."""


def rate_of(info: dict) -> Fraction:
    v = video(info)
    for key in ("avg_frame_rate", "r_frame_rate"):
        try:
            r = Fraction(str(v.get(key)))
        except (ValueError, ZeroDivisionError):
            continue
        if r > 0:
            return min((*RATES, *FAST), key=lambda x: abs(x - r)) if any(abs(x - r) < Fraction(1, 200) for x in (*RATES, *FAST)) else r
    raise MasterError("cadence de la vidéo inconnue")


def video(info: dict) -> dict:
    v = next((s for s in info.get("streams") or [] if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")), None)
    if v is None:
        raise MasterError("ce média ne contient pas de vidéo")
    if v.get("color_transfer") in ("smpte2084", "arib-std-b67"):
        raise MasterError("source HDR : placez d'abord une brique « Conversion » (HDR vers SDR)")
    return v


def interlaced(v: dict) -> bool:
    return v.get("field_order") in ("tt", "bb", "tb", "bt")


def _half(r: Fraction) -> Fraction:
    return r / 2 if r in FAST else r


def delivery_rate(fmt: str, o: dict, info: dict) -> Fraction:
    """Cadence livrée. Source 50/60 images/s : ramenée à 25/30, ou entrelacée ; jamais d'image inventée."""
    r = rate_of(info)
    if fmt == "imf" and r in FAST:
        return r
    r = _half(r)
    if r not in RATES:
        raise MasterError(f"cadence {float(r):g} images/s non prévue par ce format : placez d'abord une brique « Conversion »")
    if fmt == "as11_dpp" and r != 25:
        raise MasterError("AS-11 UK DPP : la source doit être à 25 ou 50 images/s")
    if fmt == "dcp":
        return Fraction(24) if o.get("dcp_fps") == "24" else Fraction(round(r))
    return r


def _is_interlaced_output(fmt: str, o: dict, info: dict, r: Fraction) -> bool:
    if fmt == "as11_dpp":
        return True
    if fmt in ("imf", "dcp", "j2k", "avid_dnxhd36") or r in (RATES[0], RATES[1], RATES[4]):
        return False
    scan = o.get("scan") or "auto"
    return scan == "interlaced" or (scan == "auto" and interlaced(video(info)))


def _matrix(v: dict) -> str:
    known = {"bt709": "bt709", "smpte170m": "bt601", "bt470bg": "bt601", "bt2020nc": "bt2020", "bt2020_ncl": "bt2020"}
    return known.get(v.get("color_space")) or ("bt601" if (v.get("height") or 0) <= 576 else "bt709")


def video_filters(info: dict, w: int, h: int, r: Fraction, inter: bool, pix: str, coded_w: int | None = None) -> list[str]:
    """Image livrée : désentrelacement ou entrelacement s'il le faut, taille (bandes noires, jamais d'étirement), niveaux et BT.709."""
    v, src = video(info), rate_of(info)
    if v.get("color_primaries") == "bt2020":
        raise MasterError("source BT.2020 : placez d'abord une brique « Conversion » (BT.709)")
    out, laced = [], interlaced(v)
    sar = str(v.get("sample_aspect_ratio") or "1:1")
    same = v.get("width") == w and v.get("height") == h and sar in ("1:1", "0:1", "N/A")
    conv = f"in_color_matrix={_matrix(v)}:out_color_matrix=bt709:out_range=tv:flags=lanczos+accurate_rnd+full_chroma_int"
    fit = [f"scale=w=iw*sar:h=ih:{conv}", f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos+accurate_rnd",
           f"pad={w}:{h}:-1:-1", "setsar=1"] if not same else [f"scale={conv}"]
    keep_fields = laced and inter and same and src == r
    if keep_fields:
        if v.get("field_order") in ("bb", "tb"):
            out.append("fieldorder=tff")
        out.append(f"scale=interl=1:{conv}")
    else:
        if laced:
            out.append(f"bwdif=mode={'send_field' if inter else 'send_frame'}")
        out += fit
        fields = src * 2 if laced else src
        if inter and fields >= r * 2 - Fraction(1, 100):
            out += [f"fps={r * 2}", "tinterlace=interleave_top"]
        elif src != r and not (fields == r * 2 and laced):
            base = src if r in FAST else _half(src)
            if base != src:                                       # 50/60 images/s : une image sur deux
                out.append(f"fps={base}")
            if base != r:
                out.append(f"setpts=N/({r})/TB" if abs(base - r) < 2 else f"fps={r}")
    if coded_w and coded_w != w:
        out += [f"scale={coded_w}:{h}:interl={int(inter)}:flags=lanczos+accurate_rnd", "setsar=4/3"]
    out += ["setfield=tff" if inter else "setfield=prog", f"format={pix}",
            "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709", f"fps={r}", "tpad=stop_mode=clone:stop_duration=5"]
    return out


def speed(info: dict, r: Fraction) -> Fraction:
    """Vitesse du son : 1, sauf quand toutes les images sont gardées à une cadence voisine (cinéma : 25 → 24, 23,976 → 24)."""
    src = rate_of(info)
    src = src if r in FAST else _half(src)
    return r / src if src != r and abs(src - r) < 2 else Fraction(1)


def frame_count(info: dict, r: Fraction, seconds: float) -> int:
    n = math.floor(seconds * float(r / speed(info, r)) + 0.001)
    if n < 1:
        raise MasterError("durée de la vidéo inconnue ou nulle")
    return n


def channels(info: dict) -> list[tuple[int, int]]:
    """Canaux son dans l'ordre : (piste, canal)."""
    audio = [s for s in info.get("streams") or [] if s.get("codec_type") == "audio"]
    return [(i, c) for i, s in enumerate(audio) for c in range(int(s.get("channels") or 0))]


def track_count(wanted: str, available: int, tracks: tuple[int, ...] = (2, 4, 8, 16)) -> int:
    if str(wanted) in {str(t) for t in tracks}:
        return int(wanted)
    return next((t for t in tracks if t >= available), tracks[-1])


def audio_graph(info: dict, wanted: list[tuple[int, int] | None], frames: int, r: Fraction, names: list[str]) -> tuple[str, list[str]]:
    """Chaque canal demandé → un WAV mono 24 bits 48 kHz, exactement de la durée de l'image (silence si None)."""
    tempo, samples = speed(info, r), round(frames * 48000 / r)
    end = f"apad=whole_len={samples},atrim=end_sample={samples},asetpts=N/SR/TB"
    parts, maps, uses = [], [], {}
    for k, ch in enumerate(wanted):
        if ch is None:
            parts.append(f"anullsrc=r=48000:cl=mono,atrim=end_sample={samples}[w{k}]")
        else:
            uses.setdefault(ch[0], []).append((k, ch[1]))
    for stream, users in uses.items():
        labels = "".join(f"[s{k}]" for k, _ in users)
        slow = f",atempo={float(tempo):.9f}" if tempo != 1 else ""
        parts.append(f"[0:a:{stream}]aresample=48000:resampler=soxr:async=1:first_pts=0,aformat=sample_fmts=dbl{slow},asplit={len(users)}{labels}"
                     .replace(":resampler=soxr", ""))
        parts += [f"[s{k}]pan=mono|c0=c{c},{end}[w{k}]" for k, c in users]
    for k, name in enumerate(names):
        maps += ["-map", f"[w{k}]", "-c:a", "pcm_s24le", "-rf64", "auto", "-f", "wav", name]
    return ";".join(parts), maps


def _ff(src: str) -> list[str]:
    return ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", "-i", src]


def _rate_arg(r: Fraction) -> str:
    return str(r.numerator) if r.denominator == 1 else f"{r.numerator}/{r.denominator}"


def _clean(text: str, limit: int = 127) -> str:
    return " ".join(str(text or "").split())[:limit]


def cube(n: int = 65) -> str:
    """LUT BT.709 (écran, gamma 2,4) → X'Y'Z' DCI (gamma 2,6, blanc à 48 cd/m² sur 52,37), en SMPTE ST 428-1. FFmpeg écrit
    les plans dans l'ordre V, B, R : X, Y et Z y sont rangés pour sortir dans l'ordre X, Y, Z."""
    m = ((.4123907993, .3575843394, .1804807884), (.2126390059, .7151686788, .0721923154), (.0193308187, .1191947798, .9505321522))
    lin = [(i / (n - 1)) ** 2.4 for i in range(n)]
    lines = [f"LUT_3D_SIZE {n}"]
    for b in lin:
        for g in lin:
            for red in lin:
                x, y, z = ((48 / 52.37 * (c[0] * red + c[1] * g + c[2] * b)) ** (1 / 2.6) for c in m)
                lines.append(f"{z:.7f} {x:.7f} {y:.7f}")
    return "\n".join(lines) + "\n"


def as11_files(o: dict, frames: int, tc: str) -> dict[str, str]:
    length = f"{frames // 90000:02d}:{frames // 1500 % 60:02d}:{frames // 25 % 60:02d}:{frames % 25:02d}"
    f = {k: _clean(o.get(k), 250 if k == "synopsis" else 127) for k in AS11_FIELDS}
    lang = f["language"] or "zxx"
    core = {"SeriesTitle": f["series"] or f["programme"], "ProgrammeTitle": f["programme"], "EpisodeTitleNumber": f["episode"] or f["programme"],
            "ShimName": "UK DPP HD", "ShimVersion": "1.1", "AudioTrackLayout": o.get("audio_layout") or "3",
            "PrimaryAudioLanguage": lang, "ClosedCaptionsPresent": "false"}
    dpp = {"ProductionNumber": f["production"] or "0", "Synopsis": f["synopsis"] or f["programme"], "Originator": f["originator"],
           "CopyrightYear": f["copyright_year"], "Distributor": f["distributor"], "PictureRatio": "16/9", "ThreeD": "false",
           "ProductPlacement": "true" if o.get("product_placement") else "false", "PSEPass": "2",
           "SecondaryAudioLanguage": "zxx", "TertiaryAudioLanguage": "zxx", "AudioLoudnessStandard": "1" if o.get("r128", True) else "0",
           "LineUpStart": tc, "IdentClockStart": tc, "TotalNumberOfParts": "1", "TotalProgrammeDuration": length,
           "AudioDescriptionPresent": "false", "OpenCaptionsPresent": "false", "SigningPresent": "1",
           "CompletionDate": o.get("date") or "2000-01-01", "TextlessElementsExist": "false", "ProgrammeHasText": "false",
           "ContactEmail": f["contact_email"], "ContactTelephoneNumber": f["contact_phone"]}
    text = lambda d: "".join(f"{k}: {v}\n" for k, v in d.items() if v)                                       # noqa: E731
    return {"core.txt": text(core), "dpp.txt": text(dpp), "segments.txt": f"1/1 {tc} {length}\n"}


def _j2k_step(info, src, w, h, r, pix, raw, profile, bits, max_bytes, seconds_frames, extra=(), interlace=False) -> dict:
    chain = [*video_filters(info, w, h, r, interlace, pix), *extra]
    comps = raw.split(",")[2]
    samples = {"422": 2, "444": 3}["422" if "2x1" in raw else "444"]
    return {"kind": "j2k", "out": "j2k", "raw": raw, "profile": profile, "max_bytes": max_bytes, "frame_bytes": w * h * samples * 2,
            # OpenJPEG compte 4:2:2 comme trois composantes entières : taux doublé pour viser la taille permise.
            "ratio": max(1.0, w * h * int(comps) * bits / 8 / max_bytes * (1.96 if samples == 2 else 1.0) * 1.005),
            "ffmpeg": [*_ff(src), "-map", "0:v:0", "-vf", ",".join(chain), "-frames:v", str(seconds_frames), "-f", "rawvideo", "pipe:1"]}


def plan(o: dict, info: dict, src: str, seconds: float) -> dict:
    """{"steps", "files" (fichiers texte à écrire), "frames", "outputs" (motifs des fichiers à garder), "size"}."""
    fmt = o["format"]
    family = FORMATS[fmt][1]
    r = delivery_rate(fmt, o, info)
    frames = frame_count(info, r, seconds)
    inter = _is_interlaced_output(fmt, o, info, r)
    found = channels(info)
    title, tc = _clean(o.get("title")) or "Theia", o.get("tc") or "00:00:00:00"
    if family == "dcp":
        return _dcp(o, info, src, r, frames, found, title)
    if family == "imf":
        return _imf(o, info, src, r, frames, found, title, tc)
    n = (4 if (o.get("audio_layout") or "3") in ("3", "28", "29") else 16) if family == "as11" else track_count(o.get("tracks") or "auto", len(found))
    if len(found) > n and family == "as11":
        found = found[:n]
    wavs = [f"son{k:02d}.wav" for k in range(n)]
    graph, maps = audio_graph(info, [found[k] if k < len(found) else None for k in range(n)], frames, r, wavs)
    waves = [x for name in wavs for x in ("--wave", name)]
    files: dict = {}
    steps: list[dict] = []
    i = "i" if inter else "p"
    kind = {"avci100": "avci100", "avid_avci100": "avci100", "as11_dpp": "avci100", "avci50": "avci50"}.get(fmt)
    if kind:
        cls, pix, coded = ("100", "yuv422p10le", 1920) if kind == "avci100" else ("50", "yuv420p10le", 1440)
        flags = ["-flags", "+ildct+ilme", "-x264-params", "tff=1"] if inter else []
        vf = ",".join(video_filters(info, 1920, 1080, r, inter, pix, coded))
        venc = ["-c:v", "libx264", "-avcintra-class", cls, *flags, "-f", "h264", "image.h264"]
        essence, name = ["--ps-avcihead", f"--{kind}_1080{i}", "image.h264"], "image.h264"
    elif fmt == "j2k":
        level = 2 if r <= 30 else 4
        steps.append(_j2k_step(info, src, 1920, 1080, r, "yuv422p10le", "1920,1080,3,10,u@1x1:2x1:2x1",
                               ["-IMF", f"2K,mainlevel={level},sublevel={level // 2},framerate={math.ceil(r)}"], 10,
                               int(200e6 * (level // 2) / 8 / r), frames))
        essence, name, venc, vf = ["--j2c_cdci", "j2k/%07d.j2c"], "j2k", None, None
    else:                                                     # DNxHD pour Avid
        bits = AVID_VC3[fmt][round(r)]
        ten = fmt == "avid_dnxhd185x"
        cid = {("avid_dnxhd120", True): "1242", ("avid_dnxhd120", False): "1237", ("avid_dnxhd185x", True): "1241",
               ("avid_dnxhd185x", False): "1235", ("avid_dnxhd36", False): "1253"}[(fmt, inter)]
        vf = ",".join(video_filters(info, 1920, 1080, r, inter, "yuv422p10le" if ten else "yuv422p"))
        venc = ["-c:v", "dnxhd", "-b:v", bits, *(["-flags", "+ildct+ilme"] if inter else []), "-f", "dnxhd", "image.dnxhd"]
        essence, name = [f"--vc3_1080{i}_{cid}", "image.dnxhd"], "image.dnxhd"
    if venc:
        steps.append({"kind": "run", "frames": frames, "argv": [*_ff(src), "-filter_complex", f"[0:v:0]{vf}[v];{graph}", "-map", "[v]",
                                                                "-frames:v", str(frames), *venc, *maps]})
    else:
        steps.append({"kind": "run", "argv": [*_ff(src), "-filter_complex", graph, *maps]})
    head = ["raw2bmx", "-f", _rate_arg(r), "-y", tc, "--clip", title]
    if family == "avid":
        files_out = "OPAtom"
        steps.append({"kind": "run", "mkdir": files_out, "remove": [name, *wavs],
                      "argv": [*head, "-t", "avid", *(["--project", _clean(o["project"])] if o.get("project") else []), "--tape", title[:32],
                               "-o", f"{files_out}/{file_stem(title)}_{uuid.uuid4().hex[:6]}_", *essence, *waves]})
        return {"steps": steps, "files": files, "frames": frames, "folder": files_out, "interlaced": inter, "rate": float(r), "tracks": n}
    if family == "as11":
        files.update(as11_files(o, frames, tc))
        head += ["-t", "as11op1a", "--dm-file", "as11", "core.txt", "--dm-file", "dpp", "dpp.txt", "--seg", "segments.txt"]
    else:
        head += ["-t", "op1a"]
    steps.append({"kind": "run", "remove": [name, *wavs], "argv": [*head, "-o", "maitre.mxf", *essence, *waves]})
    return {"steps": steps, "files": files, "frames": frames, "file": "maitre.mxf", "interlaced": inter, "rate": float(r), "tracks": n}


def file_stem(text: str) -> str:
    """Nom sans accent ni espace, admis par Avid, les serveurs de cinéma et tous les systèmes de fichiers."""
    import unicodedata
    plain = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9-]+", "_", plain).strip("_")[:60] or "Theia"


def _umid(ident: str) -> str:
    """Identifiant de paquet MXF dont le numéro de matière est l'UUID de la piste (SMPTE ST 2067-2)."""
    return "060a2b340101010501010f2013000000" + uuid.UUID(ident).hex


def _imf(o, info, src, r, frames, found, title, tc) -> dict:
    level = 2 if r <= 30 else 4
    video_id, audio_id = str(uuid.uuid4()), str(uuid.uuid4())
    surround = len(found) >= 6
    lang = _clean(o.get("language")) or "fr"
    order = [0, 1, 2, 3, 4, 5] if surround else [0, 1]
    wanted = [(found[k] if k < len(found) else (found[0] if len(found) == 1 else None)) for k in order]
    graph, maps = audio_graph(info, wanted, frames, r, [f"son{k}.wav" for k in range(len(order))])
    group = "sg51" if surround else "sgST"
    names = ("chL", "chR", "chC", "chLFE", "chLs", "chRs") if surround else ("chL", "chR")
    labels = "0\n" + "".join(f"{c}, chan={k}\n" for k, c in enumerate(names)) \
        + f'{group}, id=sg1, lang={lang}, MCATitle="{title}", MCATitleVersion="OV", MCAAudioContentKind="PRM", MCAAudioElementKind="FCMP"\n'
    steps = [_j2k_step(info, src, 1920, 1080, r, "yuv422p10le", "1920,1080,3,10,u@1x1:2x1:2x1",
                       ["-IMF", f"2K,mainlevel={level},sublevel={level // 2},framerate={math.ceil(r)}"], 10, int(200e6 * (level // 2) / 8 / r), frames),
             {"kind": "run", "argv": [*_ff(src), "-filter_complex", graph, *maps]},
             {"kind": "run", "mkdir": "IMF", "remove": ["j2k"],
              "argv": ["raw2bmx", "-t", "imf", "-f", _rate_arg(r), "--clip", title, "--fp-uid", _umid(video_id), "-o", f"IMF/{video_id}.mxf",
                       "--transfer-ch", "bt709", "--coding-eq", "bt709", "--color-prim", "bt709", "--frame-layout", "fullframe",
                       "--black-level", "64", "--white-level", "940", "--color-range", "897", "--j2c_cdci", "j2k/%07d.j2c"]},
             {"kind": "run", "remove": [f"son{k}.wav" for k in range(len(order))],
              "argv": ["raw2bmx", "-t", "imf", "-f", _rate_arg(r), "--clip", title, "--fp-uid", _umid(audio_id), "-o", f"IMF/{audio_id}.mxf",
                       "--track-map", ",".join(str(k) for k in range(len(order))), "--track-mca-labels", "x", "labels.txt",
                       *[x for k in range(len(order)) for x in ("--wave", f"son{k}.wav")]]},
             {"kind": "imf", "folder": "IMF", "video": video_id, "audio": audio_id, "title": title, "rate": [r.numerator, r.denominator],
              "frames": frames, "kind_of": o.get("content_kind") or "feature", "tc": tc, "issuer": _clean(o.get("issuer")) or "Theia", "date": o.get("now")}]
    return {"steps": steps, "files": {"labels.txt": labels}, "frames": frames, "folder": "IMF", "interlaced": False, "rate": float(r), "tracks": len(order)}


def _dcp(o, info, src, r, frames, found, title) -> dict:
    _, w, h = DCP_SIZES[o.get("dcp_size") or "flat"]
    video_id, audio_id = str(uuid.uuid4()), str(uuid.uuid4())
    if len(found) >= 6:
        wanted = [found[k] for k in range(6)]
    elif len(found) == 1:                                       # mono : au centre, comme en salle
        wanted = [None, None, found[0], None, None, None]
    else:
        wanted = [*found[:2], *[None] * (6 - len(found[:2]))]
    graph, maps = audio_graph(info, wanted, frames, r, [f"son{k}.wav" for k in range(6)])
    limit = int(DCI_RATE / 8 / r)
    step = _j2k_step(info, src, w, h, r, "yuv444p12le", f"{w},{h},3,12,u@1x1:1x1:1x1", DCI_J2K, 12, limit, frames,
                     ["scale=in_color_matrix=bt709:in_range=tv:flags=accurate_rnd+full_chroma_int", "format=gbrpf32le",
                      f"lut3d=file={LUT}:interp=tetrahedral", "format=gbrp12le"])
    # Profil « cinéma 2K » (Rsiz 3) inscrit une fois ses paramètres respectés ; chaque composante : 80 % du débit au plus.
    step.update(rsiz=3, max_component=int(limit * .8))
    fps = str(r.numerator)
    steps = [step, {"kind": "run", "argv": [*_ff(src), "-filter_complex", graph, *maps]},
             {"kind": "run", "mkdir": "DCP", "remove": ["j2k"], "argv": ["asdcp-wrap", "-L", "-p", fps, "-a", video_id, "j2k", f"DCP/{video_id}.mxf"]},
             {"kind": "run", "remove": [f"son{k}.wav" for k in range(6)],
              "argv": ["asdcp-wrap", "-L", "-p", fps, "-a", audio_id, "-m", "51(L,R,C,LFE,Ls,Rs)", "-g", _clean(o.get("language")) or "fr",
                       *[f"son{k}.wav" for k in range(6)], f"DCP/{audio_id}.mxf"]},
             {"kind": "dcp", "folder": "DCP", "video": video_id, "audio": audio_id, "title": title, "rate": [r.numerator, 1], "frames": frames,
              "size": [w, h], "kind_of": o.get("content_kind") or "feature", "language": _clean(o.get("language")) or "fr",
              "issuer": _clean(o.get("issuer")) or "Theia", "date": o.get("now")}]
    return {"steps": steps, "files": {LUT: "cube"}, "frames": frames, "folder": "DCP", "interlaced": False, "rate": float(r), "tracks": 6}


def needed_bytes(fmt: str, frames: int, rate: float, tracks: int) -> int:
    """Place de travail à prévoir (essence intermédiaire et fichier final), en octets."""
    mbps = {"avci100": 115, "avci50": 58, "as11_dpp": 115, "avid_avci100": 115, "avid_dnxhd120": 145, "avid_dnxhd185x": 220, "avid_dnxhd36": 45,
            "j2k": 200, "imf": 400 if rate > 30 else 200, "dcp": 250}[fmt]
    return int(frames / rate * (mbps * 1e6 / 8 + tracks * 144_000) * 2.1)

