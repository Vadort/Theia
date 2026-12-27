"""Briques avancées : analyse, rewrap, timecode, conversion cadence / couleur, incrustation, slate et mire, défauts
(silences, noirs, figés), PSE (indicatif), transcription, regex. Le travail média passe par le service transcoder du
worker (mam.workflows.media / media_ops), jamais par le moteur."""
from __future__ import annotations

import os
import uuid

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from mam import logos
from mam.auth import Principal
from mam.models import Asset, Folder
from mam.permissions import Right, effective_rights
from mam.workflows import media, media_ops
from mam.workflows.bricks import (ACTIONS, TEMPLATE_HELP, Brick, BrickError, BrickInvalid, Param, StepContext, _check_right,
                                  _require_asset, _text_param, render_template, template_errors)
from mam.workflows.media_bricks import DETECT_OPTIONS, await_job, grouped_source, hand_over, safe_name, source_file, with_grouped


def _w(key: str, *values: str) -> tuple:
    return (key, values)


def _templates(params: dict, keys: tuple[str, ...], errors: dict) -> None:
    for k in keys:
        if bad := template_errors(str(params.get(k) or "")):
            errors[k] = "variable inconnue : " + ", ".join(bad)


def _clean(op: str, params: dict, templates: tuple[str, ...] = ()) -> dict:
    errors: dict = {}
    try:
        o = media_ops.clean_op(op, params)
    except media.OptionError as exc:
        errors.update(exc.errors)
        o = {}
    _templates(params, templates + ("filename",), errors)
    if errors:
        raise BrickInvalid(errors)
    out = {k: v for k, v in params.items() if k in {p.key for p in OP_PARAMS[op]}}
    out.update({k: v for k, v in o.items() if k not in ("op", "enc")})
    return out


def _readable(ctx: StepContext, asset: Asset | None) -> bool:
    if asset is None or asset.folder_id is None:
        return False
    return Right.READ in effective_rights(ctx.db, ctx.principal, ctx.db.get(Folder, asset.folder_id))


def find_asset(ctx: StepContext, ref: str) -> Asset:
    """Média désigné par son ID court ou son identifiant complet, lisible par le propriétaire du workflow."""
    ref = (ref or "").strip()
    cond = [Asset.code == ref.upper()]
    try:
        cond.append(Asset.id == uuid.UUID(ref))
    except ValueError:
        pass
    asset = ctx.db.scalar(select(Asset).where(or_(*cond)))
    if not _readable(ctx, asset):
        raise BrickError(f"média « {ref} » introuvable ou illisible pour le propriétaire du workflow")
    return asset


def _run_op(ctx: StepContext, op: str) -> dict:
    """Brique d'un traitement FFmpeg (media_ops) : travail confié au worker, fichier produit en sortie."""
    o = media_ops.clean_op(op, ctx.params)
    asset = ctx.asset
    if (ctx.output or {}).get("media_job") is None:
        needs_source = not (op == "slate" and o["mode"] != "prepend")
        src = None
        if needs_source:
            asset = _require_asset(ctx)
            _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.READ, "le dossier du média")
            src = grouped_source(ctx, o["source"]) or source_file(ctx, o["source"], media_only=True)
        _, ext, _ = media_ops.output_of(o, (src or {}).get("ext"))
        stem_default = os.path.splitext((asset.filename or asset.title) if asset else "slate")[0] + {
            "rewrap": "", "timecode": "", "convert": "_conv", "overlay": "_incrust", "slate": "_slate", "pse": "",
            "audiomap": "_audio", "upscale": "_agrandi", "downscale": "_reduit"}[op]
        stem = render_template(ctx.params.get("filename") or "", ctx) or stem_default
        texts = {}
        if op == "overlay":
            texts["text"] = render_template(o["text"], ctx)
        if op == "slate":
            texts["lines"] = render_template(o["lines"], ctx)
        if op == "timecode" and o["mode"] == "set":
            texts["timecode"] = render_template(o["timecode"], ctx).strip()
            if not media_ops.TC_RE.match(texts["timecode"]):
                raise BrickError(f"timecode invalide « {texts['timecode'][:40]} » (attendu HH:MM:SS:II)")
        params = {"op": op, "options": dict(ctx.params), "texts": texts,
                  "output_key": f"{media.WORK_PREFIX}{ctx.run_id}/{uuid.uuid4().hex}.{ext}", "filename": safe_name(stem, ext)}
        if src:
            params.update(source_key=src["key"], source_ext=src.get("ext"))
        if op == "overlay" and o["logo"]:
            if o["logo_id"] == logos.FROM_ASSET:
                logo = find_asset(ctx, render_template(o["logo_asset"], ctx))
                params.update(logo_key=logo.storage_key, logo_ext=os.path.splitext(logo.filename or "")[1].lstrip(".") or "png")
            elif item := logos.get_logo(ctx.db, o["logo_id"]):
                params.update(logo_key=item["key"], logo_ext=item["ext"])
            else:
                raise BrickError("logo introuvable : choisissez-en un autre dans la brique (Paramètres → Logos)")
        if src and src.get("before"):
            params["before"] = src["before"]
        params["source_label"] = (src or {}).get("label")
        if after := hand_over(ctx, op, o, params):
            return after
        await_job(ctx, "op", params, {"source": (src or {}).get("label")})
    job = await_job(ctx, "op", {})
    result = job.result or {}
    if op == "pse":
        r = result.get("pse") or {}
        ok = bool(r.get("probably_ok"))
        segs = r.get("segments") or []
        vars_ = {"probably_ok": ok, "worst": r.get("worst"), "worst_at": r.get("worst_at"), "passages": len(segs),
                 "flagged_seconds": r.get("flagged_seconds"),
                 "first_at": media_ops.fmt_seconds(segs[0][0]) if segs else ""}
        return {"_port": "ok" if ok else "check", "report": {"kind": "pse", **r}, "vars": vars_,
                "message": ("probablement conforme (indicatif)" if ok else
                            f"à vérifier : {len(segs)} passage(s), le premier à {vars_['first_at']} (indicatif)")}
    f = result.get("file") or {}
    out = {"file": f, "message": f"{f.get('label', op)} : {f.get('name', '')} ({f.get('size', 0) / 1024 ** 2:.1f} Mo)"}
    if result.get("timecode"):
        out["timecode"] = result["timecode"]
        out["message"] += f" · TC {result['timecode']}"
    if op in ("upscale", "downscale"):
        out.update(width=result.get("width"), height=result.get("height"), resized=bool(result.get("resized")))
        size = f"{result.get('width')} × {result.get('height')}"
        out["message"] += f" · {size}" if result.get("resized") else f" · taille gardée ({size})"
    return with_grouped(out, result)


SOURCE_PARAM = Param("source", "choice", "Source", default="original", choices=media.SOURCES)
FILENAME_PARAM = Param("filename", "template", "Nom du fichier produit (sans extension)", help="Vide : nom du média. " + TEMPLATE_HELP)
OUTPUT_PARAM = Param("output", "choice", "Format de sortie", default="h264_web", choices=media_ops.OUTPUT_PROFILES,
                     help="Profils du transcodeur (codec, conteneur, son).")

def _scale_params(up: bool) -> tuple:
    return (SOURCE_PARAM,
            Param("size", "choice", "Taille voulue", default="1080" if up else "720",
                  choices=media_ops.UPSCALE_SIZES if up else media_ops.DOWNSCALE_SIZES,
                  help="Proportions gardées, sans bande noire ; cadre tourné pour une image verticale. "
                       + ("Une source déjà aussi grande garde sa taille." if up else "Une source déjà aussi petite garde sa taille.")),
            Param("filter", "choice", "Méthode", default="lanczos", choices=media_ops.SCALE_FILTERS),
            *((Param("sharpen", "choice", "Netteté ajoutée", default="none", choices=media_ops.SHARPEN),) if up else ()),
            Param("output", "choice", "Format de sortie", default="h264",
                  choices={k: v[0] for k, v in media_ops.SCALE_OUTPUTS.items()},
                  help="Son gardé au même niveau. Source HDR ou 10 bits : choisir un format 10 bits (H.265 10 bits, ProRes)."),
            FILENAME_PARAM)


OP_PARAMS = {
    "upscale": _scale_params(True),
    "downscale": _scale_params(False),
    "rewrap": (SOURCE_PARAM,
               Param("container", "choice", "Nouveau conteneur", default="mov", choices=media_ops.REWRAP_CONTAINERS,
                     help="Flux copiés tels quels : aucun réencodage. Un codec que le conteneur n'accepte pas fait échouer "
                          "la brique (ex. AAC en MXF)."),
               Param("subtitles", "bool", "Garder les sous-titres", default=False),
               FILENAME_PARAM),
    "timecode": (SOURCE_PARAM,
                 Param("mode", "choice", "Timecode de départ", default="set", choices=media_ops.TC_MODES),
                 Param("timecode", "template", "Timecode imposé", default="10:00:00:00", when=_w("mode", "set"),
                       help="HH:MM:SS:II (; pour le drop frame), ou une variable (ex. {var.tc})."),
                 Param("shift", "text", "Décalage", default="00:00:00:00", when=_w("mode", "shift"), help="HH:MM:SS:II"),
                 Param("negative", "bool", "Décaler vers l'arrière", default=False, when=_w("mode", "shift")),
                 Param("container", "choice", "Conteneur", default="same", choices=media_ops.TC_CONTAINERS),
                 FILENAME_PARAM),
    "convert": (SOURCE_PARAM,
                Param("fps", "choice", "Nouvelle cadence", default="keep", choices=media_ops.CONVERT_FPS),
                Param("fps_method", "choice", "Méthode", default="drop", choices=media_ops.FPS_METHODS,
                      when=_w("fps", *[k for k in media_ops.CONVERT_FPS if k != "keep"])),
                Param("color", "choice", "Couleur", default="none", choices=media_ops.COLOR_CONVERSIONS),
                Param("tonemap", "choice", "Courbe HDR → SDR", default="hable", choices=media_ops.TONEMAPS, when=_w("color", "hdr_sdr")),
                Param("peak", "number", "Luminance de référence SDR (nits)", default=100, min=48, max=1000, when=_w("color", "hdr_sdr")),
                OUTPUT_PARAM, FILENAME_PARAM),
    "overlay": (SOURCE_PARAM,
                Param("logo", "bool", "Logo", default=False),
                Param("logo_id", "logo", "Image du logo", when=_w("logo", True)),
                Param("logo_asset", "template", "Média image du logo (ID court)", when=_w("logo_id", logos.FROM_ASSET),
                      help="PNG avec transparence de préférence ; ID visible sur sa fiche."),
                Param("logo_position", "choice", "Position du logo", default="tr", choices=media_ops.POSITIONS, when=_w("logo", True)),
                Param("logo_width", "number", "Largeur du logo (% de l'image)", default=12, min=2, max=100, when=_w("logo", True)),
                Param("logo_opacity", "number", "Opacité du logo (%)", default=80, min=5, max=100, when=_w("logo", True)),
                Param("text", "template", "Texte incrusté", help="Facultatif, variables possibles (ex. VERSION DE VALIDATION "
                      "— {asset.title} — {date}). " + TEMPLATE_HELP),
                Param("text_position", "choice", "Position du texte", default="bc", choices=media_ops.POSITIONS),
                Param("text_size", "number", "Taille du texte (% de la hauteur)", default=4, min=1, max=20),
                Param("bitc", "bool", "Timecode incrusté (BITC)", default=False),
                Param("bitc_position", "choice", "Position du timecode", default="tc", choices=media_ops.POSITIONS, when=_w("bitc", True)),
                Param("bitc_start", "text", "Timecode de départ", when=_w("bitc", True), help="Vide : celui de la source (sinon 00:00:00:00)."),
                Param("margin", "number", "Marge (% de la hauteur)", default=3, min=0, max=20),
                Param("box", "bool", "Fond sombre derrière le texte", default=True),
                OUTPUT_PARAM, FILENAME_PARAM),
    "slate": (Param("mode", "choice", "Produire", default="alone", choices=media_ops.SLATE_MODES),
              SOURCE_PARAM,
              Param("lines", "template", "Texte du carton (une ligne par information)",
                    default="{asset.title}\nCode : {asset.code}\nDate : {date}",
                    help="Une ligne par information, variables possibles (ex. Client : {var.client}). " + TEMPLATE_HELP),
              Param("size", "choice", "Image", default="1080", choices=media_ops.SLATE_LABELS),
              Param("fps", "choice", "Cadence", default="25", choices=media_ops.SLATE_FPS),
              Param("bars", "number", "Mire de barres (s)", default=30, min=0, max=600, when=_w("mode", "alone", "prepend")),
              Param("tone", "bool", "Son 1 000 Hz (−18 dBFS) sur la mire", default=True, when=_w("mode", "alone", "prepend")),
              Param("slate", "number", "Carton (s)", default=10, min=0, max=600, when=_w("mode", "alone", "prepend")),
              Param("black", "number", "Noir après le carton (s)", default=2, min=0, max=60, when=_w("mode", "alone", "prepend")),
              Param("output", "choice", "Format de sortie", default="prores_hq", choices=media_ops.OUTPUT_PROFILES,
                    when=_w("mode", "alone", "prepend")),
              FILENAME_PARAM),
    "audiomap": (SOURCE_PARAM,
                 Param("layout", "text", "Pistes de sortie (une ligne par piste)", required=True, default="1+2",
                       help="Canaux de la source numérotés à partir de 1 (toutes ses pistes son à la suite), réunis par "
                            "« + » : « 1+2 » piste stéréo des canaux 1 et 2, « 3 » piste mono, « 1+2+3+4+5+6 » piste 5.1, "
                            "« stereo » mixage stéréo de tous les canaux, « silence » piste mono muette. Ex. pour passer "
                            "la VO (canaux 3-4) devant : 3+4 puis 1+2."),
                 Param("split", "bool", "Une piste mono par canal", default=False,
                       help="Chaque canal devient sa propre piste (habituel en MXF de diffusion : 8 pistes mono)."),
                 Param("video", "choice", "Image", default="copy", choices=media_ops.AUDIOMAP_VIDEO),
                 Param("container", "choice", "Conteneur", default="same", choices=media_ops.AUDIOMAP_CONTAINERS),
                 Param("audio_codec", "choice", "Son", default="pcm", choices=media_ops.AUDIOMAP_CODECS),
                 FILENAME_PARAM),
    "pse": (SOURCE_PARAM,
            Param("sensitivity", "choice", "Sensibilité", default="1", choices=media_ops.PSE_SENSITIVITY),
            Param("window", "number", "Fenêtre d'analyse (images)", default=30, min=4, max=240,
                  help="Nombre d'images examinées ensemble (30 : environ une seconde à 25 i/s).")),
}
OP_TEMPLATES = {"timecode": ("timecode",), "overlay": ("text", "logo_asset"), "slate": ("lines",)}


def _validate_op(db: Session, op: str, params: dict) -> dict:
    out = _clean(op, params, OP_TEMPLATES.get(op, ()))
    if op == "overlay" and out["logo"] and out["logo_id"] != logos.FROM_ASSET and logos.get_logo(db, out["logo_id"]) is None:
        raise BrickInvalid({"logo_id": "logo introuvable : choisissez-en un autre (Paramètres → Logos)"})
    return out


def _op_brick(op: str):
    return (lambda db, principal, params: _validate_op(db, op, params),
            lambda ctx: _run_op(ctx, op))


# --- Analyse -------------------------------------------------------------------------------------------------------

def _validate_analyze(db: Session, principal: Principal, params: dict) -> dict:
    errors: dict = {}
    source = params.get("source") or "original"
    if source not in media.SOURCES:
        errors["source"] = "choix inconnu"
    measure = params.get("measure") or "loudness"
    if measure not in media_ops.ANALYZE_MEASURES:
        errors["measure"] = "choix inconnu"
    if errors:
        raise BrickInvalid(errors)
    return {"source": source, "measure": measure}


def _run_analyze(ctx: StepContext) -> dict:
    asset = _require_asset(ctx)
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.READ, "le dossier du média")
    if (ctx.output or {}).get("media_job") is None:
        src = source_file(ctx, ctx.params.get("source", "original"), media_only=True)
        await_job(ctx, "analyze", {"source_key": src["key"], "measure": ctx.params.get("measure", "loudness")},
                  {"source": src.get("label")})
    job = await_job(ctx, "analyze", {})
    found = (job.result or {}).get("vars") or {}
    parts = [found.get("container"), found.get("resolution"), f"{found['fps']:g} i/s" if found.get("fps") else None,
             found.get("video_codec"), found.get("hdr_format") if found.get("hdr") else None,
             f"{found.get('audio_tracks', 0)} piste(s) son",
             f"{found['loudness']} LUFS" if "loudness" in found else None]
    return {"vars": found, "message": " · ".join(str(p) for p in parts if p)}


ANALYZE_PRODUCES = (
    ("container", "conteneur"), ("duration", "durée (s)"), ("timecode", "timecode de départ"), ("video_codec", "codec vidéo"),
    ("width", "largeur"), ("height", "hauteur"), ("resolution", "résolution (1920x1080)"), ("fps", "cadence"),
    ("scan", "balayage (progressive, tt, bb…)"), ("interlaced", "entrelacé (oui / non)"), ("bit_depth", "profondeur (bits)"),
    ("chroma", "sous-échantillonnage (4:2:2…)"), ("hdr", "HDR (oui / non)"), ("hdr_format", "SDR, PQ (HDR10), HLG"),
    ("color_primaries", "primaires"), ("audio_tracks", "pistes son"), ("audio_codec", "codec son"), ("channels", "canaux (1re piste)"),
    ("channels_total", "canaux au total"), ("sample_rate", "fréquence"), ("loudness", "sonie intégrée (LUFS)"),
    ("lra", "plage de sonie (LU)"), ("true_peak", "crête vraie (dBTP)"), ("loudness_offset_r128", "gain pour −23 LUFS (dB)"),
    ("bitrate_kbps", "débit (kbit/s)"), ("size", "taille (octets)"))


# --- Défauts : silences, noirs, images figées -------------------------------------------------------------------------

def _validate_detect(db: Session, principal: Principal, params: dict) -> dict:
    opts = {"source": params.get("source") or "original", "max_black": params.get("max_black", 2),
            "max_freeze": params.get("max_freeze", 2), "max_silence": params.get("max_silence", 2),
            "silence_db": params.get("silence_db", -60)}
    try:
        clean = media.clean_qc({**opts, "require_video": False, "require_audio": False})
    except media.OptionError as exc:
        raise BrickInvalid(exc.errors) from None
    if not (clean["max_black"] or clean["max_freeze"] or clean["max_silence"]):
        raise BrickInvalid({"max_black": "activez au moins une détection (durée supérieure à 0)"})
    return {k: clean[k] for k in opts}


def _run_detect(ctx: StepContext) -> dict:
    asset = _require_asset(ctx)
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.READ, "le dossier du média")
    if (ctx.output or {}).get("media_job") is None:
        src = source_file(ctx, ctx.params.get("source", "original"), media_only=True)
        opts = {**ctx.params, **DETECT_OPTIONS}
        await_job(ctx, "qc", {"source_key": src["key"], "options": opts}, {"source": src.get("label")})
    job = await_job(ctx, "qc", {})
    report = job.result or {}
    checks = {c["key"]: c for c in report.get("checks") or []}
    found, parts = {}, []
    for key, label in (("black", "noir"), ("freeze", "image figée"), ("silence", "silence")):
        segs = (checks.get(key) or {}).get("value") or []
        segs = segs if isinstance(segs, list) else []
        found[f"{key}_count"] = len(segs)
        found[f"{key}_first"] = media_ops.fmt_seconds(segs[0][0]) if segs else ""
        found[f"{key}_seconds"] = round(sum(b - a for a, b in segs), 2)
        if segs:
            parts.append(f"{len(segs)} {label}{'s' if len(segs) > 1 else ''} (1er à {found[f'{key}_first']})")
    clean = not parts
    found["clean"] = clean
    return {"_port": "clean" if clean else "defects", "report": report, "vars": found,
            "message": "aucun défaut" if clean else " · ".join(parts)}


# --- Transcription (Whisper) -------------------------------------------------------------------------------------------

SUBTITLE_FORMATS = {"srt": "SRT", "vtt": "WebVTT", "txt": "Texte brut"}


def _validate_transcribe(db: Session, principal: Principal, params: dict) -> dict:
    from mam.api.metadata_field_routes import definitions
    from mam.workflows.whisper_job import LANGUAGES, MODELS
    errors: dict = {}
    out = {"source": params.get("source") or "original", "model": params.get("model") or "base",
           "language": params.get("language") or "auto", "format": params.get("format") or "srt",
           "field": params.get("field") or None, "vad": bool(params.get("vad", True))}
    for key, allowed in (("source", media.SOURCES), ("model", MODELS), ("language", LANGUAGES), ("format", SUBTITLE_FORMATS)):
        if out[key] not in allowed:
            errors[key] = "choix inconnu"
    if out["field"]:
        f = next((f for f in definitions(db) if f.key == out["field"] and f.active), None)
        if f is None or f.type not in ("textarea", "text"):
            errors["field"] = "choisissez un champ texte actif (de préférence « texte long »)"
    try:
        out["filename"] = _text_param(params, "filename", False, 200)
    except BrickInvalid as exc:
        errors.update(exc.errors)
    _templates(params, ("filename",), errors)
    if errors:
        raise BrickInvalid(errors)
    return out


def _run_transcribe(ctx: StepContext) -> dict:
    from mam.workflows.integrations import _write_fields
    asset = _require_asset(ctx)
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.READ, "le dossier du média")
    if (ctx.output or {}).get("media_job") is None:
        src = source_file(ctx, ctx.params.get("source", "original"), media_only=True)
        stem = render_template(ctx.params.get("filename") or "", ctx) or os.path.splitext(asset.filename or asset.title)[0]
        await_job(ctx, "transcribe", {"source_key": src["key"], "source_ext": src.get("ext"), "model": ctx.params.get("model", "base"),
                                      "language": ctx.params.get("language", "auto"), "vad": ctx.params.get("vad", True),
                                      "output_prefix": f"{media.WORK_PREFIX}{ctx.run_id}/{uuid.uuid4().hex}",
                                      "filename": safe_name(stem, None)}, {"source": src.get("label")})
    job = await_job(ctx, "transcribe", {})
    r = job.result or {}
    files = r.get("files") or {}
    out = {"file": files.get(ctx.params.get("format", "srt")) or next(iter(files.values()), None), "files": files,
           "vars": {"language": r.get("language"), "words": r.get("words"), "segments": r.get("segments"),
                    "excerpt": (r.get("text") or "")[:500]}}
    # Texte minuté de la fiche (cliquable, cherchable) : média entier ou média enfant, jamais un segment lancé depuis le parent.
    if r.get("rows") and not str((job.params or {}).get("source_key") or "").startswith(media.WORK_PREFIX) and (not ctx.clip or asset.subclip_id):
        from mam.transcripts import save
        save(ctx.db, asset, r["rows"], r.get("language"))
        out["transcript"] = True
    if ctx.params.get("field") and (r.get("text") or "").strip():
        out["saved"] = _write_fields(ctx, {ctx.params["field"]: r["text"][:100_000]})
    out["message"] = (f"{r.get('words', 0)} mots, langue {r.get('language') or '?'}"
                      + (f" · écrit dans « {ctx.params['field']} »" if out.get("saved") else ""))
    return out


# --- Regex / transformation de texte ---------------------------------------------------------------------------------

REGEX_MODES = {"extract": "Extraire (1er groupe entre parenthèses, sinon tout le motif)", "replace": "Remplacer",
               "test": "Tester (sorties « trouvé » / « absent »)", "clean": "Nettoyer (accents, caractères spéciaux)",
               "case": "Majuscules / minuscules", "date": "Convertir une date"}
CASES = {"upper": "MAJUSCULES", "lower": "minuscules", "title": "Première Lettre En Majuscule"}
REGEX_TIMEOUT = 0.5
MAX_INPUT = 20000


def _validate_regex(db: Session, principal: Principal, params: dict) -> dict:
    import regex
    from mam.workflows.flow import ALIAS_RE, RESERVED
    errors: dict = {}
    mode = params.get("mode") or "extract"
    if mode not in REGEX_MODES:
        errors["mode"] = "choix inconnu"
    name = str(params.get("name") or "").strip()
    if not ALIAS_RE.match(name) or name in RESERVED:
        errors["name"] = "nom invalide : minuscules, chiffres et _ (ex. code_programme)"
    try:
        value = _text_param(params, "value", True, 2000)
    except BrickInvalid as exc:
        errors.update(exc.errors)
        value = ""
    pattern = str(params.get("pattern") or "")[:500]
    if mode in ("extract", "replace", "test"):
        if not pattern:
            errors["pattern"] = "indiquez une expression (ex. ^\\d{4}_([A-Z0-9]+)_)"
        else:
            try:
                regex.compile(pattern)
            except regex.error as exc:
                errors["pattern"] = f"expression invalide : {exc}"
    case = params.get("case") or "upper"
    if mode == "case" and case not in CASES:
        errors["case"] = "choix inconnu"
    _templates(params, ("value", "replacement"), errors)
    if errors:
        raise BrickInvalid(errors)
    return {"mode": mode, "name": name, "value": value, "pattern": pattern,
            "replacement": str(params.get("replacement") or "")[:500], "ignore_case": bool(params.get("ignore_case", False)),
            "case": case, "date_in": str(params.get("date_in") or "%d/%m/%Y")[:40],
            "date_out": str(params.get("date_out") or "%Y-%m-%d")[:40], "fail_empty": bool(params.get("fail_empty", False))}


def _run_regex(ctx: StepContext) -> dict:
    import unicodedata
    from datetime import datetime

    import regex
    p = ctx.params
    text = render_template(p["value"], ctx)[:MAX_INPUT]
    mode, found = p["mode"], True
    flags = regex.IGNORECASE if p.get("ignore_case") else 0
    try:
        if mode in ("extract", "test"):
            m = regex.compile(p["pattern"], flags).search(text, timeout=REGEX_TIMEOUT)
            found = m is not None
            result = ((m.group(1) if m.re.groups else m.group(0)) or "") if m else ""
            if mode == "test":
                result = "oui" if found else "non"
        elif mode == "replace":
            result = regex.compile(p["pattern"], flags).sub(p.get("replacement") or "", text, timeout=REGEX_TIMEOUT)
        elif mode == "clean":
            ascii_ = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
            result = regex.sub(r"[^A-Za-z0-9._-]+", "_", ascii_, timeout=REGEX_TIMEOUT).strip("_")
        elif mode == "case":
            result = {"upper": text.upper(), "lower": text.lower(), "title": text.title()}[p.get("case", "upper")]
        else:
            try:
                result = datetime.strptime(text.strip(), p["date_in"]).strftime(p["date_out"])
            except ValueError:
                raise BrickError(f"« {text[:60]} » ne correspond pas au format {p['date_in']}") from None
    except TimeoutError:
        raise BrickError(f"expression trop longue à évaluer (plus de {REGEX_TIMEOUT} s) : simplifiez-la") from None
    if p.get("fail_empty") and mode != "test" and not str(result).strip():
        raise BrickError(f"résultat vide pour {{var.{p['name']}}} (texte : « {text[:80]} »)")
    out = {"vars": {p["name"]: result}, "message": f"{{var.{p['name']}}} = {result or '(vide)'}"[:300]}
    if mode == "test":
        out["_port"] = "out" if found else "nomatch"
    return out


# --- Catalogue ------------------------------------------------------------------------------------------------------

_rewrap, _timecode, _convert, _overlay, _slate, _pse = (_op_brick(k) for k in ("rewrap", "timecode", "convert", "overlay", "slate", "pse"))
_audiomap = _op_brick("audiomap")
_upscale, _downscale = _op_brick("upscale"), _op_brick("downscale")
FILE_PRODUCES = (("file_name", "nom du fichier produit"), ("file_ext", "extension"), ("file_size", "taille (octets)"),
                 ("file_duration", "durée (s)"))
SCALE_PRODUCES = (*FILE_PRODUCES, ("width", "largeur (pixels)"), ("height", "hauteur (pixels)"), ("resized", "taille changée (oui / non)"))

ADVANCED_ACTIONS = {
    "media.analyze": (Brick("media.analyze", "action", "Analyse",
                            "Extrait les propriétés techniques du fichier (conteneur, codecs, résolution, cadence, HDR, "
                            "pistes son, timecode) et mesure la sonie EBU R 128 : nommez la brique pour décider avec ses "
                            "variables (sorties personnalisées) ou corriger la sonie.", "search", "Traitements",
                            (Param("source", "choice", "Fichier analysé", default="original", choices=media.SOURCES),
                             Param("measure", "choice", "Mesures", default="loudness", choices=media_ops.ANALYZE_MEASURES)),
                            produces=ANALYZE_PRODUCES),
                      _validate_analyze, _run_analyze),
    "media.rewrap": (Brick("media.rewrap", "action", "Rewrap",
                           "Change le conteneur (MOV, MXF, MP4, MKV, TS) sans réencoder : flux copiés, timecode gardé. "
                           "Le fichier produit sert aux briques suivantes.", "film", "Traitements", OP_PARAMS["rewrap"],
                           produces=FILE_PRODUCES), _rewrap[0], _rewrap[1]),
    "media.audiomap": (Brick("media.audiomap", "action", "Pistes audio",
                             "Réorganise, extrait ou mixe les canaux son : choisir quel canal de la source va sur quelle "
                             "piste (VO / VF, 8 pistes mono, stéréo depuis du 5.1…), image copiée sans réencodage. Exécuté "
                             "sur le worker ; le fichier produit sert aux briques suivantes.", "volume", "Traitements",
                             OP_PARAMS["audiomap"], produces=FILE_PRODUCES), _audiomap[0], _audiomap[1]),
    "media.timecode": (Brick("media.timecode", "action", "Timecode",
                             "Impose, décale ou reprend le timecode de départ du fichier, sans réencoder.", "clock",
                             "Traitements", OP_PARAMS["timecode"], produces=(*FILE_PRODUCES, ("timecode", "timecode appliqué"))),
                       _timecode[0], _timecode[1]),
    "media.convert": (Brick("media.convert", "action", "Conversion cadence et couleur",
                            "Convertit la cadence (25 ↔ 29,97…) et l'espace colorimétrique (HDR PQ / HLG vers SDR "
                            "BT.709, BT.601 ↔ BT.709), réencodé au format choisi sur le worker.", "film", "Traitements",
                            OP_PARAMS["convert"], produces=FILE_PRODUCES), _convert[0], _convert[1]),
    "media.upscale": (Brick("media.upscale", "action", "Agrandir (upscale)",
                            "Agrandit l'image (vers HD, Full HD ou 4K) avec un filtre de haute qualité, proportions gardées. "
                            "N'invente pas de détails et ne réduit jamais une source déjà plus grande.", "film", "Traitements",
                            OP_PARAMS["upscale"], produces=SCALE_PRODUCES), _upscale[0], _upscale[1]),
    "media.downscale": (Brick("media.downscale", "action", "Réduire (downscale)",
                              "Réduit l'image (de la 4K vers Full HD, HD ou SD) avec un filtre de haute qualité, proportions "
                              "gardées. N'agrandit jamais une source déjà plus petite.", "film", "Traitements",
                              OP_PARAMS["downscale"], produces=SCALE_PRODUCES), _downscale[0], _downscale[1]),
    "media.overlay": (Brick("media.overlay", "action", "Incrustation",
                            "Incruste un logo, un texte avec variables et / ou le timecode (BITC) : fichiers de "
                            "validation, de visionnage.", "edit", "Traitements", OP_PARAMS["overlay"], produces=FILE_PRODUCES),
                      _overlay[0], _overlay[1]),
    "media.slate": (Brick("media.slate", "action", "Slate et mire",
                          "Produit une mire de barres avec 1 000 Hz, un carton d'identification (titre, client, durée, "
                          "date : variables) et un noir ; seul, collé devant le média, ou en image fixe.", "film",
                          "Traitements", OP_PARAMS["slate"], needs_asset=False, produces=FILE_PRODUCES),
                    _slate[0], _slate[1]),
    "media.detect": (Brick("media.detect", "action", "Silences, noirs et figés",
                           "Détecte les silences, écrans noirs et images figées plus longs que la tolérance (FFmpeg "
                           "silencedetect, blackdetect, freezedetect). Sorties « sans défaut » / « défauts », rapport "
                           "avec les instants.", "search", "Traitements",
                           (Param("source", "choice", "Fichier analysé", default="original", choices=media.SOURCES),
                            Param("max_black", "number", "Noir plus long que (s, 0 : non contrôlé)", default=2, min=0, max=3600),
                            Param("max_freeze", "number", "Image figée plus longue que (s, 0 : non contrôlé)", default=2, min=0, max=3600),
                            Param("max_silence", "number", "Silence plus long que (s, 0 : non contrôlé)", default=2, min=0, max=3600),
                            Param("silence_db", "number", "Seuil de silence (dB)", default=-60, min=-90, max=-20)),
                           outputs=(("clean", "sans défaut"), ("defects", "défauts")),
                           produces=(("clean", "sans défaut (oui / non)"), ("black_count", "noirs"), ("black_first", "1er noir"),
                                     ("freeze_count", "images figées"), ("freeze_first", "1re image figée"),
                                     ("silence_count", "silences"), ("silence_first", "1er silence"))),
                     _validate_detect, _run_detect),
    "media.pse": (Brick("media.pse", "action", "PSE (flashs) — indicatif",
                        "Recherche les flashs lumineux rapides pouvant provoquer des crises d'épilepsie (filtre libre "
                        "FFmpeg « photosensitivity »). Résultat INDICATIF : « probablement conforme » ou « à vérifier » ; "
                        "ce n'est pas une certification Harding ni ITU-R BT.1702.", "alert", "Traitements",
                        OP_PARAMS["pse"], outputs=(("ok", "probablement conforme"), ("check", "à vérifier")),
                        produces=(("probably_ok", "probablement conforme (oui / non)"), ("passages", "passages à vérifier"),
                                  ("first_at", "1er passage"), ("worst", "pire valeur (1 = seuil)"))),
                  _pse[0], _pse[1]),
    "media.transcribe": (Brick("media.transcribe", "action", "Transcription",
                               "Transcrit la parole avec Whisper (libre, licence MIT) sur le worker, sans réseau : "
                               "sous-titres SRT / WebVTT pour les briques suivantes (dépôt, envoi) et texte écrit dans un "
                               "champ, cherchable dans Médias. GPU NVIDIA détecté obligatoire (transcription d'essai "
                               "réussie sur le worker) : sans GPU, la brique échoue.", "list", "Traitements",
                               (Param("source", "choice", "Fichier transcrit", default="original", choices=media.SOURCES),
                                Param("language", "choice", "Langue", default="auto",
                                      choices=__import__("mam.workflows.whisper_job", fromlist=["LANGUAGES"]).LANGUAGES),
                                Param("model", "choice", "Modèle", default="base",
                                      choices=__import__("mam.workflows.whisper_job", fromlist=["MODELS"]).MODELS),
                                Param("format", "choice", "Fichier produit pour la suite", default="srt", choices=SUBTITLE_FORMATS),
                                Param("field", "field", "Écrire le texte dans le champ (facultatif)", field_types=("textarea", "text"),
                                      help="Un champ « texte long » rend la transcription cherchable dans Médias."),
                                Param("vad", "bool", "Ignorer les passages sans parole", default=True),
                                FILENAME_PARAM),
                               produces=(("language", "langue détectée"), ("words", "nombre de mots"),
                                         ("segments", "nombre de sous-titres"), ("excerpt", "début du texte"),
                                         *FILE_PRODUCES[:3])),
                         _validate_transcribe, _run_transcribe),
    "var.regex": (Brick("var.regex", "action", "Transformer un texte",
                        "Extrait, remplace, teste, nettoie ou convertit un texte (expression régulière, date) et le range "
                        "dans une variable {var.<nom>}. Ex. : code programme depuis « 2026_TF1_Emission_04.mxf ». "
                        f"Évaluation limitée à {REGEX_TIMEOUT:g} s.", "edit", "Contrôle",
                        (Param("value", "template", "Texte de départ", required=True, default="{asset.filename}", help=TEMPLATE_HELP),
                         Param("mode", "choice", "Opération", default="extract", choices=REGEX_MODES),
                         Param("pattern", "text", "Expression régulière", when=_w("mode", "extract", "replace", "test"),
                               help="Ex. ^\\d{4}_([A-Z0-9]+)_ extrait « TF1 »."),
                         Param("replacement", "text", "Remplacer par", when=_w("mode", "replace"), help="\\1 : 1er groupe."),
                         Param("ignore_case", "bool", "Majuscules indifférentes", default=False, when=_w("mode", "extract", "replace", "test")),
                         Param("case", "choice", "Casse", default="upper", choices=CASES, when=_w("mode", "case")),
                         Param("date_in", "text", "Format de départ", default="%d/%m/%Y", when=_w("mode", "date"),
                               help="%d jour, %m mois, %Y année, %H heure, %M minute."),
                         Param("date_out", "text", "Format voulu", default="%Y-%m-%d", when=_w("mode", "date")),
                         Param("name", "text", "Ranger dans la variable", required=True, help="Ex. code donne {var.code}."),
                         Param("fail_empty", "bool", "Échec si le résultat est vide", default=False)),
                        needs_asset=False, outputs=(("out", ""), ("nomatch", "absent (mode Tester)"))),
                  _validate_regex, _run_regex),
}

ACTIONS.update(ADVANCED_ACTIONS)
