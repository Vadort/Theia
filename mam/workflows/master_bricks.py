"""Briques « Fichier maître » (AVC-Intra, JPEG 2000, AS-11, IMF, DCP, OP-Atom Avid) et « Assembler » (plusieurs médias bout à bout,
ou une EDL)."""
from __future__ import annotations

import os
import re
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.models import Asset
from mam.workflows import assemble_ops as asm
from mam.workflows import master_ops as mo
from mam.workflows import media
from mam.workflows.bricks import (ACTIONS, TEMPLATE_HELP, Brick, BrickError, BrickInvalid, Param, StepContext, _require_asset, render_template,
                                  template_errors)
from mam.workflows.delivery_bricks import FILE_PRODUCES, _choice, _num, _readable_folder, media_source
from mam.workflows.media_bricks import await_job, safe_name

TC = re.compile(r"^\d{2}:[0-5]\d:[0-5]\d[:;]\d{2}$")
MXF = ("avci100", "avci50", "j2k", "as11_dpp", "avid_dnxhd120", "avid_dnxhd185x", "avid_dnxhd36", "avid_avci100", "imf")
AVID = tuple(k for k, v in mo.FORMATS.items() if v[1] == "avid")
AS11 = {"programme": "Titre du programme", "series": "Titre de la série", "episode": "Titre ou numéro de l'épisode",
        "production": "Numéro de production", "synopsis": "Résumé", "originator": "Producteur (originator)", "distributor": "Distributeur",
        "copyright_year": "Année de copyright", "contact_email": "Contact : courriel", "contact_phone": "Contact : téléphone"}
AS11_NEEDED = ("originator", "distributor", "copyright_year", "contact_email", "contact_phone")
TEXTS = ("title", "tc", "language", "issuer", "project", "filename", *AS11)


def _texts(params: dict, keys, e: dict, limit: int = 300) -> dict:
    out = {k: str(params.get(k) or "").strip()[:limit] for k in keys}
    for k, v in out.items():
        if bad := template_errors(v):
            e[k] = "variable inconnue : " + ", ".join(bad)
    return out


def _check_tc(value: str, e: dict) -> None:
    if value and "{" not in value and not TC.match(value):
        e["tc"] = "timecode attendu : HH:MM:SS:II"


def _validate_master(db: Session, principal: Principal, params: dict) -> dict:
    e: dict = {}
    out = {"source": _choice(params, "source", "original", media.SOURCES, e), "format": _choice(params, "format", "avci100", mo.FORMATS, e),
           "scan": _choice(params, "scan", "auto", mo.SCANS, e), "tracks": _choice(params, "tracks", "auto", mo.TRACKS, e),
           "audio_layout": _choice(params, "audio_layout", "3", mo.AS11_LAYOUTS, e), "dcp_size": _choice(params, "dcp_size", "flat", mo.DCP_SIZES, e),
           "dcp_fps": _choice(params, "dcp_fps", "auto", mo.DCP_FPS, e), "content_kind": _choice(params, "content_kind", "feature", mo.DCP_KINDS, e),
           "product_placement": bool(params.get("product_placement", False)), "r128": bool(params.get("r128", True)), **_texts(params, TEXTS, e)}
    _check_tc(out["tc"], e)
    if out["format"] == "as11_dpp":
        for k in AS11_NEEDED:
            if not out[k]:
                e.setdefault(k, "requis par AS-11 UK DPP")
        if out["copyright_year"] and "{" not in out["copyright_year"] and not re.fullmatch(r"\d{4}", out["copyright_year"]):
            e["copyright_year"] = "année sur quatre chiffres"
    if e:
        raise BrickInvalid(e)
    return out


def _run_master(ctx: StepContext) -> dict:
    asset = _require_asset(ctx)
    _readable_folder(ctx, asset)
    fmt = ctx.params["format"]
    label, family, _ = mo.FORMATS[fmt]
    if (ctx.output or {}).get("media_job") is None:
        src = media_source(ctx, ctx.params["source"])
        o = {**ctx.params, **{k: render_template(ctx.params[k], ctx).strip() for k in TEXTS}}
        stem = o.pop("filename") or os.path.splitext(src.get("name") or asset.filename or asset.title)[0]
        o["title"] = o["title"] or asset.title
        o["programme"] = o["programme"] or o["title"]
        o["tc"] = o["tc"] or ("00:00:00:00" if fmt == "imf" else "10:00:00:00")
        o["date"] = ctx.now.date().isoformat()
        if not TC.match(o["tc"]):
            raise BrickError(f"timecode invalide « {o['tc'][:40]} » (attendu HH:MM:SS:II)")
        if family == "as11":
            if missing := [AS11[k] for k in AS11_NEEDED if not o[k]]:
                raise BrickError("AS-11 UK DPP : valeur vide pour " + ", ".join(missing))
            if not re.fullmatch(r"\d{4}", o["copyright_year"]):
                raise BrickError(f"AS-11 UK DPP : année de copyright « {o['copyright_year'][:20]} » invalide")
        ext = "zip" if mo.FORMATS[fmt][2] else "mxf"
        await_job(ctx, "master", {"source_key": src["key"], "source_ext": src.get("ext"), "options": o, "stem": safe_name(stem, None),
                                  "output_key": f"{media.WORK_PREFIX}{ctx.run_id}/{uuid.uuid4().hex}.{ext}"}, {"source": src.get("label")})
    r = await_job(ctx, "master", {}).result or {}
    f = r.get("file") or {}
    files = r.get("files") or []
    what = f"{len(files)} fichiers" if files else f.get("name", "")
    return {"file": f, "frames": r.get("frames"), "vars": {"file_name": f.get("name"), "file_ext": f.get("ext"), "file_size": f.get("size"),
                                                           "frames": r.get("frames"), "rate": r.get("rate"), "tracks": r.get("tracks")},
            "message": f"{label} : {what} ({(f.get('size') or 0) / 1024 ** 2:.1f} Mo, {r.get('rate', 0):g} images/s"
                       + (", entrelacé)" if r.get("interlaced") else ")")}


def _w(key: str, *values) -> tuple:
    return (key, values)


ACTIONS["media.master"] = (
    Brick("media.master", "action", "Fichier maître",
          "Fabrique un fichier de livraison broadcast ou cinéma : AVC-Intra, JPEG 2000, AS-11 UK DPP, IMF, DCP, ou des médias Avid (OP-Atom). "
          "IMF, DCP et Avid font plusieurs fichiers : « Déposer sur un stockage » et « Livrer » les copient dans un dossier.", "film", "Conversion",
          (Param("source", "choice", "Source", default="original", choices=media.SOURCES),
           Param("format", "choice", "Format", default="avci100", choices={k: v[0] for k, v in mo.FORMATS.items()},
                 help="Image en 1920 × 1080 (DCP : 2K), jamais étirée : bandes noires s'il le faut. JPEG 2000, IMF et DCP sont longs à encoder."),
           Param("scan", "choice", "Trames", default="auto", choices=mo.SCANS,
                 when=_w("format", "avci100", "avci50", "avid_dnxhd120", "avid_dnxhd185x", "avid_avci100")),
           Param("tracks", "choice", "Pistes son", default="auto", choices=mo.TRACKS, when=_w("format", "avci100", "avci50", "j2k", *AVID)),
           Param("audio_layout", "choice", "Répartition des pistes son", default="3", choices=mo.AS11_LAYOUTS, when=_w("format", "as11_dpp")),
           Param("dcp_size", "choice", "Format d'image", default="flat", choices={k: v[0] for k, v in mo.DCP_SIZES.items()}, when=_w("format", "dcp")),
           Param("dcp_fps", "choice", "Cadence", default="auto", choices=mo.DCP_FPS, when=_w("format", "dcp")),
           Param("content_kind", "choice", "Type de contenu", default="feature", choices=mo.DCP_KINDS, when=_w("format", "dcp", "imf")),
           Param("title", "template", "Titre inscrit dans le fichier", help="Vide : titre du média."),
           Param("tc", "template", "Timecode de départ", help="Vide : 10:00:00:00 (IMF : 00:00:00:00).", when=_w("format", *MXF)),
           Param("language", "template", "Langue du son", help="Code court : fr, en…", when=_w("format", "as11_dpp", "imf", "dcp")),
           Param("issuer", "template", "Émetteur du paquet", when=_w("format", "imf", "dcp")),
           Param("project", "template", "Projet Avid", when=_w("format", *AVID)),
           *(Param(k, "template", v, when=_w("format", "as11_dpp")) for k, v in AS11.items()),
           Param("r128", "bool", "Sonie conforme à EBU R 128", default=True, when=_w("format", "as11_dpp"),
                 help="Déclaration inscrite dans le fichier : corrigez la sonie avant, avec la brique « Correction de sonie »."),
           Param("product_placement", "bool", "Placement de produit", default=False, when=_w("format", "as11_dpp")),
           Param("filename", "template", "Nom du fichier produit (sans extension)", help="Vide : nom du média. " + TEMPLATE_HELP)),
          produces=(*FILE_PRODUCES, ("frames", "nombre d'images"), ("rate", "images par seconde"), ("tracks", "pistes son"))),
    _validate_master, _run_master)


# --- Assembler -----------------------------------------------------------------------------------------------------------

MODES = {"list": "Le média puis d'autres médias", "edl": "Une EDL (CMX 3600)"}
MAX_EDL = 4 * 1024 ** 2


def _validate_assemble(db: Session, principal: Principal, params: dict) -> dict:
    e: dict = {}
    out = {"mode": _choice(params, "mode", "list", MODES, e), "with_media": bool(params.get("with_media", True)),
           "effects": _choice(params, "effects", "refuse", asm.EFFECTS, e), "format": _choice(params, "format", "prores", asm.FORMATS, e),
           "size": _choice(params, "size", "first", asm.SIZES, e), "fps": _choice(params, "fps", "first", asm.FPS, e),
           "channels": _choice(params, "channels", "2", asm.CHANNELS, e), "gap": _num(params, "gap", 0, 0, 60, e),
           **_texts(params, ("edl", "tc", "filename"), e), **_texts(params, ("assets",), e, 4000)}
    _check_tc(out["tc"], e)
    if out["mode"] == "list" and not out["assets"]:
        e.setdefault("assets", "indiquez au moins un ID court (ex. A1B2C3)")
    if out["format"] == "xdcam" and out["fps"] not in ("first", "25", "24000/1001", "30000/1001"):
        e["fps"] = "XDCAM HD422 : 23,976, 25 ou 29,97 images/s"
    if e:
        raise BrickInvalid(e)
    return out


def _clip(a: Asset, ctx: StepContext) -> dict:
    from mam.storage_refs import archived_reason
    if reason := archived_reason(a):
        raise BrickError(f"« {a.title} » : {reason}")
    kind = (a.media_metadata or {}).get("detected_kind")
    if kind and kind != "video":
        raise BrickError(f"« {a.title} » n'est pas une vidéo")
    return {"key": a.storage_key, "ext": os.path.splitext(a.filename or "")[1].lstrip(".").lower() or None, "size": a.size_bytes,
            "label": a.title, "asset": str(a.id)}


def find_clip(ctx: StepContext, names: list[str], folder_id) -> Asset:
    """Média d'un plan d'EDL : ID court, nom de fichier (avec ou sans extension) ou titre ; à égalité, celui du dossier de l'EDL."""
    from mam.workflows.advanced_bricks import _readable
    for name in names:
        base = re.split(r"[/\\]", name)[-1].strip()
        low, stem = base.lower(), os.path.splitext(base)[0].lower()
        like = lambda s: s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")                          # noqa: E731
        rows = ctx.db.scalars(select(Asset).where(or_(
            Asset.code == base.upper(), func.lower(Asset.filename) == low, func.lower(Asset.title).in_((low, stem)),
            func.lower(Asset.filename).like(like(low) + ".%", escape="\\"), func.lower(Asset.filename).like(like(stem) + ".%", escape="\\"))).limit(200))
        found = [a for a in rows if _readable(ctx, a) and (a.media_metadata or {}).get("detected_kind") == "video"]
        for best in ([a for a in found if a.code == base.upper()], [a for a in found if (a.filename or "").lower() == low], found):
            near = [a for a in best if a.folder_id == folder_id] or best
            if len(near) == 1:
                return near[0]
            if near:
                raise BrickError(f"plan « {name} » : {len(near)} médias portent ce nom ({', '.join(a.code or str(a.id) for a in near[:5])}) ; "
                                 "mettez l'ID court comme nom de plan ou de bobine")
    raise BrickError(f"plan « {names[0] if names else '?'} » : aucun média de ce nom, lisible par le propriétaire du workflow")


def _read_edl(ctx: StepContext, asset: Asset) -> dict:
    import io
    from mam.storage import get_storage
    if (asset.size_bytes or 0) > MAX_EDL:
        raise BrickError(f"« {asset.filename} » n'est pas une EDL (fichier trop gros)")
    buf = io.BytesIO()
    get_storage().download(asset.storage_key, buf)
    data = buf.getvalue()
    try:
        text = data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8")
    except UnicodeDecodeError:
        text = data.decode("cp1252", "replace")
    try:
        return asm.parse_edl(text, ctx.params["effects"])
    except asm.AssembleError as exc:
        raise BrickError(f"« {asset.filename} » : {exc}") from None


def _run_assemble(ctx: StepContext) -> dict:
    from mam.workflows.advanced_bricks import find_asset
    p = ctx.params
    if (ctx.output or {}).get("media_job") is None:
        notes, drop, title = [], False, ""
        if p["mode"] == "edl":
            ref = render_template(p["edl"], ctx).strip()
            edl_asset = find_asset(ctx, ref) if ref else _require_asset(ctx)
            _readable_folder(ctx, edl_asset)
            edl = _read_edl(ctx, edl_asset)
            notes, drop, title = edl["notes"], edl["drop"], edl["title"] or os.path.splitext(edl_asset.filename or "")[0]
            known: dict = {}
            clips = []
            for event in edl["events"]:
                names = event.pop("names")
                if tuple(names) not in known:
                    known[tuple(names)] = _clip(find_clip(ctx, names, edl_asset.folder_id), ctx)
                clips.append({**known[tuple(names)], "event": event})
        else:
            clips = []
            if p["with_media"]:
                asset = _require_asset(ctx)
                _readable_folder(ctx, asset)
                src = media_source(ctx, "original")
                clips.append({"key": src["key"], "ext": src.get("ext"), "size": src.get("size"), "label": asset.title, "asset": str(asset.id)})
            refs = [x for x in re.split(r"[\s,;]+", render_template(p["assets"], ctx)) if x]
            if not refs:
                raise BrickError("aucun média à assembler : la liste des ID courts est vide")
            if len(refs) + len(clips) > asm.MAX_CLIPS:
                raise BrickError(f"{len(refs)} médias : {asm.MAX_CLIPS} au plus")
            clips += [_clip(find_asset(ctx, x), ctx) for x in refs]
            title = clips[0]["label"]
        tc = render_template(p["tc"], ctx).strip() or "10:00:00:00"
        if not TC.match(tc):
            raise BrickError(f"timecode invalide « {tc[:40]} » (attendu HH:MM:SS:II)")
        ext = asm.FORMATS[p["format"]][1]
        stem = render_template(p["filename"], ctx).strip() or f"{title}_montage"
        await_job(ctx, "assemble", {"clips": clips, "options": {k: p[k] for k in ("format", "size", "fps", "channels", "gap")}, "drop": drop,
                                    "notes": notes[:50], "tc": tc, "filename": safe_name(stem, ext),
                                    "output_key": f"{media.WORK_PREFIX}{ctx.run_id}/{uuid.uuid4().hex}.{ext}"}, {"clips": len(clips)})
    r = await_job(ctx, "assemble", {}).result or {}
    f, warnings = r.get("file") or {}, r.get("warnings") or []
    return {"file": f, "warnings": warnings,
            "vars": {"file_name": f.get("name"), "file_ext": f.get("ext"), "file_size": f.get("size"), "clips": r.get("clips"),
                     "duration": f.get("duration")},
            "message": f"{r.get('clips')} plans, {f.get('duration') or 0:.2f} s : {f.get('name', '')} ({r.get('width')} × {r.get('height')}, "
                       f"{r.get('rate', 0):g} images/s)" + (f" · {len(warnings)} remarque(s) : {warnings[0]}" if warnings else "")}


ACTIONS["media.assemble"] = (
    Brick("media.assemble", "action", "Assembler",
          "Met plusieurs médias bout à bout dans un seul fichier, dans l'ordre d'une liste ou selon une EDL. Chaque plan est ramené à la même taille "
          "et à la même cadence, et encodé une seule fois.", "film", "Conversion",
          (Param("mode", "choice", "Monter", default="list", choices=MODES),
           Param("with_media", "bool", "Commencer par le média du workflow", default=True, when=_w("mode", "list")),
           Param("assets", "template", "Médias à ajouter, dans l'ordre (ID courts)", when=_w("mode", "list"),
                 help="Séparés par des espaces ou des virgules : A1B2C3, D4E5F6. " + TEMPLATE_HELP),
           Param("gap", "number", "Noir entre les plans (secondes)", default=0, min=0, max=60, when=_w("mode", "list")),
           Param("edl", "template", "EDL (ID court)", when=_w("mode", "edl"), help="Vide : le média du workflow est l'EDL."),
           Param("effects", "choice", "Fondus et volets", default="refuse", choices=asm.EFFECTS, when=_w("mode", "edl")),
           Param("format", "choice", "Format", default="prores", choices={k: v[0] for k, v in asm.FORMATS.items()}),
           Param("size", "choice", "Taille d'image", default="first", choices={k: v[0] for k, v in asm.SIZES.items()},
                 when=_w("format", "prores", "dnxhr", "h264")),
           Param("fps", "choice", "Images par seconde", default="first", choices=asm.FPS),
           Param("channels", "choice", "Canaux son", default="2", choices=asm.CHANNELS),
           Param("tc", "template", "Timecode de départ", help="Vide : 10:00:00:00."),
           Param("filename", "template", "Nom du fichier produit (sans extension)", help="Vide : nom du premier média ou de l'EDL. " + TEMPLATE_HELP)),
          needs_asset=False,
          produces=(*FILE_PRODUCES, ("clips", "nombre de plans"), ("duration", "durée (s)"))),
    _validate_assemble, _run_assemble)
