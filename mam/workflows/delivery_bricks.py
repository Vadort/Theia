"""Briques de livraison : correction de sonie, sous-titres, conformité (MediaConch), empreinte, métadonnées depuis un
fichier compagnon, condition, marqueurs, rapport. Le travail sur les fichiers passe par le service transcoder du
worker (travaux média, mam.workflows.media) ; le moteur n'écrit qu'en base et dans le stockage objet (rapport)."""
from __future__ import annotations

import io
import os
import re
import uuid

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.models import AssetAttachment, AssetMarker, Folder, WorkflowRun, WorkflowStep
from mam.permissions import Right
from mam.workflows import delivery_ops as dops
from mam.workflows import media, media_ops
from mam.workflows import subtitle_formats as sf
from mam.workflows.bricks import (ACTIONS, TEMPLATE_HELP, Brick, BrickError, BrickInvalid, Param, StepContext, _check_right,
                                  _require_asset, render_template, template_errors)
from mam.workflows.media_bricks import await_job, safe_name, source_file



def _w(key: str, *values) -> tuple:
    return (key, values)


def _templates(params: dict, keys, errors: dict) -> None:
    for k in keys:
        if bad := template_errors(str(params.get(k) or "")):
            errors[k] = "variable inconnue : " + ", ".join(bad)


def _num(params: dict, key: str, default: float, lo: float, hi: float, errors: dict) -> float:
    try:
        v = float(params.get(key, default))
    except (TypeError, ValueError):
        errors[key] = "nombre attendu"
        return default
    if not lo <= v <= hi:
        errors[key] = f"entre {lo:g} et {hi:g}"
    return v


def _choice(params: dict, key: str, default: str, choices: dict, errors: dict) -> str:
    v = params.get(key) or default
    if v not in choices:
        errors[key] = "choix inconnu"
    return v


def _field_param(db: Session, params: dict, key: str, errors: dict, types=("text", "textarea")) -> str | None:
    from mam.api.metadata_field_routes import definitions
    value = params.get(key) or None
    if value:
        f = next((f for f in definitions(db) if f.key == value and f.active), None)
        if f is None or (types and f.type not in types):
            errors[key] = "choisissez un champ texte actif"
    return value


def _done_steps(ctx: StepContext):
    return list(ctx.db.scalars(select(WorkflowStep).where(WorkflowStep.run_id == uuid.UUID(ctx.run_id),
                                                          WorkflowStep.status == "succeeded")
                               .order_by(WorkflowStep.finished_at.desc(), WorkflowStep.position.desc())))


def media_source(ctx: StepContext, source: str) -> dict:
    """Comme source_file, mais « le dernier fichier produit » ignore les fichiers qui ne sont pas des médias
    (sous-titres, rapports…)."""
    return source_file(ctx, source, media_only=True)


def _readable_folder(ctx: StepContext, asset) -> None:
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.READ, "le dossier du média")


SOURCE = Param("source", "choice", "Fichier", default="original", choices=media.SOURCES)
FILENAME = Param("filename", "template", "Nom du fichier produit (sans extension)", help="Vide : nom du média. " + TEMPLATE_HELP)
FILE_PRODUCES = (("file_name", "nom du fichier produit"), ("file_ext", "extension"), ("file_size", "taille (octets)"))


def _report(checks: list[dict], passed: bool, **extra) -> dict:
    return {"passed": passed, "checks": checks, "failed": sum(1 for c in checks if not c["ok"]), **extra}


# --- Correction de sonie -----------------------------------------------------------------------------------------------

def _validate_loudness(db: Session, principal: Principal, params: dict) -> dict:
    e: dict = {}
    out = {"source": _choice(params, "source", "original", media.SOURCES, e),
           "preset": _choice(params, "preset", "ebu_r128", dops.LOUDNESS_PRESETS, e),
           "target": _num(params, "target", -23, -40, -5, e), "true_peak": _num(params, "true_peak", -1, -9, 0, e),
           "tolerance": _num(params, "tolerance", 1, 0.2, 3, e),
           "container": _choice(params, "container", "same", dops.LOUDNESS_CONTAINERS, e),
           "filename": str(params.get("filename") or "")[:200]}
    _templates(params, ("filename",), e)
    if e:
        raise BrickInvalid(e)
    return out


def _run_loudness(ctx: StepContext) -> dict:
    asset = _require_asset(ctx)
    _readable_folder(ctx, asset)
    if (ctx.output or {}).get("media_job") is None:
        src = media_source(ctx, ctx.params.get("source", "original"))
        target, peak = dops.loudness_target(ctx.params)
        ext, _, _ = dops.loudness_output(ctx.params, src.get("ext"))
        stem = render_template(ctx.params.get("filename") or "", ctx) or os.path.splitext(src.get("name") or asset.filename or asset.title)[0]
        await_job(ctx, "loudness", {"source_key": src["key"], "source_ext": src.get("ext"), "target": target, "true_peak": peak,
                                    "tolerance": ctx.params.get("tolerance", 1), "container": ctx.params.get("container", "same"),
                                    "output_key": f"{media.WORK_PREFIX}{ctx.run_id}/{uuid.uuid4().hex}.{ext}",
                                    "filename": safe_name(stem, ext)}, {"source": src.get("label")})
    job = await_job(ctx, "loudness", {})
    r = job.result or {}
    ln = r.get("loudness") or {}
    ok = bool(ln.get("ok"))
    checks = [{"key": "loudness", "label": "Sonie intégrée", "ok": ok, "value": f"{ln.get('loudness_after')} LUFS",
               "expected": f"{ln.get('target')} ± {ctx.params.get('tolerance', 1)} LU"},
              {"key": "true_peak", "label": "Crête vraie", "ok": ln.get("true_peak_after") is None or ln["true_peak_after"] <= ln["true_peak_max"] + 0.3,
               "value": f"{ln.get('true_peak_after')} dBTP", "expected": f"≤ {ln.get('true_peak_max')} dBTP"}]
    f = r.get("file") or {}
    return {"_port": "ok" if ok else "fail", "file": f, "loudness": ln, "report": _report(checks, ok),
            "vars": {k: ln.get(k) for k in ("loudness_before", "loudness_after", "true_peak_before", "true_peak_after",
                                             "gain_db", "method", "target")} | {"ok": ok},
            "message": f"{ln.get('loudness_before')} → {ln.get('loudness_after')} LUFS (gain {ln.get('gain_db', 0):+.1f} dB"
                       + (", limiteur" if ln.get("method") == "limiter" else "") + f") · {f.get('name', '')}"}


# --- Sous-titres -------------------------------------------------------------------------------------------------------

def _validate_subtitles(db: Session, principal: Principal, params: dict) -> dict:
    e: dict = {}
    mode = _choice(params, "mode", "embed", dops.SUB_MODES, e)
    out = {"mode": mode, "sub_source": _choice(params, "sub_source", "last", dops.SUB_SOURCES, e),
           "sub_asset": str(params.get("sub_asset") or "").strip()[:64],
           "source": _choice(params, "source", "original", media.SOURCES, e),
           "format": _choice(params, "format", "vtt", dops.SUB_FORMATS, e),
           "container": _choice(params, "container", "same", dops.SUB_EMBED_CONTAINERS, e),
           "language": _choice(params, "language", "fra", dops.SUB_LANGUAGES, e),
           "output": media_ops._profile_opts(params, e)["profile"],
           "text_size": _num(params, "text_size", 5, 2, 12, e), "position": _choice(params, "position", "bottom", dops.SUB_POSITIONS, e),
           "margin": _num(params, "margin", 5, 0, 30, e), "box": bool(params.get("box", True)),
           "filename": str(params.get("filename") or "")[:200],
           "page": str(params.get("page") or "").strip(), "sub_start": str(params.get("sub_start") or "").strip(),
           "tc_start": str(params.get("tc_start") or "").strip(),
           "stl_fps": _choice(params, "stl_fps", "25", STL_RATES, e),
           "stl_display": _choice(params, "stl_display", "teletext", sf.STL_DISPLAY, e)}
    if out["page"] and not re.fullmatch(r"[1-8]\d\d", out["page"]):
        e["page"] = "page Teletext de 100 à 899"
    for key in ("sub_start", "tc_start"):
        try:
            sf.parse_start(out[key])
        except ValueError as exc:
            e[key] = str(exc)
    if out["sub_source"] == "asset" and not out["sub_asset"]:
        e["sub_asset"] = "indiquez l'ID court du média sous-titre (ex. A1B2C3)"
    _templates(params, ("filename", "sub_asset"), e)
    if e:
        raise BrickInvalid(e)
    return out


STL_RATES = {"25": "25 images par seconde (STL25.01)", "30": "29,97 images par seconde (STL30.01)"}


def _subtitle_file(ctx: StepContext) -> dict:
    if ctx.params.get("sub_source") == "asset":
        from mam.workflows.advanced_bricks import find_asset
        a = find_asset(ctx, render_template(ctx.params["sub_asset"], ctx))
        ext = os.path.splitext(a.filename or "")[1].lstrip(".").lower()
        if ext not in dops.SUB_EXTS:
            raise BrickError(f"« {a.filename} » n'est pas un sous-titre lisible (SRT, WebVTT, ASS, EBU-STL, SCC)")
        return {"key": a.storage_key, "ext": ext, "name": a.filename}
    for step in _done_steps(ctx):
        out = step.output or {}
        cands = [out.get("file")] + list((out.get("files") or {}).values() if isinstance(out.get("files"), dict) else [])
        for f in cands:
            if isinstance(f, dict) and f.get("key") and (f.get("ext") or "").lower() in dops.SUB_EXTS:
                return f
    raise BrickError("aucun sous-titre produit avant cette brique : placez une « Transcription » avant, ou choisissez un média sous-titre")


def _run_subtitles(ctx: StepContext) -> dict:
    o = dict(ctx.params)
    if (ctx.output or {}).get("media_job") is None:
        inside = o.get("sub_source") == "video"
        sub = {} if inside else _subtitle_file(ctx)
        asset = ctx.asset
        params: dict = {"options": o, "sub_key": sub.get("key"), "sub_ext": (sub.get("ext") or "srt").lower()}
        src = None
        if o["mode"] != "convert" or inside:
            asset = _require_asset(ctx)
            _readable_folder(ctx, asset)
            src = media_source(ctx, o.get("source", "original"))
            params.update(source_key=src["key"], source_ext=src.get("ext"))
        if o["mode"] == "burn":
            errors: dict = {}
            enc = media_ops._profile_opts(o, errors)
            if errors:
                raise BrickError("format de sortie : " + " ; ".join(errors.values()))
            params["enc"] = enc
            ext = media.CONTAINERS[enc["container"]][1]
        else:
            try:
                ext, _ = dops.subtitle_output(o, (src or {}).get("ext"))
            except ValueError as exc:
                raise BrickError(str(exc)) from None
        base = (src or {}).get("name") or sub.get("name") or (asset.filename if asset else "sous-titres")
        stem = render_template(o.get("filename") or "", ctx) or os.path.splitext(base)[0] + ("_st" if o["mode"] != "convert" else "")
        params.update(output_key=f"{media.WORK_PREFIX}{ctx.run_id}/{uuid.uuid4().hex}.{ext}", filename=safe_name(stem, ext))
        await_job(ctx, "subtitles", params, {"source": (src or {}).get("label")})
    job = await_job(ctx, "subtitles", {})
    if (job.result or {}).get("empty"):
        return {"message": "aucune réplique dans les sous-titres : étape sans effet"}
    f = (job.result or {}).get("file") or {}
    return {"file": f, "message": f"{dops.SUB_MODES[o['mode']].split(' (')[0]} : {f.get('name', '')}"}


# --- Conformité de livraison (MediaConch) ------------------------------------------------------------------------------

def _validate_conform(db: Session, principal: Principal, params: dict) -> dict:
    e: dict = {}
    profile = _choice(params, "profile", "web_h264", dops.CONFORM_PROFILES, e)
    rules_text = str(params.get("rules") or "")[:8000]
    rules, errs = dops.parse_rules(rules_text)
    if errs:
        e["rules"] = "; ".join(list(errs.values())[:3])
    if profile == "custom" and not rules and "rules" not in e:
        e["rules"] = "indiquez au moins une règle (ou choisissez un profil)"
    out = {"source": _choice(params, "source", "original", media.SOURCES, e), "profile": profile, "rules": rules_text}
    if e:
        raise BrickInvalid(e)
    return out


def _run_conform(ctx: StepContext) -> dict:
    asset = _require_asset(ctx)
    _readable_folder(ctx, asset)
    label, base = dops.CONFORM_PROFILES[ctx.params.get("profile", "web_h264")]
    if (ctx.output or {}).get("media_job") is None:
        src = media_source(ctx, ctx.params.get("source", "original"))
        rules, _ = dops.parse_rules("\n".join(base) + "\n" + (ctx.params.get("rules") or ""))
        await_job(ctx, "conform", {"source_key": src["key"], "source_ext": src.get("ext"), "rules": rules,
                                   "name": label.split(" :")[0]}, {"source": src.get("label")})
    job = await_job(ctx, "conform", {})
    r = (job.result or {}).get("conform") or {}
    checks = [{"key": f"r{i}", "label": x["name"], "ok": x["outcome"] == "pass", "value": x.get("actual"),
               "expected": x.get("requested")} for i, x in enumerate(r.get("rules") or [])]
    passed = bool(r.get("passed"))
    return {"_port": "pass" if passed else "fail", "report": _report(checks, passed, profile=label.split(" :")[0]),
            "vars": {"passed": passed, "failed": r.get("failed", 0), "rules": r.get("total", 0),
                     "first_failure": r.get("first_failure", "")},
            "message": "conforme" if passed else f"non conforme : {r.get('failed', 0)} règle(s) sur {r.get('total', 0)}, "
                                                   f"dont « {r.get('first_failure', '')} »"}


# --- Empreinte ----------------------------------------------------------------------------------------------------------

CHECKSUM_SOURCES = {**media.SOURCES, "deposit": "Le dernier fichier déposé sur un stockage (brique « Déposer »)"}
CHECKSUM_MODES = {"compute": "Calculer", "verify": "Vérifier contre une valeur attendue"}


def _validate_checksum(db: Session, principal: Principal, params: dict) -> dict:
    e: dict = {}
    out = {"source": _choice(params, "source", "original", CHECKSUM_SOURCES, e),
           "algo": _choice(params, "algo", "md5", dops.HASH_ALGOS, e),
           "mode": _choice(params, "mode", "compute", CHECKSUM_MODES, e),
           "expected": str(params.get("expected") or "").strip()[:300], "field": _field_param(db, params, "field", e)}
    if out["mode"] == "verify" and not out["expected"]:
        e["expected"] = "indiquez la valeur attendue (ex. {asset.fields.md5} ou {var.empreinte.hash})"
    _templates(params, ("expected",), e)
    if e:
        raise BrickInvalid(e)
    return out


def _checksum_source(ctx: StepContext, source: str) -> dict:
    if source != "deposit":
        return source_file(ctx, source, media_only=True, packages=True)     # paquet IMF, DCP ou Avid : empreinte de son archive ZIP
    from mam.storages.files import external_key
    for step in _done_steps(ctx):
        out = step.output or {}
        if step.brick == "media.deposit" and out.get("storage_id") and out.get("path"):
            if out.get("count"):
                raise BrickError("le dernier dépôt est un paquet de plusieurs fichiers (IMF, DCP ou Avid) : placez « Empreinte » avant « Déposer »")
            return {"key": external_key(uuid.UUID(out["storage_id"]), out["path"]), "size": out.get("size"),
                    "label": f"{out.get('storage')} › {out.get('path')}"}
    raise BrickError("aucun fichier déposé avant cette brique : placez une brique « Déposer » avant")


def _run_checksum(ctx: StepContext) -> dict:
    asset = _require_asset(ctx)
    _readable_folder(ctx, asset)
    p = ctx.params
    if (ctx.output or {}).get("media_job") is None:
        src = _checksum_source(ctx, p.get("source", "original"))
        await_job(ctx, "checksum", {"source_key": src["key"], "size": src.get("size"), "algo": p.get("algo", "md5")},
                  {"source": f"{src.get('label')} (archive ZIP du paquet)" if src.get("package") else src.get("label")})
    job = await_job(ctx, "checksum", {})
    c = dict((job.result or {}).get("checksum") or {})
    c["algo_label"] = dops.HASH_ALGOS[c.get("algo", "md5")].split(" ")[0]
    out = {"checksum": c, "source": (ctx.output or {}).get("source"),
           "vars": {"hash": c.get("hash"), "algo": c.get("algo"), "size": c.get("size")}}
    msg = f"{c['algo_label']} {c.get('hash')}"
    if p.get("mode") == "verify":
        expected = render_template(p["expected"], ctx).strip().lower()
        match = bool(expected) and expected == (c.get("hash") or "").lower()
        c.update(expected=expected or "(vide)", match=match)
        out["vars"]["match"] = match
        out["_port"] = "out" if match else "mismatch"
        msg += " · identique" if match else f" · DIFFÉRENTE de {expected or '(vide)'}"
    if p.get("field"):
        from mam.workflows.integrations import _write_fields
        out["saved"] = _write_fields(ctx, {p["field"]: c.get("hash")})
        msg += f" · écrite dans « {p['field']} »"
    out["message"] = msg
    return out


# --- Métadonnées depuis un fichier compagnon ---------------------------------------------------------------------------

SIDECAR_LOCATIONS = {"beside": "À côté de l'original (même nom, stockage SMB/NFS)", "asset": "Un média de Theia (ID court)"}


def _validate_sidecar(db: Session, principal: Principal, params: dict) -> dict:
    from mam.api.metadata_field_routes import definitions
    e: dict = {}
    mapping, errs = dops.parse_mapping(str(params.get("mapping") or "")[:8000])
    if errs:
        e["mapping"] = "; ".join(list(errs.values())[:3])
    elif not mapping:
        e["mapping"] = "indiquez au moins une correspondance (ex. programme = Programme/Titre)"
    active = {f.key for f in definitions(db) if f.active}
    unknown = [f for f, _ in mapping if f not in active]
    if unknown and "mapping" not in e:
        e["mapping"] = "champs inconnus ou inactifs : " + ", ".join(unknown[:5])
    exts = [x.strip().lstrip(".").lower() for x in str(params.get("extensions") or "xml,json,csv").split(",") if x.strip()]
    if not exts or any(not x.isalnum() or len(x) > 8 for x in exts):
        e["extensions"] = "extensions séparées par des virgules (ex. xml,json,csv)"
    out = {"location": _choice(params, "location", "beside", SIDECAR_LOCATIONS, e),
           "sidecar_asset": str(params.get("sidecar_asset") or "").strip()[:64], "extensions": ",".join(exts[:6]),
           "format": _choice(params, "format", "auto", dops.SIDECAR_FORMATS, e), "mapping": str(params.get("mapping") or "")[:8000],
           "match_column": str(params.get("match_column") or "").strip()[:100],
           "match_value": str(params.get("match_value") or "{asset.filename}")[:300],
           "fail_missing": bool(params.get("fail_missing", False))}
    if out["location"] == "asset" and not out["sidecar_asset"]:
        e["sidecar_asset"] = "indiquez l'ID court du média (ex. A1B2C3)"
    _templates(params, ("sidecar_asset", "match_value"), e)
    if e:
        raise BrickInvalid(e)
    return out


def _run_sidecar(ctx: StepContext) -> dict:
    asset = _require_asset(ctx)
    _readable_folder(ctx, asset)
    p = ctx.params
    if (ctx.output or {}).get("media_job") is None:
        if p.get("location") == "asset":
            from mam.workflows.advanced_bricks import find_asset
            a = find_asset(ctx, render_template(p["sidecar_asset"], ctx))
            cands = [a.storage_key]
            name = a.filename
        else:
            if not (asset.storage_key or "").startswith("storages/"):
                raise BrickError("l'original est dans le stockage de Theia (dépôt) : aucun fichier compagnon à côté ; "
                                 "déposez-le comme média et choisissez « Un média de Theia »")
            stem = os.path.splitext(asset.storage_key)[0]
            cands = [f"{stem}.{x}" for x in p["extensions"].split(",")] + [f"{stem}.{x.upper()}" for x in p["extensions"].split(",")]
            name = None
        await_job(ctx, "sidecar", {"candidates": cands}, {"name": name})
    job = await_job(ctx, "sidecar", {})
    r = job.result or {}
    if not r.get("found"):
        if p.get("fail_missing"):
            raise BrickError("fichier compagnon introuvable (" + ", ".join(p["extensions"].split(",")) + ")")
        return {"_port": "missing", "found": False, "message": "aucun fichier compagnon"}
    key = r["key"]
    fmt = p.get("format", "auto")
    if fmt == "auto":
        ext = os.path.splitext((ctx.output or {}).get("name") or key)[1].lstrip(".").lower()
        fmt = ext if ext in ("json", "xml", "csv") else "xml"
    mapping, _ = dops.parse_mapping(p["mapping"])
    try:
        values = dops.sidecar_values(r.get("text") or "", fmt, mapping, p.get("match_column") or "",
                                     render_template(p.get("match_value") or "", ctx))
    except ValueError as exc:
        raise BrickError(f"fichier compagnon illisible : {exc}") from None
    found = {k: str(v)[:10000] for k, v in values.items() if v not in (None, "")}
    missing = [k for k, v in values.items() if v in (None, "")]
    saved = []
    if found:
        from mam.workflows.integrations import _write_fields
        saved = _write_fields(ctx, found)
    return {"found": True, "sidecar": key.rsplit("/", 1)[-1], "saved": saved, "missing": missing,
            "vars": {**{k: v for k, v in found.items()}, "missing_count": len(missing)},
            "message": f"{key.rsplit('/', 1)[-1]} : {len(found)} champ(s) lu(s)" + (f", absents : {', '.join(missing[:5])}" if missing else "")}


# --- Condition -----------------------------------------------------------------------------------------------------------

def _validate_condition(db: Session, principal: Principal, params: dict) -> dict:
    e: dict = {}
    text = str(params.get("conditions") or "")[:4000]
    conds, errs = dops.parse_conditions(text)
    if errs:
        e["conditions"] = "; ".join(list(errs.values())[:3])
    elif not conds:
        e["conditions"] = "indiquez au moins une condition (ex. {var.analyse.loudness} > -23)"
    else:
        bad = sorted({n for a, _, b in conds for n in template_errors(a) + template_errors(b)})
        if bad:
            e["conditions"] = "variable inconnue : " + ", ".join(bad)
    out = {"conditions": text, "mode": _choice(params, "mode", "all", dops.COND_MODES, e)}
    if e:
        raise BrickInvalid(e)
    return out


def _run_condition(ctx: StepContext) -> dict:
    conds, _ = dops.parse_conditions(ctx.params["conditions"])
    results = []
    for a, op, b in conds:
        va, vb = render_template(a, ctx), render_template(b, ctx)
        results.append((a, op, b, va, vb, dops.condition_holds(va, op, vb)))
    holds = all(r[5] for r in results) if ctx.params.get("mode", "all") == "all" else any(r[5] for r in results)
    detail = [f"{'✓' if ok else '✗'} {va or '(vide)'} {op} {vb}".strip() for _, op, _, va, vb, ok in results]
    return {"_port": "yes" if holds else "no", "result": holds, "message": " · ".join(detail)[:500]}


# --- Marqueurs ---------------------------------------------------------------------------------------------------------

MARKER_TARGETS = {"player": "Marqueurs du lecteur (fiche du média)", "field": "Un champ de métadonnées (texte)",
                  "both": "Les deux"}
_DEFECT_LABELS = {"black": "Noir", "freeze": "Image figée", "silence": "Silence"}


def _validate_markers(db: Session, principal: Principal, params: dict) -> dict:
    e: dict = {}
    out = {"defects": bool(params.get("defects", True)), "pse": bool(params.get("pse", True)),
           "scenes": bool(params.get("scenes", False)), "scene_source": _choice(params, "scene_source", "proxy", media.SOURCES, e),
           "scene_threshold": _num(params, "scene_threshold", 40, 10, 90, e),
           "target": _choice(params, "target", "player", MARKER_TARGETS, e), "replace": bool(params.get("replace", True))}
    out["field"] = _field_param(db, params, "field", e)
    if out["target"] in ("field", "both") and not out["field"]:
        e["field"] = "choisissez le champ qui recevra les marqueurs (de préférence « texte long »)"
    if not (out["defects"] or out["pse"] or out["scenes"]):
        e["defects"] = "choisissez au moins une source de marqueurs"
    if e:
        raise BrickInvalid(e)
    return out


def collect_markers(steps, scenes: list[float] | None = None, offset: float = 0.0) -> list[dict]:
    """Marqueurs depuis les briques de détection déjà faites (défauts, contrôle qualité, PSE) et les plans ; `offset` :
    début du subclip (instants des analyses comptés depuis le début du segment, marqueurs posés sur le média parent)."""
    out: list[dict] = []
    for step in steps:
        rep = (step.output or {}).get("report") if isinstance(step.output, dict) else None
        if not isinstance(rep, dict):
            continue
        if step.brick in ("media.detect", "media.qc"):
            for c in rep.get("checks") or []:
                if c.get("key") in _DEFECT_LABELS and isinstance(c.get("value"), list):
                    for seg in c["value"]:
                        if isinstance(seg, (list, tuple)) and len(seg) == 2:
                            a, b = float(seg[0]), float(seg[1])
                            out.append({"tc": round(a, 3), "duration": round(b - a, 3), "kind": c["key"],
                                        "label": f"{_DEFECT_LABELS[c['key']]} ({b - a:.1f} s)"})
        elif step.brick == "media.pse":
            for seg in rep.get("segments") or []:
                a, b = float(seg[0]), float(seg[1])
                out.append({"tc": round(a, 3), "duration": round(b - a, 3), "kind": "pse", "label": "PSE : flashs à vérifier"})
    for i, t in enumerate(scenes or [], 1):
        out.append({"tc": t, "duration": None, "kind": "scene", "label": f"Plan {i + 1}"})
    for m in out:
        m["tc"] = round(m["tc"] + offset, 3)
    seen, unique = set(), []
    for m in sorted(out, key=lambda m: (m["tc"], m["kind"])):
        k = (m["kind"], m["tc"])
        if k not in seen:
            seen.add(k)
            unique.append(m)
    return unique[:dops.MAX_MARKERS]


def _run_markers(ctx: StepContext) -> dict:
    asset = _require_asset(ctx)
    p = ctx.params
    scenes = None
    if p.get("scenes"):
        _readable_folder(ctx, asset)
        if (ctx.output or {}).get("media_job") is None:
            src = media_source(ctx, p.get("scene_source", "proxy"))
            await_job(ctx, "scenes", {"source_key": src["key"], "source_ext": src.get("ext"),
                                      "threshold": float(p.get("scene_threshold", 40)) / 100}, {"source": src.get("label")})
        scenes = (await_job(ctx, "scenes", {}).result or {}).get("scenes") or []
    steps = [s for s in _done_steps(ctx) if (p.get("defects") and s.brick in ("media.detect", "media.qc"))
             or (p.get("pse") and s.brick == "media.pse")]
    marks = collect_markers(steps, scenes, float(ctx.clip["tc_in"]) if ctx.clip and not asset.subclip_id else 0.0)
    target = p.get("target", "player")
    out: dict = {"count": len(marks), "vars": {"count": len(marks), "scenes": len(scenes or []),
                                               "defects": sum(1 for m in marks if m["kind"] in _DEFECT_LABELS),
                                               "pse": sum(1 for m in marks if m["kind"] == "pse")}}
    if target in ("player", "both"):
        _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.EDIT, "le dossier du média")
        run = ctx.db.get(WorkflowRun, uuid.UUID(ctx.run_id)) if ctx.run_id else None
        wf_id = run.workflow_id if run else None
        if p.get("replace", True) and wf_id:
            ctx.db.execute(delete(AssetMarker).where(AssetMarker.asset_id == asset.id, AssetMarker.workflow_id == wf_id))
        for m in marks:
            ctx.db.add(AssetMarker(asset_id=asset.id, tc=m["tc"], duration=m["duration"], kind=m["kind"], label=m["label"][:255],
                                   source=(ctx.workflow_name + (f" — {ctx.clip['title']}" if ctx.clip else ""))[:255] or None,
                                   workflow_id=wf_id))
    if target in ("field", "both") and p.get("field"):
        from mam.workflows.integrations import _write_fields
        text = "\n".join(f"{media_ops.fmt_seconds(m['tc'])}  {m['label']}" for m in marks) or "aucun marqueur"
        out["saved"] = _write_fields(ctx, {p["field"]: text[:100_000]})
    out["message"] = (f"{len(marks)} marqueur(s)" + (f" dont {out['vars']['scenes']} plan(s)" if scenes else "")
                      + {"player": " sur le lecteur", "field": f" dans « {p.get('field')} »", "both": f" (lecteur et « {p.get('field')} »)"}[target])
    return out


# --- Rapport -----------------------------------------------------------------------------------------------------------

REPORT_FORMATS = {"pdf": "PDF", "html": "HTML", "both": "PDF et HTML"}


def _validate_report(db: Session, principal: Principal, params: dict) -> dict:
    e: dict = {}
    out = {"format": _choice(params, "format", "pdf", REPORT_FORMATS, e),
           "title": str(params.get("title") or "Rapport de livraison — {asset.title}")[:300],
           "attach": bool(params.get("attach", True)), "steps": bool(params.get("steps", True)),
           "filename": str(params.get("filename") or "")[:200]}
    _templates(params, ("title", "filename"), e)
    if e:
        raise BrickInvalid(e)
    return out


def make_report(ctx: StepContext, fmt: str, title: str, steps_too: bool, attach: bool, filename: str = "") -> list[dict]:
    """Produit le rapport de l'exécution (étapes faites jusqu'ici) ; pièce jointe du média si `attach`. Renvoie les
    fichiers [{key, name, ext, mime, size, attachment_id}]."""
    from mam.storage import get_storage
    from mam.workflows import report
    asset = ctx.asset
    steps = list(ctx.db.scalars(select(WorkflowStep).where(WorkflowStep.run_id == uuid.UUID(ctx.run_id))
                                .order_by(WorkflowStep.position))) if ctx.run_id else []
    labels = {}
    for n in (ctx.graph or {}).get("nodes") or []:
        labels[n.get("id")] = n.get("alias")
    marks = []
    if asset is not None:
        marks = [{"tc": m.tc, "duration": m.duration, "label": m.label}
                 for m in ctx.db.scalars(select(AssetMarker).where(AssetMarker.asset_id == asset.id).order_by(AssetMarker.tc))]
    rep = report.build(asset, steps, ctx.workflow_name, ctx.run_id, ctx.now, render_template(title, ctx) or "Rapport",
                       steps_too, marks, ctx.clip)
    stem = render_template(filename or "", ctx) or (os.path.splitext(asset.filename or asset.title)[0] + "_rapport" if asset else "rapport")
    files = []
    storage = get_storage()
    for ext in (("pdf", "html") if fmt == "both" else (fmt,)):
        data = report.to_pdf(rep) if ext == "pdf" else report.to_html(rep)
        mime = "application/pdf" if ext == "pdf" else "text/html"
        name = safe_name(stem, ext)
        key = (f"attachments/{asset.id}/{uuid.uuid4().hex}.{ext}" if attach and asset is not None
               else f"{media.WORK_PREFIX}{ctx.run_id}/{uuid.uuid4().hex}.{ext}")
        storage.put(key, io.BytesIO(data), mime)
        f = {"key": key, "name": name, "ext": ext, "mime": mime, "size": len(data)}
        if attach and asset is not None:
            att = AssetAttachment(asset_id=asset.id, name=name, storage_key=key, mime_type=mime, size_bytes=len(data),
                                  source=ctx.workflow_name[:255] or None, run_id=uuid.UUID(ctx.run_id) if ctx.run_id else None)
            ctx.db.add(att)
            ctx.db.flush()
            f["attachment_id"] = str(att.id)
        files.append(f)
    return files


def _run_report(ctx: StepContext) -> dict:
    asset = _require_asset(ctx)
    p = ctx.params
    if p.get("attach", True):
        _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.EDIT, "le dossier du média")
    files = make_report(ctx, p.get("format", "pdf"), p.get("title") or "", p.get("steps", True), p.get("attach", True),
                        p.get("filename") or "")
    return {"report_files": files, "vars": {"name": files[0]["name"] if files else ""},
            "message": " + ".join(f["name"] for f in files) + (" · joint au média" if p.get("attach", True) else "")}


# --- Catalogue ----------------------------------------------------------------------------------------------------------

DELIVERY_ACTIONS = {
    "media.loudness": (Brick("media.loudness", "action", "Correction de sonie",
                             "Mesure la sonie EBU R 128 du mixage principal et la corrige vers la cible (−23 LUFS…) : gain "
                             "linéaire si la crête vraie le permet, sinon gain et limiteur de crêtes. Image recopiée sans "
                             "réencodage, son réencodé dans le même format (PCM reste PCM). Vérifie le résultat.",
                             "volume", "Traitements",
                             (SOURCE, Param("preset", "choice", "Norme", default="ebu_r128",
                                            choices={k: v[0] for k, v in dops.LOUDNESS_PRESETS.items()}),
                              Param("target", "number", "Sonie cible (LUFS)", default=-23, min=-40, max=-5, when=_w("preset", "custom")),
                              Param("true_peak", "number", "Crête vraie maximale (dBTP)", default=-1, min=-9, max=0, when=_w("preset", "custom")),
                              Param("tolerance", "number", "Tolérance du contrôle (LU)", default=1, min=0, max=3),
                              Param("container", "choice", "Conteneur", default="same", choices=dops.LOUDNESS_CONTAINERS),
                              FILENAME),
                             outputs=(("ok", "conforme"), ("fail", "hors tolérance")),
                             produces=(("loudness_before", "sonie avant (LUFS)"), ("loudness_after", "sonie après (LUFS)"),
                                       ("true_peak_after", "crête vraie après (dBTP)"), ("gain_db", "gain appliqué (dB)"),
                                       ("method", "linear ou limiter"), *FILE_PRODUCES)),
                       _validate_loudness, _run_loudness),
    "media.subtitles": (Brick("media.subtitles", "action", "Sous-titres",
                              "Incruste les sous-titres dans l'image, les intègre comme piste (MP4, MOV, MKV) ou convertit "
                              "le fichier (SRT, WebVTT, TTML, ASS, EBU-STL, SCC). Sous-titres : ceux de la brique « Transcription », "
                              "un média sous-titre de Theia, ou ceux que contient la vidéo (Teletext, CEA-608, piste).", "list", "Traitements",
                              (Param("mode", "choice", "Opération", default="embed", choices=dops.SUB_MODES),
                               Param("sub_source", "choice", "Sous-titres", default="last", choices=dops.SUB_SOURCES),
                               Param("sub_asset", "template", "Média sous-titre (ID court)", when=_w("sub_source", "asset"),
                                     help="SRT, WebVTT, ASS, EBU-STL ou SCC déposé dans Theia ; ID visible sur sa fiche."),
                               Param("sub_start", "text", "Timecode de début de ces sous-titres", when=_w("sub_source", "asset"),
                                     help="EBU-STL et SCC : timecode de la première image, ex. 10:00:00:00. Vide : celui inscrit "
                                          "dans l'EBU-STL, sinon 00:00:00:00."),
                               Param("page", "text", "Page Teletext", when=_w("sub_source", "video"),
                                     help="Ex. 888. Vide : les pages de sous-titres."),
                               Param("source", "choice", "Vidéo", default="original", choices=media.SOURCES),
                               Param("format", "choice", "Format produit", default="vtt", choices=dops.SUB_FORMATS, when=_w("mode", "convert")),
                               Param("tc_start", "text", "Timecode de la première image", when=_w("format", "stl", "scc"), when_also=_w("mode", "convert"),
                                     help="Ex. 10:00:00:00 pour un PAD. Vide : 00:00:00:00."),
                               Param("stl_display", "choice", "Type d'EBU-STL", default="teletext", choices=sf.STL_DISPLAY,
                                     when=_w("format", "stl"), when_also=_w("mode", "convert")),
                               Param("stl_fps", "choice", "Cadence de l'EBU-STL", default="25", choices=STL_RATES,
                                     when=_w("format", "stl"), when_also=_w("mode", "convert")),
                               Param("container", "choice", "Conteneur", default="same", choices=dops.SUB_EMBED_CONTAINERS, when=_w("mode", "embed")),
                               Param("language", "choice", "Langue", default="fra", choices=dops.SUB_LANGUAGES),
                               Param("output", "choice", "Format de sortie", default="h264_web", choices=media_ops.OUTPUT_PROFILES, when=_w("mode", "burn")),
                               Param("text_size", "number", "Taille du texte (% de la hauteur)", default=5, min=2, max=12, when=_w("mode", "burn")),
                               Param("position", "choice", "Position", default="bottom", choices=dops.SUB_POSITIONS, when=_w("mode", "burn")),
                               Param("margin", "number", "Marge (% de la hauteur)", default=5, min=0, max=30, when=_w("mode", "burn")),
                               Param("box", "bool", "Fond sombre derrière le texte", default=True, when=_w("mode", "burn")),
                               FILENAME),
                              produces=FILE_PRODUCES),
                        _validate_subtitles, _run_subtitles),
    "media.conform": (Brick("media.conform", "action", "Conformité de livraison",
                            "Vérifie le fichier contre un profil de diffuseur avec MediaConch (MediaArea, libre) : conteneur, "
                            "codecs, résolution, cadence, débit, pistes son… Profil prêt à l'emploi et / ou règles en clair "
                            "sur les champs MediaInfo. Sorties « conforme » / « non conforme », rapport règle par règle.",
                            "check", "Traitements",
                            (SOURCE, Param("profile", "choice", "Profil", default="web_h264",
                                           choices={k: v[0] for k, v in dops.CONFORM_PROFILES.items()}),
                             Param("rules", "code", "Règles en plus (facultatif)", help=dops.CONFORM_RULES_HELP)),
                            outputs=(("pass", "conforme"), ("fail", "non conforme")),
                            produces=(("passed", "conforme (oui / non)"), ("failed", "règles en échec"), ("rules", "règles contrôlées"),
                                      ("first_failure", "1re règle en échec"))),
                      _validate_conform, _run_conform),
    "media.checksum": (Brick("media.checksum", "action", "Empreinte (fixité)",
                             "Calcule l'empreinte MD5, SHA-1, SHA-256 ou xxHash64 d'un fichier (original, proxy, fichier "
                             "produit ou copie déposée sur un stockage) ; l'écrit dans un champ et / ou la compare à une "
                             "valeur attendue : contrôle d'archive, vérification d'une copie.", "check", "Traitements",
                             (Param("source", "choice", "Fichier", default="original", choices=CHECKSUM_SOURCES),
                              Param("algo", "choice", "Algorithme", default="md5", choices=dops.HASH_ALGOS),
                              Param("mode", "choice", "Opération", default="compute", choices=CHECKSUM_MODES),
                              Param("expected", "template", "Valeur attendue", when=_w("mode", "verify"),
                                    help="Ex. {asset.fields.md5} ou {var.empreinte_original.hash} (brique nommée). " + TEMPLATE_HELP),
                              Param("field", "field", "Écrire l'empreinte dans le champ (facultatif)", field_types=("text", "textarea"))),
                             outputs=(("out", ""), ("mismatch", "différente (mode Vérifier)")),
                             produces=(("hash", "empreinte"), ("algo", "algorithme"), ("size", "taille lue (octets)"),
                                       ("match", "identique (oui / non)"))),
                       _validate_checksum, _run_checksum),
    "metadata.sidecar": (Brick("metadata.sidecar", "action", "Métadonnées depuis un fichier compagnon",
                               "Lit un XML, JSON ou CSV livré avec le média (même nom, à côté de l'original sur son stockage, "
                               "ou déposé dans Theia) et remplit les champs : une ligne « champ = chemin » par information.",
                               "edit", "Métadonnées",
                               (Param("location", "choice", "Fichier compagnon", default="beside", choices=SIDECAR_LOCATIONS),
                                Param("extensions", "text", "Extensions essayées", default="xml,json,csv", when=_w("location", "beside")),
                                Param("sidecar_asset", "template", "Média compagnon (ID court)", when=_w("location", "asset")),
                                Param("format", "choice", "Format", default="auto", choices=dops.SIDECAR_FORMATS),
                                Param("mapping", "code", "Correspondances (champ = chemin)", required=True,
                                      help="Une ligne par champ (clé du champ = chemin). XML : programme = Programme/Titre, "
                                           "//Titre (n'importe où), Programme/@id (attribut), Item[2]/Nom. JSON : "
                                           "programme = programme.titre, items.0.nom. CSV : programme = Titre (nom de colonne)."),
                                Param("match_column", "text", "CSV : colonne qui désigne le média", when=_w("format", "csv"),
                                      help="Vide : 1re ligne du fichier. Sinon la ligne dont cette colonne vaut la valeur ci-dessous."),
                                Param("match_value", "template", "CSV : valeur cherchée", default="{asset.filename}", when=_w("format", "csv")),
                                Param("fail_missing", "bool", "Échec si le fichier compagnon est absent", default=False)),
                               outputs=(("out", ""), ("missing", "fichier absent")),
                               produces=(("missing_count", "champs absents du fichier"),)),
                         _validate_sidecar, _run_sidecar),
    "flow.condition": (Brick("flow.condition", "action", "Condition",
                             "Compare des variables (sonie, durée, résultat d'un contrôle, métadonnée…) et choisit la "
                             "sortie « vrai » ou « faux ». Ex. {var.analyse.loudness} > -23 ; {var.qc.passed} = oui.",
                             "branch", "Contrôle",
                             (Param("conditions", "code", "Conditions (une par ligne)", required=True, help=dops.COND_HELP),
                              Param("mode", "choice", "Il faut", default="all", choices=dops.COND_MODES)),
                             needs_asset=False, outputs=(("yes", "vrai"), ("no", "faux")),
                             produces=(("result", "résultat (oui / non)"),)),
                       _validate_condition, _run_condition),
    "markers.add": (Brick("markers.add", "action", "Marqueurs",
                          "Pose les défauts (noirs, figés, silences), les alertes PSE trouvés par les briques précédentes "
                          "et, si demandé, les changements de plan, à leur timecode : sur la timeline du lecteur et / ou "
                          "dans un champ de métadonnées.", "flag", "Médias",
                          (Param("defects", "bool", "Défauts (briques « Silences, noirs et figés », « Contrôle qualité »)", default=True),
                           Param("pse", "bool", "Alertes PSE (brique « PSE »)", default=True),
                           Param("scenes", "bool", "Changements de plan (détectés par cette brique, sur le worker)", default=False),
                           Param("scene_source", "choice", "Fichier analysé pour les plans", default="proxy", choices=media.SOURCES,
                                 when=_w("scenes", True)),
                           Param("scene_threshold", "number", "Sensibilité des plans (% de changement)", default=40, min=10, max=90,
                                 when=_w("scenes", True), help="Plus bas : plus de plans détectés (fondus, mouvements)."),
                           Param("target", "choice", "Poser dans", default="player", choices=MARKER_TARGETS),
                           Param("field", "field", "Champ de métadonnées", field_types=("text", "textarea"), when=_w("target", "field", "both")),
                           Param("replace", "bool", "Remplacer les marqueurs déjà posés par ce workflow", default=True,
                                 when=_w("target", "player", "both"))),
                          produces=(("count", "marqueurs posés"), ("defects", "défauts"), ("pse", "alertes PSE"), ("scenes", "plans"))),
                    _validate_markers, _run_markers),
    "report.create": (Brick("report.create", "action", "Rapport",
                            "Produit un rapport PDF et / ou HTML de l'exécution : propriétés techniques, sonie, contrôle "
                            "qualité, défauts, PSE, conformité, empreintes, marqueurs, étapes. Joint au média (fiche, "
                            "« Pièces jointes ») ; le Send to avec PAD peut le livrer à côté du fichier.", "file", "Médias",
                            (Param("format", "choice", "Format", default="pdf", choices=REPORT_FORMATS),
                             Param("title", "template", "Titre", default="Rapport de livraison — {asset.title}", help=TEMPLATE_HELP),
                             Param("steps", "bool", "Lister toutes les étapes", default=True),
                             Param("attach", "bool", "Joindre au média (fiche, « Pièces jointes »)", default=True),
                             Param("filename", "template", "Nom du fichier (sans extension)", help="Vide : <média>_rapport. " + TEMPLATE_HELP)),
                            produces=(("name", "nom du rapport"),)),
                      _validate_report, _run_report),
}

ACTIONS.update(DELIVERY_ACTIONS)
