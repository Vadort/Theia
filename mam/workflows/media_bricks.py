"""Briques « Traitements » des workflows (lot 3) : transcodage, contrôle qualité, création d'asset, copie physique,
copie virtuelle, dépôt sur un stockage. Le travail lourd est confié au service transcoder du nœud media
(`workflow_media_jobs`, mam.workflows.media) : l'étape reste « en action » jusqu'à la fin du travail, puis reprend.

Fichier courant : un transcodage produit un fichier de travail (stockage objet, « workflow/<run>/… », nettoyé après
JOBS_RETENTION_DAYS jours, comme les jobs). Les briques suivantes peuvent le prendre comme source (« le dernier fichier produit »).
"""
import io
import os
import re
import unicodedata
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.mediatypes import mime_for
from mam.models import (Asset, AssetAttachment, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, FileCheck, Folder, Storage,
                        WorkflowMediaJob, WorkflowStep)
from mam.permissions import Right, effective_rights
from mam.workflows import grouping, media
from mam.workflows.bricks import (ACTIONS, TEMPLATE_HELP, Brick, BrickError, BrickInvalid, Param, Postpone, StepContext, _check_right,
                                  _folder, _require_asset, _text_param, log, render_template, require_indexed)

MEDIA_RECHECK_SECONDS = 5
FOLDER_TARGETS = {"media": "Le dossier du média", "fixed": "Un dossier choisi"}
COPY_TARGETS = {**FOLDER_TARGETS, "storage": "Un stockage SMB/NFS en lecture et écriture"}
CONFLICTS = {"fail": "Échec (ne rien écraser)", "rename": "Renommer (« nom (2) »)", "overwrite": "Remplacer"}
SOURCES_FILE = media.SOURCES
NAME_BAD = re.compile(r"[^\w .,()+@&'-]+")


# --- Outils communs -------------------------------------------------------------------------------------------------

# Travaux qui lisent le CONTENU du média : sur un subclip, ils ne lisent que le segment (FFmpeg -ss / -to sur l'original
# ou le proxy). Les autres (copie, dépôt, empreinte, conformité, fichier compagnon…) portent sur le fichier entier.
CLIP_KINDS = {"transcode", "qc", "op", "analyze", "transcribe", "loudness", "subtitles", "scenes", "ocr", "compare", "master"}


def with_clip(ctx: StepContext, kind: str, params: dict) -> dict:
    """Paramètres du travail, avec le segment du subclip si la source est l'original ou un dérivé du média (un fichier
    produit par une brique précédente est déjà le segment)."""
    if not ctx.clip or kind not in CLIP_KINDS or ctx.asset is None or not params.get("source_key"):
        return params
    keys = {ctx.asset.storage_key}
    if ctx.asset.subclip_id is None:                 # média enfant : son proxy est déjà le segment, seul l'original est à couper
        keys |= {d.storage_key for d in ctx.asset.derivatives if d.storage_key}
    if params["source_key"] not in keys:
        return params
    a, b = float(ctx.clip["tc_in"]), float(ctx.clip["tc_out"])
    out = {**params, "clip": [a, b]}
    if out.get("duration"):
        out["duration"] = round(b - a, 3)
    return out


def job_waiting(job: WorkflowMediaJob) -> bool:
    """Travail média qui attend un service (transcoder) ou une place FFmpeg : aucune action n'est encore faite, l'étape
    s'affiche « en attente » et non « en action »."""
    return job.status == "pending" or (job.detail or "").startswith("en attente")


def await_job(ctx: StepContext, kind: str, params: dict, extra: dict | None = None) -> WorkflowMediaJob:
    """Crée le travail média à la première exécution de l'étape, puis attend sa fin (étape « en action »). Renvoie le
    travail terminé ; échec du travail → échec de l'étape avec sa raison."""
    out = dict(ctx.output or {})
    job_id = out.get("media_job")
    if job_id:
        job = ctx.db.get(WorkflowMediaJob, uuid.UUID(job_id))
        if out.get("grouped"):                               # analyse faite par le travail d'une autre brique
            if job is not None and job.status == "done" and ctx.node_id in ((job.result or {}).get("also") or {}):
                return SimpleNamespace(id=job.id, status="done", params=job.params, result=job.result["also"][ctx.node_id])
            if job is None or job.status in ("done", "failed", "cancelled"):      # sans résultat pour cette brique : faite seule
                raise Postpone(ctx.now, {"alone": True}, status="running")
        if job is None:
            raise BrickError("travail média introuvable (supprimé)")
        if job.status == "done":
            if "also" in (job.result or {}):
                return SimpleNamespace(id=job.id, status="done", params=job.params,
                                       result={k: v for k, v in job.result.items() if k != "also"})
            return job
        if job.status in ("failed", "cancelled"):
            raise BrickError(job.error or "travail média annulé")
        out.update(progress=job.progress, detail=job.detail, waiting=job_waiting(job))
        raise Postpone(ctx.now + timedelta(seconds=MEDIA_RECHECK_SECONDS), out, status="running")
    params = with_clip(ctx, kind, params)
    if own := _analysis_of(grouping_node(ctx)):
        if not out.get("alone") and (shared := _shared_analysis(ctx, own, params)):
            ctx.output = {**(extra or {}), "media_job": str(shared.id), "grouped": True}
            return await_job(ctx, kind, params)
        if also := _also(ctx, own, params):
            params = {**params, "also": also}
    job = WorkflowMediaJob(kind=kind, params=params, status="pending", detail="en attente du service transcoder",
                           run_id=uuid.UUID(ctx.run_id) if ctx.run_id else None,
                           step_id=uuid.UUID(ctx.step_id) if ctx.step_id else None,
                           asset_id=ctx.asset.id if ctx.asset is not None else None)
    ctx.db.add(job)
    ctx.db.flush()
    raise Postpone(ctx.now + timedelta(seconds=MEDIA_RECHECK_SECONDS),
                   {**(extra or {}), "media_job": str(job.id), "progress": 0, "detail": job.detail, "waiting": True},
                   status="running")


# --- Travaux regroupés (mam.workflows.grouping) ---------------------------------------------------------------------

def grouping_node(ctx: StepContext) -> dict | None:
    from mam.config import get_settings
    if not get_settings().workflow_grouping or not ctx.run_id or not ctx.node_id:
        return None
    return next((n for n in (ctx.graph or {}).get("nodes") or [] if n.get("id") == ctx.node_id), None)


# « Silences, noirs et figés » : contrôle qualité qui n'exige ni image ni son.
DETECT_OPTIONS = {"require_video": False, "require_audio": False}


def _analysis_of(node: dict | None) -> dict | None:
    """Travail d'analyse d'une brique, d'après ses seuls réglages : {source, kind, params} ; None : pas une analyse, ou
    analyse d'un fichier produit par le workflow (inconnu d'avance)."""
    brick, p = (node or {}).get("brick"), (node or {}).get("params") or {}
    source = p.get("source") or "original"
    if brick == "media.pse":
        out = {"kind": "op", "params": {"op": "pse", "options": dict(p)}}
    elif brick == "media.qc":
        out = {"kind": "qc", "params": {"options": dict(p)}}
    elif brick == "media.detect":                        # mêmes options que _run_detect
        out = {"kind": "qc", "params": {"options": {**p, **DETECT_OPTIONS}}}
    elif brick == "media.analyze" and (p.get("measure") or "loudness") == "loudness":
        out = {"kind": "analyze", "params": {"measure": "loudness"}}
    elif brick == "markers.add" and p.get("scenes"):
        source = p.get("scene_source") or "proxy"
        out = {"kind": "scenes", "params": {"threshold": float(p.get("scene_threshold", 40)) / 100}}
    else:
        return None
    return {"source": source, **out} if source in ("original", "proxy") else None


def _same_file(ctx: StepContext, params: dict) -> dict:
    """Ce qui identifie le fichier lu : un original remplacé entre deux briques est donc analysé de nouveau."""
    a = ctx.asset
    return {"source_key": params.get("source_key"), "clip": params.get("clip"),
            "version": [a.size_bytes, a.file_version] if a is not None else None}


def _shared_analysis(ctx: StepContext, own: dict, params: dict) -> WorkflowMediaJob | None:
    """Travail d'une autre brique de l'exécution qui fait, ou a fait, exactement cette analyse."""
    wanted = {"node": ctx.node_id, "kind": own["kind"], "params": own["params"], **_same_file(ctx, params)}
    jobs = ctx.db.scalars(select(WorkflowMediaJob).where(WorkflowMediaJob.run_id == uuid.UUID(ctx.run_id),
                                                         WorkflowMediaJob.status.in_(("pending", "processing", "done")))
                          .order_by(WorkflowMediaJob.created_at.desc()))
    for job in jobs:
        if wanted in ((job.params or {}).get("also") or []):
            if job.status != "done" or ctx.node_id in ((job.result or {}).get("also") or {}):
                return job
    return None


def _also(ctx: StepContext, own: dict, params: dict) -> list[dict]:
    """Analyses du même fichier que l'exécution fera à coup sûr et qui n'ont pas commencé : faites dans le même passage."""
    graph = ctx.graph or {}
    trigger = next((n["id"] for n in graph.get("nodes") or [] if not any(e.get("to") == n["id"] for e in graph.get("edges") or [])), None)
    sure = grouping.sure_nodes(graph, ctx.node_id) | (grouping.sure_nodes(graph, trigger) if trigger else set())
    steps = ctx.db.scalars(select(WorkflowStep).where(WorkflowStep.run_id == uuid.UUID(ctx.run_id)))
    begun = {s.node_id for s in steps if s.status != "ready" or (s.output or {}).get("media_job")} | {ctx.node_id}
    out = []
    for node in graph.get("nodes") or []:
        other = _analysis_of(node) if node["id"] in sure - begun else None
        if other and other["source"] == own["source"]:
            out.append({"node": node["id"], "kind": other["kind"], "params": other["params"], **_same_file(ctx, params)})
    return out[:grouping.MAX_ANALYSES - 1]


def grouped_source(ctx: StepContext, source: str) -> dict | None:
    """Source d'un encodage dont la brique précédente lui a confié son traitement : le fichier qu'elle devait lire, et ce
    traitement à faire avant (`before`)."""
    prev = grouping.previous_of(ctx.graph, ctx.node_id) if source == "last" and ctx.run_id else None
    step = ctx.db.scalar(select(WorkflowStep).where(WorkflowStep.run_id == uuid.UUID(ctx.run_id), WorkflowStep.node_id == prev,
                                                    WorkflowStep.status == "succeeded")) if prev else None
    d = ((step.output if step else None) or {}).get("deferred")
    if not d:
        return None
    own = {k: d[k] for k in ("op", "options", "texts", "logo_key", "logo_ext") if k in d}
    return {"key": d["source_key"], "ext": d.get("source_ext"), "label": d.get("source_label"), "before": [*(d.get("before") or []), own]}


def hand_over(ctx: StepContext, op: str, o: dict, params: dict) -> dict | None:
    """Traitement confié à la brique suivante, qui le fera dans son propre encodage ; None : à faire ici."""
    if grouping_node(ctx) is None or op not in grouping.ENCODE_BRICKS.values() or len(params.get("before") or []) >= grouping.MAX_CHAIN - 1:
        return None
    after = grouping.next_encode(ctx.graph, ctx.node_id)
    if after is None:
        return None
    from mam.workflows import media_ops
    from mam.workflows.bricks import brick_of
    kind = grouping.FINAL_BRICKS[after["brick"]]
    try:
        second = media.clean_transcode(after["params"]) if kind == "transcode" else media_ops.clean_op(kind, after["params"])
    except media.OptionError:
        return None
    if not grouping.can_group(o, kind, second):
        return None
    return {"deferred": {k: v for k, v in params.items() if k not in ("output_key", "filename")},
            "message": f"fait dans le même encodage que la brique suivante, « {brick_of(after['brick']).label} »"}


def with_grouped(out: dict, result: dict) -> dict:
    """Message d'une brique qui a aussi fait le traitement des précédentes."""
    if result.get("grouped"):
        out["message"] = f"{out.get('message') or ''} · avec {', '.join(result['grouped'])} (un seul encodage)".strip(" ·")
    return out


# Fichiers produits qui ne sont pas des médias (sous-titres, rapports…) : jamais pris comme « dernier fichier produit »
# par une brique de traitement audio/vidéo.
NON_MEDIA_EXTS = {"srt", "vtt", "ass", "ssa", "ttml", "stl", "scc", "txt", "json", "xml", "csv", "pdf", "html", "png", "zip"}


PROXY_WAIT_SECONDS = 15
PROXY_WAIT_MAX = timedelta(hours=12)


def _await_proxy(ctx: StepContext, asset) -> None:
    """Proxy pas encore prêt (file des proxys chargée) : l'étape attend, « en attente », 12 h au plus. Proxy en échec ou
    supprimé de la page Jobs, ou média sans proxy : échec avec la raison."""
    if (asset.media_metadata or {}).get("detected_kind") != "video":
        raise BrickError("ce média n'a pas de proxy : choisissez l'original")
    d = ctx.db.scalar(select(Derivative).where(Derivative.asset_id == asset.id, Derivative.kind == DerivativeKind.PROXY))
    if d is not None and (d.status is DerivativeStatus.FAILED or d.removed_at is not None):
        raise BrickError("le proxy de ce média a échoué ou a été retiré : relancez-le depuis sa fiche, ou choisissez l'original")
    out = dict(ctx.output or {})
    started = datetime.fromisoformat(out["proxy_wait_since"]) if out.get("proxy_wait_since") else ctx.now
    if ctx.now - started > PROXY_WAIT_MAX:
        raise BrickError("le proxy de ce média n'est pas prêt au bout de 12 h")
    out.update(proxy_wait_since=started.isoformat(), waiting=True, detail="en attente du proxy du média")
    raise Postpone(ctx.now + timedelta(seconds=PROXY_WAIT_SECONDS), out, status="running")


# Briques qui rendent un fichier audio ou vidéo aux suivantes.
FILE_BRICKS = {"media.transcode", "media.convert", "media.upscale", "media.downscale", "media.overlay", "media.slate", "media.loudness",
               "media.rewrap", "media.audiomap", "media.timecode", "media.subtitles", "media.master", "media.assemble", "asset.restore_part"}


def _nothing_to_produce(ctx: StepContext) -> bool:
    """Aucune brique ne pouvait donner de fichier à celle-ci : « le dernier fichier produit » est alors l'original. Un traitement placé
    avant, ou sur une branche parallèle, mais sauté ou en échec : faux, son absence ne doit pas passer inaperçue."""
    after = grouping.downstream(ctx.graph, ctx.node_id) | {ctx.node_id}
    return not any(n.get("brick") in FILE_BRICKS and n.get("id") not in after for n in (ctx.graph or {}).get("nodes") or [])


def source_file(ctx: StepContext, source: str, media_only: bool = False, packages: bool = False) -> dict:
    """Fichier source d'un traitement : {key, size, name, ext, mime, duration, label}. `media_only` : « le dernier
    fichier produit » ignore les fichiers qui ne sont pas des médias (une transcription terminée juste avant, sur une
    branche parallèle, donnait un .srt à une conversion vidéo) ; `packages` : sauf un paquet IMF, DCP ou Avid."""
    asset = _require_asset(ctx)
    if source == "original":
        from mam.storage_refs import archived_reason
        if reason := archived_reason(asset):
            raise BrickError(reason)
        ext = os.path.splitext(asset.filename or "")[1].lstrip(".").lower()
        return {"key": asset.storage_key, "size": asset.size_bytes, "name": asset.filename, "ext": ext,
                "mime": asset.mime_type, "duration": asset.duration_seconds, "label": "original"}
    if source == "proxy":
        proxy = ctx.db.scalar(select(Derivative).where(Derivative.asset_id == asset.id, Derivative.kind == DerivativeKind.PROXY,
                                                       Derivative.status == DerivativeStatus.READY))
        if proxy is None:
            _await_proxy(ctx, asset)
        stem = os.path.splitext(asset.filename or asset.title)[0]
        return {"key": proxy.storage_key, "size": proxy.size_bytes, "name": f"{stem}_proxy.mp4", "ext": "mp4",
                "mime": "video/mp4", "duration": asset.duration_seconds, "label": "proxy"}
    steps = ctx.db.scalars(select(WorkflowStep).where(WorkflowStep.run_id == uuid.UUID(ctx.run_id),
                                                      WorkflowStep.status == "succeeded")
                           .order_by(WorkflowStep.finished_at.desc(), WorkflowStep.position.desc()))
    package = False
    for step in steps:
        f = (step.output or {}).get("file")
        if isinstance(f, dict) and f.get("key"):
            if not media_only or (f.get("ext") or "").lower() not in NON_MEDIA_EXTS or (packages and f.get("package")):
                return f
            package = package or bool(f.get("package"))
    if package:
        raise BrickError("le fichier produit avant cette brique est un paquet de plusieurs fichiers (IMF, DCP ou Avid) : seules « Déposer », "
                         "« Livrer » et « Empreinte » le prennent ; pour les autres, choisissez l'original")
    if media_only and ctx.node_id and _nothing_to_produce(ctx):
        return source_file(ctx, "original")
    if media_only:
        raise BrickError("aucun fichier média produit avant cette brique : placez un traitement avant, ou choisissez l'original")
    raise BrickError("aucun fichier produit avant cette brique : placez un « Transcoder » avant, ou choisissez l'original")


def produced_media(ctx: StepContext) -> dict | None:
    """Dernier fichier audio ou vidéo produit par les briques déjà faites, ou None."""
    for step in ctx.db.scalars(select(WorkflowStep).where(WorkflowStep.run_id == uuid.UUID(ctx.run_id), WorkflowStep.status == "succeeded")
                               .order_by(WorkflowStep.finished_at.desc(), WorkflowStep.position.desc())):
        f = (step.output or {}).get("file")
        if isinstance(f, dict) and f.get("key") and (f.get("ext") or "").lower() not in NON_MEDIA_EXTS:
            return {k: f.get(k) for k in ("key", "size", "name", "ext", "duration", "label")}
    return None


def safe_name(text: str, ext: str | None) -> str:
    base = unicodedata.normalize("NFC", text or "").strip()
    base = NAME_BAD.sub("_", base).strip(" ._") or "media"
    base = base[:180]
    return f"{base}.{ext}" if ext else base


def _target_folder(db: Session, principal: Principal, params: dict, errors: dict, right: Right,
                   targets: dict = FOLDER_TARGETS) -> dict:
    out = {"target": params.get("target") or "media", "folder_id": None}
    if out["target"] not in targets:
        errors["target"] = "choix inconnu"
    if out["target"] == "fixed":
        try:
            folder = _folder(db, principal, params.get("folder_id"))
            if right not in effective_rights(db, principal, folder):
                errors["folder_id"] = "droit « dépôt » requis sur ce dossier"
            out["folder_id"] = str(folder.id)
        except ValueError as exc:
            errors["folder_id"] = str(exc)
    return out


def _resolve_target(ctx: StepContext, asset: Asset) -> Folder:
    if ctx.params.get("target") == "fixed":
        folder = ctx.db.get(Folder, uuid.UUID(ctx.params["folder_id"]))
        if folder is None:
            raise BrickError("dossier de destination supprimé")
    else:
        folder = ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None
        if folder is None:
            raise BrickError("le média n'est dans aucun dossier")
    _check_right(ctx, folder, Right.UPLOAD, f"le dossier « {folder.name} »")
    return folder


def _copy_fields(src: Asset, keep: bool) -> dict | None:
    if not keep or not src.fields:
        return None
    fields = dict(src.fields)
    return fields


def _new_asset_params(params: dict, db: Session, principal: Principal, errors: dict, targets: dict = FOLDER_TARGETS) -> dict:
    out = _target_folder(db, principal, params, errors, Right.UPLOAD, targets)
    out["title"] = _text_param(params, "title", False, 255) or "{asset.title}"
    out["copy_fields"] = bool(params.get("copy_fields", True))
    out["switch"] = bool(params.get("switch", False))
    return out


def _finish_new(ctx: StepContext, new: Asset, folder: Folder, label: str) -> dict:
    out = {"created": True, "asset_code": new.code, "new_asset_id": str(new.id), "title": new.title,
           "folder_id": str(folder.id), "folder": folder.name, "message": f"{label} : {new.title}"}
    if ctx.params.get("switch"):
        out["_asset"] = str(new.id)
    return out


# --- Transcoder -----------------------------------------------------------------------------------------------------

def _validate_transcode(db: Session, principal: Principal, params: dict) -> dict:
    try:
        opts = media.clean_transcode(params)
    except media.OptionError as exc:
        raise BrickInvalid(exc.errors) from None
    opts["filename"] = _text_param(params, "filename", False, 200)
    opts["update_created"] = bool(params.get("update_created", True))
    return opts


def created_by_run(ctx: StepContext, asset: Asset) -> bool:
    """L'asset a-t-il été créé par « Créer un asset » dans cette exécution, avec son propre fichier (jamais un média
    existant, ni un fichier partagé par une copie virtuelle) ?"""
    if not ctx.run_id or asset.storage_key != f"originals/{asset.id}":
        return False
    return ctx.db.scalar(select(WorkflowStep.id).where(
        WorkflowStep.run_id == uuid.UUID(ctx.run_id), WorkflowStep.brick == "asset.create",
        WorkflowStep.status == "succeeded")
        .where(WorkflowStep.output["new_asset_id"].as_string() == str(asset.id)).limit(1)) is not None


def _apply_to_created(ctx: StepContext, asset: Asset, out: dict) -> dict:
    """Fichier de l'asset créé remplacé par le transcodage terminé : réindexé (informations techniques, proxy,
    vignette refaits à partir du nouveau fichier)."""
    f = out["file"]
    asset.filename = (f.get("name") or asset.filename)[:255]
    asset.mime_type = f.get("mime") or asset.mime_type
    asset.size_bytes = int(f.get("size") or 0)
    asset.status = AssetStatus.PENDING
    asset.media_metadata, asset.duration_seconds = None, None
    # Même clé, autre contenu : l'empreinte de l'ancien fichier signalerait à tort un média abîmé (mam.fixity).
    ctx.db.execute(delete(FileCheck).where(FileCheck.storage_key == asset.storage_key).execution_options(synchronize_session=False))
    _enqueue_index(ctx, str(asset.id))
    done = {k: v for k, v in out.items() if k not in ("media_job", "phase", "progress", "detail")}
    done["updated_asset"] = asset.code
    done["message"] = f"{done.get('message', '')} · asset {asset.code} mis à jour (réindexé)".strip(" ·")
    return done


def _run_transcode(ctx: StepContext) -> dict:
    asset = _require_asset(ctx)
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.READ, "le dossier du média")
    if (ctx.output or {}).get("phase") == "apply":         # 2e travail : fichier de l'asset créé remplacé
        await_job(ctx, "copy", {})
        return _apply_to_created(ctx, asset, dict(ctx.output))
    if (ctx.output or {}).get("media_job") is None:
        source = ctx.params.get("source", "original")
        src = grouped_source(ctx, source) or source_file(ctx, source, media_only=True)
        ext, _ = media.output_ext(media.clean_transcode(ctx.params))
        stem = render_template(ctx.params.get("filename") or "", ctx) or os.path.splitext(asset.filename or asset.title)[0]
        key = f"{media.WORK_PREFIX}{ctx.run_id}/{uuid.uuid4().hex}.{ext}"
        params = {"source_key": src["key"], "duration": src.get("duration"), "output_key": key,
                  "filename": safe_name(stem, ext), "options": {k: v for k, v in ctx.params.items() if k != "filename"}}
        if src.get("before"):
            params["before"] = src["before"]
        # Asset créé à mettre à jour : son fichier est ce transcodage, il doit donc exister.
        if not (ctx.params.get("update_created", True) and created_by_run(ctx, asset)):
            own = {"op": "transcode", "source_ext": src.get("ext"), "source_label": src.get("label"), "texts": {}, **params}
            if after := hand_over(ctx, "transcode", {"op": "transcode", "enc": media.clean_transcode(ctx.params)}, own):
                return after
        await_job(ctx, "transcode", params, {"source": src.get("label")})
    job = await_job(ctx, "transcode", {})
    result = job.result or {}
    f = result.get("file") or {}
    out = {"file": f, "encoder": result.get("encoder"),
           "message": f"{f.get('label', '')} {f.get('size', 0) / 1024 ** 2:.1f} Mo".strip()}
    with_grouped(out, result)
    if ctx.params.get("update_created", True) and f.get("key") and created_by_run(ctx, asset):
        _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.EDIT, "le dossier de l'asset créé")
        ctx.output = dict(out)
        await_job(ctx, "copy", {"pairs": [{"src": f["key"], "dst": asset.storage_key, "mime": f.get("mime")}]},
                  {**out, "phase": "apply"})
    return out


# --- Contrôle qualité -----------------------------------------------------------------------------------------------

def _validate_qc(db: Session, principal: Principal, params: dict) -> dict:
    try:
        return media.clean_qc(params)
    except media.OptionError as exc:
        raise BrickInvalid(exc.errors) from None


def _run_qc(ctx: StepContext) -> dict:
    asset = _require_asset(ctx)
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.READ, "le dossier du média")
    if (ctx.output or {}).get("media_job") is None:
        src = source_file(ctx, ctx.params.get("source", "original"), media_only=True)
        await_job(ctx, "qc", {"source_key": src["key"], "options": dict(ctx.params)}, {"source": src.get("label")})
    job = await_job(ctx, "qc", {})
    report = job.result or {}
    passed = bool(report.get("passed"))
    found = {"passed": passed, "duration": report.get("duration"), "failed": ", ".join(report.get("failed") or [])}
    for c in report.get("checks") or []:          # {var.<nom>.loudness}, {var.<nom>.loudness_ok}…
        if not isinstance(c.get("value"), (list, dict)):
            found[c["key"]] = c.get("value")
        found[f"{c['key']}_ok"] = bool(c.get("ok"))
    return {"_port": "pass" if passed else "fail", "report": report, "vars": found,
            "message": "conforme" if passed else "non conforme : " + ", ".join(report.get("failed") or [])}


# --- Créer un asset (depuis un fichier) ------------------------------------------------------------------------------

def _validate_create(db: Session, principal: Principal, params: dict) -> dict:
    errors: dict = {}
    source = params.get("source") or "last"
    if source not in SOURCES_FILE:
        errors["source"] = "choix inconnu"
    out = {"source": source, **_new_asset_params(params, db, principal, errors)}
    if errors:
        raise BrickInvalid(errors)
    return out


def _run_create(ctx: StepContext) -> dict:
    asset = _require_asset(ctx)
    folder = _resolve_target(ctx, asset)
    out = dict(ctx.output or {})
    if out.get("media_job") is None:
        src = source_file(ctx, ctx.params.get("source", "last"))
        new_id = uuid.uuid4()
        params = {"pairs": [{"src": src["key"], "dst": f"originals/{new_id}", "mime": src.get("mime")}]}
        await_job(ctx, "copy", params, {"new_id": str(new_id), "src": src})
    await_job(ctx, "copy", {})
    src, new_id = out["src"], uuid.UUID(out["new_id"])
    title = " ".join(render_template(ctx.params.get("title") or "{asset.title}", ctx).split())[:255] or asset.title
    name = src.get("name") if src.get("label") == "original" else safe_name(title, src.get("ext"))
    new = Asset(id=new_id, title=title, filename=(name or title)[:255], mime_type=src.get("mime") or "application/octet-stream",
                size_bytes=int(src.get("size") or 0), storage_key=f"originals/{new_id}", folder_id=folder.id,
                fields=_copy_fields(asset, ctx.params.get("copy_fields", True)))
    ctx.db.add(new)
    ctx.db.flush()
    _enqueue_index(ctx, str(new.id))
    return _finish_new(ctx, new, folder, "asset créé")


def _enqueue_index(ctx: StepContext, asset_id: str) -> None:
    def enqueue() -> None:
        from mam.queue import get_queue
        try:
            get_queue().enqueue("index", "index", asset_id)
        except Exception:                            # asset « pending » : le rattrapage le remettra en file
            log.warning("asset créé par un workflow : indexation non mise en file, reprise par le rattrapage",
                        extra={"event": "workflow_enqueue_failed", "asset_id": asset_id})
    ctx.after_commit.append(enqueue)


# --- Copie physique et copie virtuelle ------------------------------------------------------------------------------

def _validate_copy(db: Session, principal: Principal, params: dict) -> dict:
    errors: dict = {}
    out = _new_asset_params(params, db, principal, errors)
    if errors:
        raise BrickInvalid(errors)
    return out


def copy_storages(db: Session, principal: Principal) -> list[Storage]:
    """Stockages où une copie physique peut aller : en écriture (dépôt possible) et droit « dépôt » sur leur dossier
    (le nouvel asset y est indexé, comme les fichiers trouvés par les scans)."""
    out = []
    for s in deposit_targets(db, principal):
        folder = db.get(Folder, s.folder_id)
        if folder is not None and Right.UPLOAD in effective_rights(db, principal, folder):
            out.append(s)
    return out


def _validate_physical_copy(db: Session, principal: Principal, params: dict) -> dict:
    from mam.storages.spec import SpecError, validate_subdir
    errors: dict = {}
    out = _new_asset_params(params, db, principal, errors, COPY_TARGETS)
    if out["target"] == "storage":
        if str(params.get("storage_id") or "") not in {str(s.id) for s in copy_storages(db, principal)}:
            errors["storage_id"] = "choisissez un stockage en lecture et écriture où vous avez le droit de dépôt"
        try:
            subdir = _text_param(params, "subdir", False, 200) or None
            if subdir and "{" not in subdir:
                subdir = validate_subdir(subdir, "subdir")
        except SpecError as exc:
            errors["subdir"] = str(exc)
            subdir = None
        except BrickInvalid as exc:
            errors.update(exc.errors)
            subdir = None
        conflict = params.get("conflict") or "rename"
        if conflict not in CONFLICTS:
            errors["conflict"] = "choix inconnu"
        out.update(storage_id=str(params.get("storage_id") or ""), subdir=subdir, conflict=conflict)
    if errors:
        raise BrickInvalid(errors)
    return out


def _copy_to_storage(ctx: StepContext, asset: Asset) -> dict:
    """Copie physique vers un stockage SMB/NFS en écriture : l'original y est déposé (fichier temporaire puis nom
    final), les dérivés recopiés dans Theia ; le nouvel asset désigne le fichier déposé, dans le dossier du stockage
    (le scan suivant le reconnaît : même chemin, même taille, même date)."""
    out = dict(ctx.output or {})
    if not out.get("deposited"):
        if out.get("media_job") is None:
            storage = next((s for s in copy_storages(ctx.db, ctx.principal) if str(s.id) == ctx.params.get("storage_id")), None)
            if storage is None:
                raise BrickError("le propriétaire du workflow ne peut plus copier sur ce stockage (droits, stockage désactivé "
                                 "ou en lecture seule)")
            subdir = render_template(ctx.params.get("subdir") or "", ctx) or None
            if subdir:
                from mam.storages.spec import SpecError, validate_subdir
                try:
                    subdir = validate_subdir(subdir, "subdir")
                except SpecError as exc:
                    raise BrickError(f"sous-dossier invalide : {exc}") from None
            ext = os.path.splitext(asset.filename or "")[1].lstrip(".").lower() or None
            name = safe_name(os.path.splitext(asset.filename or asset.title)[0], ext)
            await_job(ctx, "deposit", {"source_key": asset.storage_key, "size": asset.size_bytes, "storage_id": str(storage.id),
                                       "subdir": subdir, "filename": name, "conflict": ctx.params.get("conflict", "rename")},
                      {"new_id": str(uuid.uuid4()), "storage_id": str(storage.id)})
        job = await_job(ctx, "deposit", {})
        out = {**out, "deposited": job.result or {}, "media_job": None}
        derivs = _ready_derivatives(ctx.db, asset)
        if derivs:                                   # 2e travail : dérivés recopiés (vignette, proxy…)
            new_id = out["new_id"]
            pairs = [{"src": d.storage_key, "dst": f"derivatives/{new_id}/{os.path.basename(d.storage_key)}"} for d in derivs]
            ctx.output = {k: v for k, v in out.items() if k != "media_job"}
            await_job(ctx, "copy", {"pairs": pairs}, {**ctx.output, "derivatives": [str(d.id) for d in derivs]})
    elif out.get("media_job"):
        await_job(ctx, "copy", {})
    return out


def _new_copy_asset(ctx: StepContext, asset: Asset, new_id: uuid.UUID, folder: Folder, storage_key: str, **extra) -> Asset:
    title = " ".join(render_template(ctx.params.get("title") or "{asset.title}", ctx).split())[:255] or asset.title
    new = Asset(id=new_id, title=title, filename=extra.pop("filename", asset.filename), mime_type=asset.mime_type,
                size_bytes=extra.pop("size_bytes", asset.size_bytes), storage_key=storage_key, folder_id=folder.id, origin_id=asset.id,
                status=AssetStatus.INDEXED, duration_seconds=asset.duration_seconds,
                media_metadata=dict(asset.media_metadata) if asset.media_metadata else None,
                custom_metadata=list(asset.custom_metadata) if asset.custom_metadata and ctx.params.get("copy_fields", True) else None,
                fields=_copy_fields(asset, ctx.params.get("copy_fields", True)), **extra)
    ctx.db.add(new)
    ctx.db.flush()
    return new


def _ready_derivatives(db: Session, asset: Asset) -> list[Derivative]:
    return list(db.scalars(select(Derivative).where(Derivative.asset_id == asset.id, Derivative.status == DerivativeStatus.READY,
                                                    Derivative.uses_original.is_(False))))


def _copy_like(ctx: StepContext, physical: bool) -> dict:
    asset = _require_asset(ctx)
    require_indexed(ctx, asset)
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.READ, "le dossier du média")
    if not physical:                                 # verrou : un archivage en cours voit la copie, ou elle voit l'archivage
        ctx.db.refresh(asset, with_for_update=True)
    if not physical or (ctx.output or {}).get("media_job") is None:
        from mam.storage_refs import archived_reason
        if reason := archived_reason(asset):
            raise BrickError(reason)
    if physical and ctx.params.get("target") == "storage":
        out = _copy_to_storage(ctx, asset)
        from mam.storages.files import external_key
        storage = ctx.db.get(Storage, uuid.UUID(out["storage_id"]))
        folder = ctx.db.get(Folder, storage.folder_id) if storage else None
        if storage is None or folder is None:
            raise BrickError("stockage de destination supprimé")
        dep = out["deposited"]
        rel = dep["path"]
        new = _new_copy_asset(ctx, asset, uuid.UUID(out["new_id"]), folder, external_key(storage.id, rel),
                              filename=os.path.basename(rel)[:255], size_bytes=int(dep.get("size") or asset.size_bytes or 0),
                              storage_id=storage.id, location_path=rel, location_mtime=dep.get("mtime"))
        _copy_derivative_rows(ctx, new, out)
        res = _finish_new(ctx, new, folder, "copie physique")
        res.update(storage=storage.name, path=rel, message=f"copie physique : {storage.name} › {rel}")
        return res
    folder = _resolve_target(ctx, asset)
    out = dict(ctx.output or {})
    if out.get("media_job") is None:
        new_id = uuid.uuid4()
        derivs = _ready_derivatives(ctx.db, asset)
        pairs = [{"src": d.storage_key, "dst": f"derivatives/{new_id}/{os.path.basename(d.storage_key)}"} for d in derivs]
        if physical:
            pairs.insert(0, {"src": asset.storage_key, "dst": f"originals/{new_id}", "mime": asset.mime_type})
        await_job(ctx, "copy", {"pairs": pairs}, {"new_id": str(new_id), "derivatives": [str(d.id) for d in derivs]})
    await_job(ctx, "copy", {})
    new_id = uuid.UUID(out["new_id"])
    new = _new_copy_asset(ctx, asset, new_id, folder, f"originals/{new_id}" if physical else asset.storage_key)
    _copy_derivative_rows(ctx, new, out)
    return _finish_new(ctx, new, folder, "copie physique" if physical else "copie virtuelle")


def _copy_derivative_rows(ctx: StepContext, new: Asset, out: dict) -> None:
    for did in out.get("derivatives") or []:
        d = ctx.db.get(Derivative, uuid.UUID(did))
        if d is None:
            continue
        ctx.db.add(Derivative(asset_id=new.id, kind=d.kind, status=DerivativeStatus.READY, format=d.format,
                              storage_key=f"derivatives/{new.id}/{os.path.basename(d.storage_key)}", width=d.width,
                              height=d.height, size_bytes=d.size_bytes, attempts=0, progress=100, profile=d.profile,
                              decision=d.decision, encoder=d.encoder))
    ctx.db.flush()


def _run_copy(ctx: StepContext) -> dict:
    return _copy_like(ctx, True)


def _run_link(ctx: StepContext) -> dict:
    return _copy_like(ctx, False)


# --- Déposer sur un stockage ----------------------------------------------------------------------------------------

def deposit_targets(db: Session, principal: Principal) -> list[Storage]:
    """Stockages SMB/NFS où le propriétaire peut déposer un fichier : activés, en écriture, et soit avec le droit de
    dépôt sur leur dossier, soit (stockages de playout) autorisés pour lui au titre de « Send to »."""
    from mam.api.deps import has_capability
    from mam.api.send_routes import allowed_send_storages
    send = allowed_send_storages(db, principal) if has_capability(db, principal, "assets.send") else set()
    out = []
    for s in db.scalars(select(Storage).where(Storage.enabled.is_(True), Storage.read_only.is_(False)).order_by(Storage.name)):
        folder = db.get(Folder, s.folder_id)
        rights = effective_rights(db, principal, folder) if folder else frozenset()
        if s.id in send or (not s.is_playout and Right.UPLOAD in rights):
            out.append(s)
    return out


DEPOSIT_PLACES = {"storage": "Un stockage choisi", "beside": "À côté de l'original (même dossier, même nom)"}
DEPOSIT_SOURCES = {**media.SOURCES, "transcripts": "Tous les fichiers de la transcription (SRT, WebVTT, texte)"}
NO_TRANSCRIPT = "aucune transcription faite avant cette brique : placez une brique « Transcription » avant"


def produced_subtitles(ctx: StepContext) -> dict[str, dict]:
    """Sous-titres produits par les briques déjà faites (Transcription, Sous-titres), le plus récent par format :
    {"srt": fichier, "vtt": …}. Le texte brut (« txt ») ne vient que d'une transcription."""
    found: dict[str, dict] = {}
    steps = ctx.db.scalars(select(WorkflowStep).where(WorkflowStep.run_id == uuid.UUID(ctx.run_id),
                                                      WorkflowStep.status == "succeeded",
                                                      WorkflowStep.brick.in_(("media.transcribe", "media.subtitles")))
                           .order_by(WorkflowStep.finished_at.desc(), WorkflowStep.position.desc()))
    for step in steps:
        out = step.output or {}
        files = list(out["files"].values()) if isinstance(out.get("files"), dict) else []
        for f in [out.get("file"), *files]:
            ext = (f.get("ext") or "").lower() if isinstance(f, dict) and f.get("key") else ""
            if ext in ("srt", "vtt", "ass", "ttml", "stl", "scc") or (ext == "txt" and step.brick == "media.transcribe"):
                found.setdefault(ext, f)
    return found


def beside_stem(ctx: StepContext, asset: Asset) -> str:
    """Nom (sans extension) d'un fichier à côté de l'original : exactement le sien ; sur un subclip, suivi du titre du
    segment (le fichier ne décrit que ce passage)."""
    stem = os.path.splitext(os.path.basename(asset.location_path or "") or asset.filename or asset.title)[0]
    if ctx.clip:
        stem += "_" + safe_name(str(ctx.clip.get("title") or "segment"), None)
    return stem


def check_beside(ctx: StepContext, asset: Asset) -> Storage | None:
    """Stockage de l'original, s'il accepte un fichier à côté ; None : original dans le stockage de Theia (le fichier
    sera joint à la fiche). Sinon échec avec la raison."""
    if asset.storage_id is None:
        _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.EDIT, "le dossier du média")
        return None
    storage = asset.storage
    if not storage.enabled:
        raise BrickError(f"le stockage « {storage.name} » de l'original est désactivé : rien n'y est écrit")
    if storage.read_only:
        raise BrickError(f"le stockage « {storage.name} » de l'original est en lecture seule : rien n'y est écrit")
    if storage.id not in {s.id for s in deposit_targets(ctx.db, ctx.principal)}:
        raise BrickError(f"le propriétaire du workflow n'a pas le droit de déposer sur « {storage.name} »")
    return storage


def write_beside(ctx: StepContext, files: list[dict], conflict: str, cleanup: list[str] | None = None) -> dict:
    """Écrit des fichiers ({key, size, name, mime}) à côté de l'original : même dossier de son stockage SMB/NFS, qui
    doit accepter l'écriture ; original dans le stockage de Theia : joints à la fiche du média. 1er passage : crée le
    travail ; passages suivants (`files` vide) : en attend la fin."""
    asset = _require_asset(ctx)
    out = dict(ctx.output or {})
    if out.get("media_job") is None:
        if asset.storage_id is None:
            check_beside(ctx, asset)
            taken = {a.name for a in asset.attachments}
            attach = []
            for f in files:
                name = f["name"]
                if name in taken and conflict == "fail":
                    raise BrickError(f"« {name} » est déjà joint à ce média")
                if name in taken and conflict == "rename":
                    stem, ext = os.path.splitext(name)
                    name = next(x for x in (f"{stem} ({n}){ext}" for n in range(2, 100_000)) if x not in taken)
                taken.add(name)
                attach.append({"key": f"attachments/{asset.id}/{uuid.uuid4().hex}{os.path.splitext(name)[1]}", "name": name[:255],
                               "mime": f.get("mime") or mime_for(name), "size": f.get("size")})
            await_job(ctx, "copy", {"pairs": [{"src": f["key"], "dst": a["key"], "mime": a["mime"]} for f, a in zip(files, attach)],
                                    "cleanup": cleanup or []}, {"attach": attach})
        storage = check_beside(ctx, asset)
        items = [{"source_key": f["key"], "size": f.get("size"), "filename": f["name"]} for f in files]
        await_job(ctx, "deposit", {**items[0], "files": items, "storage_id": str(storage.id),
                                   "subdir": os.path.dirname(asset.location_path) or None, "conflict": conflict,
                                   "companion": True, "cleanup": cleanup or []}, {"storage_id": str(storage.id)})
    if out.get("attach"):
        await_job(ctx, "copy", {})
        names = [f["name"] for f in out["attach"]]
        if conflict == "overwrite":
            old = [a for a in asset.attachments if a.name in names]
            for a in old:
                ctx.db.delete(a)
            keys = [a.storage_key for a in old]
            ctx.after_commit.append(lambda: _drop_objects(keys))
        for f in out["attach"]:
            ctx.db.add(AssetAttachment(asset_id=asset.id, name=f["name"], storage_key=f["key"], mime_type=f["mime"][:100],
                                       size_bytes=f.get("size") or 0, source=ctx.workflow_name[:255] or None,
                                       run_id=uuid.UUID(ctx.run_id) if ctx.run_id else None))
        ctx.db.flush()
        return {"attached": names, "message": " + ".join(names) + " · joint au média"}
    r = await_job(ctx, "deposit", {}).result or {}
    return _deposit_result(r, out["storage_id"])


def _drop_objects(keys: list[str]) -> None:
    from mam.storage import get_storage
    for key in keys:
        try:
            get_storage().delete(key)
        except Exception:
            log.warning("ancienne pièce jointe non supprimée", extra={"event": "storage_orphans", "orphans": [key]})


def package_of(f: dict, name: str) -> dict:
    """Paquet de plusieurs fichiers (IMF, DCP, Avid) : déposé ou envoyé fichier par fichier, dans un dossier à son nom."""
    pack = f.get("package")
    return {"package": {**pack, "folder": os.path.splitext(name)[0] if pack.get("folder") else None}} if pack else {}


def _deposit_result(r: dict, storage_id: str) -> dict:
    paths = [f.get("path") for f in r.get("files") or [r]]
    return {"deposited": True, "storage": r.get("storage"), "storage_id": storage_id, "path": r.get("path"), "size": r.get("size"),
            **({"count": r["count"]} if r.get("count") else {}), "paths": paths, "message": f"{r.get('storage')} › {' + '.join(str(x) for x in paths)}"}


def _validate_deposit(db: Session, principal: Principal, params: dict) -> dict:
    from mam.storages.spec import SpecError, validate_subdir
    errors: dict = {}
    source = params.get("source") or "last"
    if source not in DEPOSIT_SOURCES:
        errors["source"] = "choix inconnu"
    place = params.get("place") or "storage"
    if place not in DEPOSIT_PLACES:
        errors["place"] = "choix inconnu"
    subdir = None
    if place == "beside":
        if source == "original":
            errors["source"] = "l'original est déjà à cet endroit : choisissez un autre fichier"
    else:
        if str(params.get("storage_id") or "") not in {str(s.id) for s in deposit_targets(db, principal)}:
            errors["storage_id"] = "choisissez un stockage en écriture autorisé"
        try:
            subdir = _text_param(params, "subdir", False, 200) or None
            if subdir and "{" not in subdir:             # avec variables : vérifié à l'exécution
                subdir = validate_subdir(subdir, "subdir")
        except SpecError as exc:
            errors["subdir"] = str(exc)
            subdir = None
        except BrickInvalid as exc:
            errors.update(exc.errors)
            subdir = None
    conflict = params.get("conflict") or "fail"
    if conflict not in CONFLICTS:
        errors["conflict"] = "choix inconnu"
    try:
        filename = _text_param(params, "filename", False, 200)
    except BrickInvalid as exc:
        errors.update(exc.errors)
        filename = ""
    if errors:
        raise BrickInvalid(errors)
    return {"source": source, "place": place, "storage_id": str(params["storage_id"]) if place == "storage" else None,
            "subdir": subdir, "filename": filename, "conflict": conflict}


def _run_deposit(ctx: StepContext) -> dict:
    asset = _require_asset(ctx)
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.READ, "le dossier du média")
    beside = ctx.params.get("place") == "beside"
    conflict = ctx.params.get("conflict", "fail")
    if (ctx.output or {}).get("media_job") is not None:
        if beside:
            return write_beside(ctx, [], conflict)
        return _deposit_result(await_job(ctx, "deposit", {}).result or {}, ctx.params["storage_id"])
    if not beside and ctx.params["storage_id"] not in {str(s.id) for s in deposit_targets(ctx.db, ctx.principal)}:
        raise BrickError("le propriétaire du workflow ne peut plus déposer sur ce stockage (droits, stockage désactivé "
                         "ou en lecture seule)")
    if ctx.params.get("source") == "transcripts":
        subs = produced_subtitles(ctx)
        files = [subs[x] for x in ("srt", "vtt", "txt", "stl", "scc") if x in subs]
        if not files:
            raise BrickError(NO_TRANSCRIPT)
    else:
        files = [source_file(ctx, ctx.params.get("source", "last"))]
    rendered = render_template(ctx.params.get("filename") or "", ctx)

    def name_of(f: dict) -> str:
        if rendered:
            return safe_name(rendered, f.get("ext"))
        if beside:
            return beside_stem(ctx, asset) + (f".{f['ext']}" if f.get("ext") else "")
        return safe_name(os.path.splitext(f.get("name") or asset.title)[0], f.get("ext"))
    if beside:
        if files[0].get("package"):
            raise BrickError("un paquet (IMF, DCP, Avid) se dépose sur un stockage choisi, pas à côté de l'original")
        return write_beside(ctx, [{**f, "name": name_of(f)} for f in files], conflict)
    subdir = render_template(ctx.params.get("subdir") or "", ctx) or None
    if subdir:
        from mam.storages.spec import SpecError, validate_subdir
        try:
            subdir = validate_subdir(subdir, "subdir")
        except SpecError as exc:
            raise BrickError(f"sous-dossier invalide : {exc}") from None
    items = [{"source_key": f["key"], "size": f.get("size"), "filename": name_of(f)} for f in files]
    await_job(ctx, "deposit", {**items[0], **({"files": items} if len(items) > 1 else {}), "storage_id": ctx.params["storage_id"],
                               "subdir": subdir, "conflict": conflict, "not_media": True, **package_of(files[0], name_of(files[0]))},
              {"source": files[0].get("label")})


COMPANION_FORMATS = {"xml": "XML", "json": "JSON", "both": "XML et JSON"}


def _validate_write_sidecar(db: Session, principal: Principal, params: dict) -> dict:
    fmt, conflict = params.get("format") or "xml", params.get("conflict") or "fail"
    errors = {}
    if fmt not in COMPANION_FORMATS:
        errors["format"] = "choix inconnu"
    if conflict not in CONFLICTS:
        errors["conflict"] = "choix inconnu"
    try:
        filename = _text_param(params, "filename", False, 200)
    except BrickInvalid as exc:
        errors.update(exc.errors)
    if errors:
        raise BrickInvalid(errors)
    return {"format": fmt, "filename": filename, "conflict": conflict}


def _run_write_sidecar(ctx: StepContext) -> dict:
    """Métadonnées du média (identité, technique, champs) en XML et / ou JSON, à côté de l'original."""
    asset = _require_asset(ctx)
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.READ, "le dossier du média")
    if (ctx.output or {}).get("media_job") is not None:
        return write_beside(ctx, [], ctx.params["conflict"])
    from mam.api.metadata_field_routes import definitions
    from mam.storage import get_storage
    from mam.workflows.bricks import sidecar_content
    check_beside(ctx, asset)                                 # refus avant d'écrire le moindre fichier de travail
    rendered = render_template(ctx.params.get("filename") or "", ctx)
    labels = {f.key: f.label for f in definitions(ctx.db)}
    files = []
    for fmt in ("xml", "json") if ctx.params["format"] == "both" else (ctx.params["format"],):
        content = sidecar_content(asset, fmt, asset.filename, ctx, labels)
        key, mime = f"{media.WORK_PREFIX}{ctx.run_id}/{uuid.uuid4().hex}.{fmt}", f"application/{fmt}"
        get_storage().put(key, io.BytesIO(content), mime)
        files.append({"key": key, "size": len(content), "mime": mime,
                      "name": safe_name(rendered, fmt) if rendered else f"{beside_stem(ctx, asset)}.{fmt}"})
    return write_beside(ctx, files, ctx.params["conflict"], [f["key"] for f in files])


# --- Catalogue ------------------------------------------------------------------------------------------------------

V = ("video_codec",)
_ENC = ("h264", "h265", "vp9", "av1", "mpeg2", "mjpeg")


def _w(key: str, *values: str) -> tuple:
    return (key, values)


TRANSCODE_PARAMS = (
    Param("source", "choice", "Source", default="original", choices=media.SOURCES),
    Param("profile", "choice", "Profil", default="custom", choices={k: v[0] for k, v in media.PROFILES.items()},
          presets={k: {"label": v[0], "values": v[1]} for k, v in media.PROFILES.items()},
          help="Remplit les réglages ci-dessous ; les modifier ensuite repasse en « Personnalisé »."),
    Param("container", "choice", "Conteneur", default="mp4", choices={k: v[0] for k, v in media.CONTAINERS.items()}),
    Param("video_codec", "choice", "Codec vidéo", default="h264", choices=media.VIDEO_CODECS,
          choices_when=("container", media.VIDEO_BY_CONTAINER)),
    Param("prores_profile", "choice", "Profil ProRes", default="hq", choices=media.PRORES_PROFILES, when=_w("video_codec", "prores")),
    Param("dnxhr_profile", "choice", "Profil DNxHR", default="hq", choices=media.DNXHR_PROFILES, when=_w("video_codec", "dnxhr")),
    Param("rate_control", "choice", "Réglage du débit", default="crf", choices=media.RATE_CONTROLS,
          when=_w("video_codec", "h264", "h265", "vp9", "av1", "mpeg2"), choices_when=("video_codec", media.RATE_BY_CODEC)),
    Param("crf", "number", "Qualité (CRF : plus petit = meilleur)", default=20, min=0, max=63,
          when=_w("video_codec", "h264", "h265", "vp9", "av1", "mjpeg"), when_also=_w("rate_control", "crf")),
    Param("video_bitrate", "number", "Débit vidéo (kbit/s)", default=8000, min=100, max=1000000,
          when=_w("video_codec", "h264", "h265", "vp9", "av1", "mpeg2"), when_also=_w("rate_control", "bitrate", "cbr")),
    Param("max_bitrate", "number", "Débit maximal (kbit/s, 0 : égal au débit vidéo)", default=0, min=0, max=1000000,
          when=_w("video_codec", "h264", "h265", "vp9", "mpeg2"), when_also=_w("rate_control", "bitrate")),
    Param("gop", "number", "GOP (images, 0 : automatique)", default=0, min=0, max=600, when=_w("video_codec", *media.GOP_CODECS),
          help="Nombre d'images entre deux images clés. 1 : images clés seulement (I)."),
    Param("b_frames", "choice", "Images B", default="auto", choices=media.B_FRAMES, when=_w("video_codec", *media.B_CODECS)),
    Param("preset", "choice", "Préréglage d'encodage", default="medium", choices=media.X26X_PRESETS, when=_w("video_codec", "h264", "h265")),
    Param("resolution", "choice", "Résolution", default="keep", choices=media.RESOLUTIONS, when=_w("video_codec", *_ENC, "prores", "dnxhr", "ffv1")),
    Param("width", "number", "Largeur (px)", default=1920, min=16, max=8192, when=_w("resolution", "custom")),
    Param("height", "number", "Hauteur (px)", default=1080, min=16, max=4320, when=_w("resolution", "custom")),
    Param("scale_mode", "choice", "Mise à l'échelle", default="fit", choices=media.SCALE_MODES,
          when=_w("resolution", *[k for k in media.RESOLUTIONS if k != "keep"])),
    Param("fps", "choice", "Images par seconde", default="keep", choices=media.FRAME_RATES, when=_w("video_codec", *_ENC, "prores", "dnxhr", "ffv1")),
    Param("pix_fmt", "choice", "Format de pixels", default="auto", choices=media.PIX_FMTS, when=_w("video_codec", "h264", "h265", "vp9", "av1", "mpeg2", "ffv1"),
          choices_when=("video_codec", media.PIX_BY_CODEC)),
    Param("deinterlace", "bool", "Désentrelacer", default=False, when=_w("video_codec", *_ENC, "prores", "dnxhr", "ffv1", "xdcam")),
    Param("gpu", "choice", "Encodage", default="auto", choices=media.GPU_MODES, when=_w("video_codec", "h264", "h265")),
    Param("audio_codec", "choice", "Codec audio", default="aac", choices=media.AUDIO_CODECS,
          choices_when=("container", media.AUDIO_BY_CONTAINER)),
    Param("audio_bitrate", "number", "Débit audio (kbit/s)", default=192, min=32, max=1536,
          when=_w("audio_codec", *sorted(media.AUDIO_BITRATE_CODECS))),
    Param("sample_rate", "choice", "Fréquence", default="keep", choices=media.SAMPLE_RATES, when=_w("audio_codec", *[k for k in media.AUDIO_CODECS if k not in ("copy", "none")]),
          choices_when=("audio_codec", media.RATES_BY_CODEC)),
    Param("channels", "choice", "Canaux", default="keep", choices=media.CHANNELS, when=_w("audio_codec", *[k for k in media.AUDIO_CODECS if k not in ("copy", "none")]),
          choices_when=("audio_codec", media.CHANNELS_BY_CODEC)),
    Param("audio_tracks", "choice", "Pistes son", default="all", choices=media.AUDIO_TRACKS, when=_w("audio_codec", *[k for k in media.AUDIO_CODECS if k != "none"])),
    Param("loudness", "choice", "Normalisation de la sonie", default="none", choices=media.LOUDNESS, when=_w("audio_codec", *[k for k in media.AUDIO_CODECS if k not in ("copy", "none")])),
    Param("trim_start", "number", "Début de l'extrait (s, 0 : début)", default=0, min=0, max=172800),
    Param("trim_duration", "number", "Durée de l'extrait (s, 0 : jusqu'à la fin)", default=0, min=0, max=172800),
    Param("filename", "template", "Nom du fichier produit (sans extension)", help=TEMPLATE_HELP + " Vide : nom de l'original."),
)

QC_PARAMS = (
    Param("source", "choice", "Fichier contrôlé", default="original", choices=media.SOURCES),
    Param("require_video", "bool", "Piste vidéo obligatoire", default=True),
    Param("require_audio", "bool", "Piste son obligatoire", default=True),
    Param("min_duration", "number", "Durée minimale (s, 0 : sans)", default=0, min=0, max=172800),
    Param("max_duration", "number", "Durée maximale (s, 0 : sans)", default=0, min=0, max=172800),
    Param("video_codec", "choice", "Codec vidéo attendu", default="any", choices=media.QC_CODECS),
    Param("resolution", "choice", "Résolution attendue", default="any", choices=media.QC_RESOLUTIONS),
    Param("fps", "choice", "Cadence attendue", default="any", choices=media.QC_FPS),
    Param("loudness", "bool", "Contrôler la sonie (EBU R 128)", default=False),
    Param("loudness_target", "number", "Sonie cible (LUFS)", default=-23, min=-40, max=-5, when=_w("loudness", "true")),
    Param("loudness_tolerance", "number", "Tolérance (LU)", default=1, min=0, max=10, when=_w("loudness", "true")),
    Param("true_peak_max", "number", "Crête vraie maximale (dBTP)", default=-1, min=-20, max=3, when=_w("loudness", "true")),
    Param("gamut", "bool", "Contrôler les niveaux vidéo (EBU R 103)", default=False,
          help="Pixels RGB hors de la plage 20–984 (10 bits) après filtrage, trame par trame, comme le contrôle PAD."),
    Param("gamut_tolerance", "number", "Pixels hors plage tolérés par trame (%)", default=1, min=0, max=100, when=_w("gamut", "true")),
    Param("gamut_sample", "choice", "Analyse des niveaux", default="full", choices=media.GAMUT_SAMPLES, when=_w("gamut", "true"),
          help="« Une image par seconde » n'est possible que sans contrôle des noirs ni des images figées."),
    Param("max_black", "number", "Noir refusé à partir de (s, 0 : sans contrôle)", default=0, min=0, max=3600),
    Param("max_freeze", "number", "Image figée refusée à partir de (s, 0 : sans)", default=0, min=0, max=3600),
    Param("max_silence", "number", "Silence refusé à partir de (s, 0 : sans)", default=0, min=0, max=3600),
    Param("silence_db", "number", "Seuil du silence (dB)", default=-60, min=-90, max=-20),
)

NEW_ASSET_PARAMS = (
    Param("target", "choice", "Dossier de destination", default="media", choices=FOLDER_TARGETS),
    Param("folder_id", "folder", "Dossier choisi", when=_w("target", "fixed")),
    Param("title", "template", "Titre du nouvel asset", default="{asset.title}", help=TEMPLATE_HELP),
    Param("copy_fields", "bool", "Recopier les métadonnées", default=True),
    Param("switch", "bool", "Continuer le job sur le nouvel asset", default=False,
          help="Les briques suivantes agissent alors sur le nouvel asset."),
)

COPY_PARAMS = (
    Param("target", "choice", "Destination", default="media", choices=COPY_TARGETS),
    Param("folder_id", "folder", "Dossier choisi", when=_w("target", "fixed")),
    Param("storage_id", "copy_storage", "Stockage (lecture et écriture)", when=_w("target", "storage"),
          help="Stockages SMB/NFS en écriture où le propriétaire du workflow a le droit de dépôt."),
    Param("subdir", "template", "Sous-dossier sur le stockage", when=_w("target", "storage"), help="Vide : racine. " + TEMPLATE_HELP),
    Param("conflict", "choice", "Si le fichier existe déjà", default="rename", choices=CONFLICTS, when=_w("target", "storage")),
    *NEW_ASSET_PARAMS[2:],
)

MEDIA_ACTIONS = {
    "media.transcode": (Brick("media.transcode", "action", "Transcoder",
                              "Produit un fichier dans le format choisi (conteneur, codecs, taille, cadence, sonie, extrait), "
                              "sur le nœud media (conteneur FFmpeg dédié, NVIDIA si disponible). Le fichier sert aux briques "
                              "suivantes : Créer un asset, Déposer sur un stockage, Contrôle qualité.", "film", "Traitements",
                              (*TRANSCODE_PARAMS,
                               Param("update_created", "bool", "Mettre à jour l'asset créé par ce workflow", default=True,
                                     help="Si le média est un asset créé plus haut par « Créer un asset », son fichier est "
                                          "remplacé par le transcodage et réindexé (informations techniques, proxy). "
                                          "Sans effet sur un média existant.")),
                              produces=(("file_name", "nom du fichier produit"), ("file_ext", "extension"),
                                        ("file_size", "taille (octets)"), ("encoder", "encodeur utilisé"))),
                        _validate_transcode, _run_transcode),
    "media.qc": (Brick("media.qc", "action", "Contrôle qualité",
                       "Vérifie le fichier : pistes, durée, codec, résolution, cadence, sonie EBU R 128, noirs, images "
                       "figées, silences. Sortie « conforme » ou « non conforme », avec le rapport.", "check", "Traitements",
                       QC_PARAMS, outputs=(("pass", "conforme"), ("fail", "non conforme")),
                       produces=(("passed", "conforme (oui / non)"), ("failed", "contrôles en échec"),
                                 ("duration", "durée (s)"), ("loudness", "sonie intégrée (LUFS)"),
                                 ("true_peak", "crête vraie (dBTP)"), ("fps", "cadence"), ("resolution", "résolution"),
                                 ("video_codec", "codec vidéo"), ("loudness_ok", "sonie conforme (oui / non)"))),
                 _validate_qc, _run_qc),
    "asset.create": (Brick("asset.create", "action", "Créer un asset",
                           "Crée un nouvel asset à partir d'un fichier (par défaut celui produit par « Transcoder ») ; il "
                           "est indexé et reçoit vignette et proxy comme un dépôt.", "plus", "Traitements",
                           (Param("source", "choice", "Fichier", default="last", choices=media.SOURCES), *NEW_ASSET_PARAMS)),
                     _validate_create, _run_create),
    "asset.copy": (Brick("asset.copy", "action", "Copie physique",
                         "Crée une copie indépendante du média (nouveau fichier original et dérivés recopiés) : dans le "
                         "stockage de Theia (dossier du média ou dossier choisi), ou déposée sur un stockage SMB/NFS en "
                         "lecture et écriture (le nouvel asset est indexé dans le dossier de ce stockage).", "copy",
                         "Traitements", COPY_PARAMS),
                   _validate_physical_copy, _run_copy),
    "asset.link": (Brick("asset.link", "action", "Copie virtuelle",
                         "Crée un second asset qui partage le fichier original de la source (aucune copie du fichier) : "
                         "métadonnées et dossier propres. Le fichier n'est supprimé qu'avec le dernier asset qui le désigne.",
                         "link", "Traitements", NEW_ASSET_PARAMS),
                   _validate_copy, _run_link),
    "media.deposit": (Brick("media.deposit", "action", "Déposer sur un stockage",
                            "Copie un fichier (original, proxy ou fichier produit) sur un stockage SMB/NFS en écriture, "
                            "sous un nom choisi, ou à côté de l'original ; jamais de fichier partiel sous le nom final. "
                            "Le fichier déposé n'est pas indexé : il ne devient pas un média.", "upload", "Traitements",
                            (Param("source", "choice", "Fichier", default="last", choices=DEPOSIT_SOURCES),
                             Param("place", "choice", "Où", default="storage", choices=DEPOSIT_PLACES,
                                   help="À côté de l'original : son stockage SMB/NFS doit être en lecture et écriture. Original "
                                        "dans le stockage de Theia : le fichier est joint à la fiche du média."),
                             Param("storage_id", "deposit_storage", "Stockage", required=True, when=("place", ("storage",))),
                             Param("subdir", "template", "Sous-dossier", help="Vide : racine du stockage. " + TEMPLATE_HELP,
                                   when=("place", ("storage",))),
                             Param("filename", "template", "Nom du fichier (sans extension)", help="Vide : nom du fichier source, ou de "
                                   "l'original à côté de lui. " + TEMPLATE_HELP),
                             Param("conflict", "choice", "Si le fichier existe", default="fail", choices=CONFLICTS))),
                      _validate_deposit, _run_deposit),
    "metadata.write": (Brick("metadata.write", "action", "Écrire un fichier compagnon",
                             "Écrit les métadonnées du média (identité, technique, champs) en XML ou JSON à côté de l'original, "
                             "sous le même nom. Original dans le stockage de Theia : le fichier est joint à la fiche du média.",
                             "edit", "Métadonnées",
                             (Param("format", "choice", "Format", default="xml", choices=COMPANION_FORMATS),
                              Param("filename", "template", "Nom du fichier (sans extension)", help="Vide : nom de l'original. " + TEMPLATE_HELP),
                              Param("conflict", "choice", "Si le fichier existe", default="fail", choices=CONFLICTS))),
                       _validate_write_sidecar, _run_write_sidecar),
}

ACTIONS.update(MEDIA_ACTIONS)
