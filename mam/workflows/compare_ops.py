"""Comparaison de deux fichiers (brique « Comparer deux fichiers ») : structure, puis image (SSIM, PSNR) image par image, ou
égalité exacte des flux décodés. FFmpeg seul ; aucune décision ici sur les droits ni les fichiers."""
from __future__ import annotations

import os
import re

MODES = {"visual": "Ressemblance de l'image (SSIM, PSNR)", "exact": "Image et son strictement identiques",
         "structure": "Structure seulement (sans décoder)"}
SSIM_WORST = 0.80          # image isolée sous ce seuil : signalée même si la moyenne est bonne (artefact, image perdue)


MATRICES = {"bt709": "bt709", "smpte170m": "smpte170m", "bt470bg": "smpte170m", "bt2020nc": "bt2020nc"}


def _rate(s: dict) -> float:
    for key in ("avg_frame_rate", "r_frame_rate"):
        n, _, d = str(s.get(key) or "0/1").partition("/")
        try:
            if float(n) and float(d or 1):
                return float(n) / float(d or 1)
        except ValueError:
            pass
    return 0.0


def describe(info: dict) -> dict:
    """Ce qui se compare sans décoder."""
    streams = info.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")), None)
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    try:
        duration = float((info.get("format") or {}).get("duration") or 0)
    except ValueError:
        duration = 0.0
    out = {"duration": duration, "channels": sum(int(s.get("channels") or 0) for s in audio), "tracks": len(audio),
           "video": v is not None}
    if v is not None:
        out |= {"width": int(v.get("width") or 0), "height": int(v.get("height") or 0), "fps": round(_rate(v), 3),
                "codec": v.get("codec_name"), "matrix": MATRICES.get(v.get("color_space")), "ten_bits": "10" in str(v.get("pix_fmt") or "") or "12" in str(v.get("pix_fmt") or "")}
    return out


def visual_args(ref: str, other: str, work: str, a: dict, threads: int = 2, b: dict | None = None) -> list[str]:
    """SSIM et PSNR par image, à la taille de la référence ; mesures écrites dans deux fichiers du dossier de travail."""
    pix = "yuv422p10le" if a.get("ten_bits") else "yuv420p"
    # Couleurs ramenées à la même matrice. Étiquette absente d'un côté : celle de l'autre (sinon FFmpeg convertit à tort).
    first, second = a.get("matrix"), (b or {}).get("matrix")
    out = first or second or "bt709"

    def side(own: str | None) -> str:
        return (f"setparams=colorspace={own or out},scale={a['width']}:{a['height']}:flags=bicubic:out_color_matrix={out},format={pix},"
                f"setparams=colorspace={out}:color_primaries=bt709:color_trc=bt709,setsar=1,settb=1/90000,setpts=PTS-STARTPTS")
    graph = (f"[0:v:0]{side(first)},split[r1][r2];[1:v:0]{side(second)},split[c1][c2];"
             f"[c1][r1]ssim=stats_file={os.path.join(work, 'ssim.txt')}:shortest=1[s];"
             f"[c2][r2]psnr=stats_file={os.path.join(work, 'psnr.txt')}:shortest=1[p]")
    return ["-i", ref, "-i", other, "-filter_complex", graph, "-map", "[s]", "-f", "null", "-", "-map", "[p]",
            "-threads", str(max(1, threads)), "-f", "null", "-"]


def hash_args(src: str, dst: str, info: dict, threads: int = 2) -> list[str]:
    """Empreinte MD5 de chaque flux décodé : égale si et seulement si image et son sont identiques."""
    video = ["-map", "0:v:0", "-c:v", "rawvideo"] if info.get("video") else []
    audio = ["-map", "0:a", "-c:a", "pcm_s24le"] if info.get("tracks") else []
    return ["-i", src, *video, *audio, "-fps_mode", "passthrough", "-threads", str(max(1, threads)), "-f", "streamhash", "-hash", "md5", dst]


def _series(text: str, pattern: str) -> list[tuple[int, float]]:
    out = []
    for line in text.splitlines():
        n, v = re.match(r"n:(\d+)", line), re.search(pattern, line)
        if n and v:
            out.append((int(n[1]), 100.0 if v[1] == "inf" else float(v[1])))
    return out


def measures(ssim: str, psnr: str, fps: float) -> dict:
    s, p = _series(ssim, r"All:([\d.]+)"), _series(psnr, r"psnr_avg:([\d.]+|inf)")
    if not s:
        return {}
    worst = min(s, key=lambda x: x[1])
    out = {"frames": len(s), "ssim": round(sum(v for _, v in s) / len(s), 4), "ssim_worst": round(worst[1], 4),
           "worst_at": round((worst[0] - 1) / fps, 2) if fps else 0.0,
           "frames_low": sum(1 for _, v in s if v < SSIM_WORST)}
    if p:
        out["psnr"] = round(sum(v for _, v in p) / len(p), 2)
    return out


def evaluate(a: dict, b: dict, o: dict, m: dict | None = None, hashes: tuple[str, str] | None = None) -> dict:
    """Contrôles, dans l'ordre d'affichage. `a` : référence ; `b` : fichier comparé."""
    checks: list[dict] = []

    def add(key: str, label: str, ok: bool, value, expected) -> None:
        checks.append({"key": key, "label": label, "ok": bool(ok), "value": str(value), "expected": str(expected)})
    gap = abs(a["duration"] - b["duration"])
    add("duration", "Durée", gap <= o["duration_tolerance"], f"{b['duration']:.2f} s", f"{a['duration']:.2f} s ± {o['duration_tolerance']:g} s")
    if a["video"] or b["video"]:
        add("video", "Image", a["video"] == b["video"], "présente" if b["video"] else "absente", "présente" if a["video"] else "absente")
    if a["video"] and b["video"]:
        if o.get("same_size"):
            add("size", "Taille de l'image", (a["width"], a["height"]) == (b["width"], b["height"]), f"{b['width']}x{b['height']}", f"{a['width']}x{a['height']}")
        add("fps", "Cadence", abs(a["fps"] - b["fps"]) < 0.02, f"{b['fps']:g} i/s", f"{a['fps']:g} i/s")
    add("channels", "Canaux son", a["channels"] == b["channels"], b["channels"], a["channels"])
    if o["mode"] == "visual" and a["video"] and b["video"]:
        if m:
            add("ssim", "Ressemblance moyenne (SSIM)", m["ssim"] >= o["ssim_min"], f"{m['ssim']:.4f}", f"≥ {o['ssim_min']:g}")
            add("worst", "Image la plus différente (SSIM)", m["ssim_worst"] >= SSIM_WORST, f"{m['ssim_worst']:.4f} à {m['worst_at']:g} s", f"≥ {SSIM_WORST:g}")
        else:
            add("ssim", "Ressemblance moyenne (SSIM)", False, "non mesurée (cadences différentes)", f"≥ {o['ssim_min']:g}")
    if hashes is not None:
        for i, label in enumerate((["Image décodée"] if a["video"] else []) + (["Son décodé"] if a["tracks"] else [])):
            one, two = ([ln.split("=")[-1] for ln in h.splitlines() if f",{'v' if label.startswith('Image') else 'a'}," in ln] for h in hashes)
            add(f"hash{i}", label, one == two and bool(one), "identique" if one == two and one else "différent", "identique")
    failed = [c for c in checks if not c["ok"]]
    return {"passed": not failed, "checks": checks, "failed": len(failed)}
