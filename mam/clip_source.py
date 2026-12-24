"""Extrait d'un enregistrement MPEG-TS / PS (ingest, MXL, .mpg) : recherche exacte.

Ces formats n'ont pas d'index : FFmpeg (« -ss ») tombe au milieu d'un groupe d'images et l'image de l'extrait ne commence
qu'à l'image clé suivante (jusqu'à plusieurs secondes perdues, image et son décalés). La partie utile est donc d'abord
recopiée telle quelle (aucun réencodage) dans un Matroska, qui a un index ; l'extrait est ensuite lu dedans."""
from __future__ import annotations

import logging
import os

log = logging.getLogger("mam.clip")
FORMATS = {"mpegts", "mpeg"}
BEFORE, AFTER = 30.0, 3.0            # marge recopiée : une image clé au moins avant l'extrait


def copy_args(src: str, dst: str, start: float, end: float) -> list[str]:
    """Horodatages d'origine gardés (-copyts) : la place exacte de la partie recopiée se lit dans le fichier obtenu."""
    return ["-copyts", *(["-ss", f"{start:.3f}"] if start else []), "-to", f"{end:.3f}", "-i", src, "-map", "0:v?", "-map", "0:a?",
            "-c", "copy", "-f", "matroska", dst]


def prepare(src: str, clip, run, probe, seen=lambda path: path) -> list[float]:
    """Remplace au besoin `src` (copie de travail) par sa partie utile ; renvoie l'extrait [début, fin] dans le nouveau
    fichier. `run(arguments)` lance FFmpeg ; `seen` : chemin vu par FFmpeg. En cas d'échec : source et extrait inchangés."""
    a, b = float(clip[0]), float(clip[1])
    out = os.path.join(os.path.dirname(src), "partie.mkv")
    try:
        fmt = probe(src).get("format") or {}
        names = set(str(fmt.get("format_name") or "").split(","))
        if not names & FORMATS:
            return [a, b]
        start = max(0.0, a - BEFORE)
        run(copy_args(seen(src), seen(out), start, b + AFTER))
        info = probe(out)
        if not any(s.get("codec_type") == "video" for s in info.get("streams") or []):
            raise ValueError("aucune image dans la partie recopiée")
        origin = float((info.get("format") or {}).get("start_time") or 0) - float(fmt.get("start_time") or 0)
        os.replace(out, src)                         # la copie partagée du cache (autre lien du même fichier) reste intacte
        return [max(0.0, a - origin), max(0.0, b - origin)]
    except Exception as exc:
        if type(exc).__name__ in ("LauncherBusy", "LauncherUnavailable", "LauncherError", "Retry", "Cancelled", "JobFailed", "FFmpegTimeout"):
            raise                                    # attente, annulation : l'appelant sait les reprendre
        log.warning("extrait d'un flux sans index : recherche directe, moins précise", extra={
            "event": "clip_prepare_failed", "error": " ".join(str(exc).split())[:300]})
        if os.path.exists(out):
            os.remove(out)
        return [a, b]
