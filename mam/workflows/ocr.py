"""Brique « Texte à l'image (OCR) » : textes incrustés (synthés, titres, noms, cartons) lus par Tesseract (Apache-2.0).

1. FFmpeg (conteneur de job, sur le worker) extrait des images : une toutes les N secondes, ou une par changement de
   plan ; zone choisie (tiers bas : synthés), mise à l'échelle, niveaux de gris ;
2. Tesseract lit chaque image sur le CPU du worker (un fil, pas de GPU) : mots gardés au-delà de la confiance minimale ;
3. textes identiques consécutifs fusionnés en passages {début, fin, texte} : marqueurs du lecteur, champ de
   métadonnées (recherche), variables du workflow.
"""
from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import unicodedata

from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.models import AssetMarker, Folder, WorkflowRun
from mam.permissions import Right
from mam.workflows import media
from mam.workflows.bricks import (ACTIONS, Brick, BrickError, BrickInvalid, Param, StepContext, _check_right,
                                  _require_asset)
from mam.workflows.media_bricks import await_job, source_file

LANGUAGES = {"fra+eng": "Français et anglais", "fra": "Français", "eng": "Anglais"}
MODES = {"interval": "Une image toutes les N secondes", "scenes": "Une image par changement de plan"}
ZONES = {"full": "Image entière", "bottom": "Tiers bas (synthés, sous-titres incrustés)", "top": "Tiers haut",
         "center": "Centre"}
TARGETS = {"none": "Variables seulement", "player": "Marqueurs du lecteur", "field": "Un champ de métadonnées (texte)",
           "both": "Marqueurs et champ"}
MAX_FRAMES = 1500
FRAME_TIMEOUT = 60
MAX_TEXT = 100_000
_CROPS = {"full": None, "bottom": "crop=iw:ih/3:0:ih*2/3", "top": "crop=iw:ih/3:0:0", "center": "crop=iw*0.8:ih/2:iw*0.1:ih/4"}


def ocr_args(src: str, work: str, o: dict, threads: int = 2) -> list[str]:
    """Extraction des images à lire (frames/f000001.png…) et de leurs instants (frames.txt)."""
    chain = [f"fps=1/{o['interval']:g}" if o["mode"] == "interval"
             else f"select='eq(n\\,0)+gt(scene\\,{o['threshold'] / 100:.3f})'"]
    if crop := _CROPS[o["zone"]]:
        chain.append(crop)
    chain += ["scale='min(1920,iw*2)':-2", "format=gray", f"metadata=mode=print:file={work}/frames.txt"]
    # Changements de plan : une vidéo fixe ne donne qu'une image, et la surveillance arrêtait à tort un job sans avancement.
    # Une première sortie sans fichier, simple recopie du flux, le fait avancer (aucun décodage en plus).
    beat = [] if o["mode"] == "interval" else ["-map", "0:v:0", "-c:v", "copy", "-f", "null", "-"]
    return ["-i", src, *beat, "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", ",".join(chain), "-fps_mode", "vfr",
            "-frames:v", str(MAX_FRAMES), "-threads", str(max(1, threads)), f"{work}/frames/f%06d.png"]


def fit_interval(interval: float, duration: float | None) -> float:
    """Écart entre deux images pour lire tout le média avec MAX_FRAMES images au plus : celui demandé, ou plus grand
    si le média est long (sinon la lecture s'arrêtait en silence à la 1 500e image)."""
    if not duration or duration / interval <= MAX_FRAMES:
        return interval
    return math.ceil(duration / MAX_FRAMES * 100) / 100


def frame_times(text: str) -> list[float]:
    return [round(float(m.group(1)), 3) for m in re.finditer(r"pts_time:([0-9.]+)", text or "")]


def parse_tsv(tsv: str, min_conf: float) -> str:
    """Sortie TSV de Tesseract → lignes de texte (mots au-delà de la confiance minimale)."""
    lines: dict[tuple, list[str]] = {}
    for row in (tsv or "").splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12 or cols[0] != "5":
            continue
        try:
            conf = float(cols[10])
        except ValueError:
            continue
        word = cols[11].strip()
        if word and conf >= min_conf and any(c.isalnum() for c in word):     # « | », « — » : bruit
            lines.setdefault((cols[2], cols[3], cols[4]), []).append(word)
    out = []
    for words in lines.values():
        line = " ".join(words)
        if sum(c.isalnum() for c in line) >= 2:          # bruit (« | », « . ») écarté
            out.append(line)
    return "\n".join(out)


def _norm(text: str) -> str:
    t = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "", t)


def merge(times: list[float], texts: list[str], step: float) -> list[dict]:
    """Textes identiques (casse, accents, ponctuation indifférents) d'images consécutives → un passage."""
    out: list[dict] = []
    for i, (t, text) in enumerate(zip(times, texts)):
        end = times[i + 1] if i + 1 < len(times) else t + step
        if not text:
            continue
        if out and _norm(out[-1]["text"]) == _norm(text) and abs(out[-1]["end"] - t) < 0.01:
            out[-1]["end"] = round(end, 3)
            continue
        out.append({"start": round(t, 3), "end": round(end, 3), "text": text})
    return out


def run_tesseract(path: str, langs: str, psm: int = 11) -> str:
    exe = shutil.which("tesseract")
    if exe is None:
        raise FileNotFoundError("Tesseract absent de l'image du transcoder (image mam-media à reconstruire)")
    env = {**os.environ, "OMP_THREAD_LIMIT": "1"}
    r = subprocess.run([exe, path, "stdout", "-l", langs, "--psm", str(psm), "tsv"], capture_output=True, text=True,
                       timeout=FRAME_TIMEOUT, env=env)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "tesseract en échec")[-300:])
    return r.stdout


# --- Brique ---------------------------------------------------------------------------------------------------------

def _choice(params: dict, key: str, default: str, choices: dict, errors: dict) -> str:
    v = params.get(key) or default
    if v not in choices:
        errors[key] = "choix inconnu"
    return v


def _num(params: dict, key: str, default: float, lo: float, hi: float, errors: dict) -> float:
    try:
        v = float(params.get(key, default))
    except (TypeError, ValueError):
        errors[key] = "nombre attendu"
        return default
    if not lo <= v <= hi:
        errors[key] = f"entre {lo:g} et {hi:g}"
    return v


def _validate_ocr(db: Session, principal: Principal, params: dict) -> dict:
    e: dict = {}
    out = {"source": _choice(params, "source", "proxy", media.SOURCES, e),
           "mode": _choice(params, "mode", "interval", MODES, e),
           "interval": _num(params, "interval", 2, 0.5, 60, e),
           "threshold": _num(params, "threshold", 30, 5, 90, e),
           "zone": _choice(params, "zone", "full", ZONES, e),
           "languages": _choice(params, "languages", "fra+eng", LANGUAGES, e),
           "min_conf": _num(params, "min_conf", 60, 0, 100, e),
           "target": _choice(params, "target", "player", TARGETS, e),
           "field": str(params.get("field") or "") or None, "replace": bool(params.get("replace", True))}
    if out["target"] in ("field", "both"):
        from mam.models import MetadataField
        from sqlalchemy import select
        f = db.scalar(select(MetadataField).where(MetadataField.key == out["field"])) if out["field"] else None
        if f is None:
            e["field"] = "choisissez un champ de métadonnées"
    if e:
        raise BrickInvalid(e)
    return out


def _run_ocr(ctx: StepContext) -> dict:
    from sqlalchemy import delete
    asset = _require_asset(ctx)
    folder = ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None
    _check_right(ctx, folder, Right.READ, "le dossier du média")
    p = ctx.params
    if (ctx.output or {}).get("media_job") is None:
        src = source_file(ctx, p.get("source", "proxy"), media_only=True)
        await_job(ctx, "ocr", {"source_key": src["key"], "source_ext": src.get("ext"), **{k: p[k] for k in (
            "mode", "interval", "threshold", "zone", "languages", "min_conf")}}, {"source": src.get("label")})
    job = await_job(ctx, "ocr", {})
    segs = (job.result or {}).get("segments") or []
    offset = float(ctx.clip["tc_in"]) if ctx.clip and not asset.subclip_id else 0.0
    unique: list[str] = []
    for s in segs:
        if s["text"] not in unique:
            unique.append(s["text"])
    text = "\n".join(unique)
    out: dict = {"segments": len(segs), "_port": "found" if segs else "none",
                 "vars": {"found": bool(segs), "count": len(segs), "text": text[:2000],
                          "first": segs[0]["text"].replace("\n", " ")[:300] if segs else ""},
                 "report": {"kind": "ocr", "segments": segs[:2000], "frames": (job.result or {}).get("frames")}}
    target = p.get("target", "player")
    if target in ("player", "both") and segs:
        _check_right(ctx, folder, Right.EDIT, "le dossier du média")
        import uuid
        run = ctx.db.get(WorkflowRun, uuid.UUID(ctx.run_id)) if ctx.run_id else None
        wf_id = run.workflow_id if run else None
        if p.get("replace", True) and wf_id:
            ctx.db.execute(delete(AssetMarker).where(AssetMarker.asset_id == asset.id, AssetMarker.workflow_id == wf_id,
                                                     AssetMarker.kind == "ocr"))
        for s in segs[:500]:
            ctx.db.add(AssetMarker(asset_id=asset.id, tc=s["start"] + offset, duration=round(s["end"] - s["start"], 3),
                                   kind="ocr", label=s["text"].replace("\n", " · ")[:255],
                                   source=(ctx.workflow_name or "")[:255] or None, workflow_id=wf_id))
    if target in ("field", "both") and p.get("field"):
        from mam.workflows.integrations import _write_fields
        out["saved"] = _write_fields(ctx, {p["field"]: (text or "")[:MAX_TEXT]})
    out["message"] = (f"{len(segs)} texte(s) lu(s) sur {(job.result or {}).get('frames', 0)} image(s)" if segs
                      else f"aucun texte lisible sur {(job.result or {}).get('frames', 0)} image(s)")
    if wider := (job.result or {}).get("interval"):
        out["message"] += f" ; média long : une image toutes les {wider:g} s"
    if (cut := (job.result or {}).get("truncated_at")) is not None:
        out["message"] += f" ; lecture arrêtée à {cut:.0f} s ({MAX_FRAMES} plans au plus)"
    return out


OCR_ACTIONS = {
    "media.ocr": (Brick("media.ocr", "action", "Texte à l'image (OCR)",
                        "Lit les textes incrustés dans l'image (synthés, titres, noms, cartons) avec Tesseract, sur le "
                        "CPU du worker : une image toutes les N secondes ou une par plan, zone au choix. Textes posés en "
                        "marqueurs du lecteur et / ou dans un champ (recherchable). Sorties « texte trouvé » / « aucun "
                        "texte ». Indicatif : la qualité dépend de la netteté de l'image.", "search", "Traitements",
                        (Param("source", "choice", "Fichier analysé", default="proxy", choices=media.SOURCES,
                               help="Le proxy suffit le plus souvent (plus rapide) ; l'original pour les petits textes."),
                         Param("mode", "choice", "Images lues", default="interval", choices=MODES),
                         Param("interval", "number", "Une image toutes les (s)", default=2, min=0.5, max=60,
                               when=("mode", ("interval",)),
                               help=f"{MAX_FRAMES} images au plus (environ 10 à 25 min de CPU) : média de plus de "
                                    "50 min à 2 s, images espacées automatiquement pour le lire jusqu'au bout."),
                         Param("threshold", "number", "Sensibilité du changement de plan (%)", default=30, min=5, max=90,
                               when=("mode", ("scenes",))),
                         Param("zone", "choice", "Zone lue", default="full", choices=ZONES),
                         Param("languages", "choice", "Langues", default="fra+eng", choices=LANGUAGES),
                         Param("min_conf", "number", "Confiance minimale par mot (%)", default=60, min=0, max=100),
                         Param("target", "choice", "Poser les textes", default="player", choices=TARGETS),
                         Param("field", "field", "Champ", when=("target", ("field", "both"))),
                         Param("replace", "bool", "Remplacer les marqueurs OCR posés avant par ce workflow", default=True,
                               when=("target", ("player", "both")))),
                        outputs=(("found", "texte trouvé"), ("none", "aucun texte")),
                        produces=(("found", "texte trouvé (oui / non)"), ("count", "passages"), ("text", "textes lus"),
                                  ("first", "premier texte"))),
                  _validate_ocr, _run_ocr),
}
ACTIONS.update(OCR_ACTIONS)


class OcrError(BrickError):
    pass
