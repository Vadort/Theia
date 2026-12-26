"""Lecture des métadonnées d'un fichier média avec ffprobe."""
import json
import re
import subprocess


class ProbeError(Exception):
    """ffprobe ne sait pas lire le fichier (erreur définitive)."""


class ProbeTimeout(Exception):
    """ffprobe a dépassé le délai (erreur pouvant être retentée)."""


def run_ffprobe(path: str, timeout: int) -> dict:
    """ffprobe sur un fichier local ou une URL signée du stockage objet (lecture partielle, sans copie).
    Arguments séparés, sans shell ; protocoles limités à la source attendue ; l'URL (secret : signature)
    n'apparaît jamais dans les messages d'erreur."""
    remote = path.startswith(("http://", "https://"))
    # « file: » : un nom contenant « : » n'est jamais pris pour un protocole.
    source = path if remote else (path if path.startswith("file:") else f"file:{path}")
    whitelist = "http,https,tcp,tls,crypto" if remote else "file"
    cmd = ["ffprobe", "-v", "error", "-protocol_whitelist", whitelist, *(["-rw_timeout", "15000000"] if remote else []),
           "-print_format", "json", "-show_format", "-show_streams", source]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ProbeTimeout(f"ffprobe a dépassé {timeout} s") from exc
    if proc.returncode != 0:
        message = proc.stderr.decode(errors="replace")
        if remote:
            message = message.replace(path, "<stockage objet>").replace(path.split("?", 1)[0], "<stockage objet>")
            message = re.sub(r"https?://\S+", "<stockage objet>", message)
        raise ProbeError(message.strip()[:500] or "ffprobe a échoué")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ProbeError("sortie ffprobe illisible") from exc


def teletext_pages(path: str, timeout: int = 60) -> list[tuple[str, int]]:
    """Pages de sous-titres (langue, numéro) annoncées par le premier flux Teletext d'un fichier local ; [] : non annoncées."""
    try:
        proc = subprocess.run(["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-show_data", "-print_format", "json",
                               "-show_entries", "stream=codec_name,extradata:stream_tags=language", "-select_streams", "s", f"file:{path}"],
                              capture_output=True, timeout=timeout, check=False)
        stream = next(s for s in json.loads(proc.stdout).get("streams") or [] if s.get("codec_name") == "dvb_teletext")
    except (subprocess.TimeoutExpired, json.JSONDecodeError, StopIteration):
        return []
    return parse_teletext_pages(str(stream.get("extradata") or ""), str((stream.get("tags") or {}).get("language") or ""))


def parse_teletext_pages(dump: str, languages: str) -> list[tuple[str, int]]:
    """Descripteur Teletext (EN 300 468, 6.2.43) : deux octets par page, type (5 bits) et magazine (3 bits), puis numéro. Types gardés : 2 et 5
    (sous-titres, sous-titres pour sourds et malentendants) ; la page d'accueil et les programmes n'en sont pas."""
    raw = "".join(m.group(1).replace(" ", "") for m in re.finditer(r"^[0-9a-f]{8}: ((?:[0-9a-f]{2,4} )+)", dump, re.M))
    names, out = languages.split(","), []
    for i in range(0, len(raw) - 3, 4):
        head, page = int(raw[i:i + 2], 16), raw[i + 2:i + 4]
        if head >> 3 in (2, 5) and page.isdigit():
            lang = names[i // 4].strip() if i // 4 < len(names) else ""
            out.append((lang, ((head & 7) or 8) * 100 + int(page)))
    return out


IMAGE_FORMATS = ("image2", "_pipe", "gif", "webp")


def _float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def summarize(probe: dict) -> tuple[str, float | None, dict]:
    """Renvoie (type détecté, durée en secondes ou None, métadonnées à stocker)."""
    fmt = probe.get("format", {})
    streams = probe.get("streams", [])
    format_name = fmt.get("format_name", "")
    videos = [s for s in streams if s.get("codec_type") == "video"
              and not s.get("disposition", {}).get("attached_pic")]
    audios = [s for s in streams if s.get("codec_type") == "audio"]

    if videos and any(tag in format_name for tag in IMAGE_FORMATS) and not audios:
        kind = "image"
    elif videos:
        kind = "video"
    elif audios:
        kind = "audio"
    else:
        kind = "unknown"

    duration = _float(fmt.get("duration")) if kind in ("video", "audio") else None
    start = _float(fmt.get("start_time")) if duration else None      # premier instant du fichier (MPEG-TS : rarement 0), pour TAMS
    # r_frame_rate : cadence (timecode SMPTE du lecteur) ; field_order : entrelacement (1080i).
    keep = ("codec_type", "codec_name", "width", "height", "sample_rate", "channels", "bit_rate", "r_frame_rate",
            "field_order", "pix_fmt", "profile")
    metadata = {
        "detected_kind": kind,
        "format_name": format_name,
        "bit_rate": _float(fmt.get("bit_rate")),
        "streams": [{k: s[k] for k in keep if k in s} for s in streams],
        **({"start_time": start} if start else {}),
    }
    return kind, duration, metadata
