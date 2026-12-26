"""Briques « Livrer » (SFTP, FTPS, FTP, S3), « Archiver » et « Restaurer » : transferts exécutés sur le nœud media
(service transcoder) vers les destinations de Paramètres → Destinations (mam.workflows.transfer)."""
from __future__ import annotations

import os
import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.models import Asset, Derivative, DerivativeStatus, Folder, Storage, WorkflowMediaJob
from mam.permissions import Right
from mam.storage_refs import shared_by_others
from mam.workflows import media, transfer
from mam.workflows.bricks import (ACTIONS, TEMPLATE_HELP, Brick, BrickError, BrickInvalid, Param, Postpone, StepContext,
                                  _check_right, _require_asset, _text_param, render_template, require_indexed, template_errors)
from mam.workflows.media_bricks import SOURCES_FILE, await_job, deposit_targets, package_of, safe_name, source_file

COLD_RETRY = timedelta(minutes=30)
BUSY_RECHECK = timedelta(seconds=15)
BUSY_MAX = timedelta(hours=12)            # attente du proxy et des autres traitements avant l'archivage


def _templates(params: dict, keys: tuple[str, ...], errors: dict) -> None:
    for k in keys:
        if bad := template_errors(str(params.get(k) or "")):
            errors[k] = "variable inconnue : " + ", ".join(bad)


def _rel_path(text: str) -> str:
    parts = [p for p in (text or "").replace("\\", "/").split("/") if p not in ("", ".")]
    if ".." in parts:
        raise BrickError("sous-dossier invalide (« .. » interdit)")
    return "/".join(parts)


# --- Livrer ---------------------------------------------------------------------------------------------------------

def _validate_deliver(db: Session, principal: Principal, params: dict) -> dict:
    errors: dict = {}
    target_id = str(params.get("target_id") or "")
    target = transfer.get_delivery_target(db, target_id)
    if target is None:
        errors["target_id"] = "choisissez une destination (Paramètres → Destinations)"
    source = params.get("source") or "last"
    if source not in SOURCES_FILE:
        errors["source"] = "choix inconnu"
    conflict = params.get("conflict") or "fail"
    if conflict not in transfer.CONFLICTS:
        errors["conflict"] = "choix inconnu"
    elif conflict == "rename" and (target or {}).get("kind") == "aspera":
        errors["conflict"] = "Aspera ne dit pas si un nom est déjà pris : choisissez « Échouer » ou « Remplacer »"
    out = {"target_id": target_id, "source": source, "conflict": conflict}
    for key in ("subdir", "filename"):
        try:
            out[key] = _text_param(params, key, False, 300)
        except BrickInvalid as exc:
            errors.update(exc.errors)
    if ".." in (out.get("subdir") or "").replace("\\", "/").split("/"):
        errors["subdir"] = "« .. » interdit"
    _templates(params, ("subdir", "filename"), errors)
    if errors:
        raise BrickInvalid(errors)
    return out


def _run_deliver(ctx: StepContext) -> dict:
    asset = _require_asset(ctx)
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.READ, "le dossier du média")
    if (ctx.output or {}).get("media_job") is None:
        target = transfer.get_target(ctx.db, ctx.params["target_id"])
        if target is None:
            raise BrickError("destination supprimée (Paramètres → Destinations)")
        src = source_file(ctx, ctx.params.get("source", "last"))
        rendered = render_template(ctx.params.get("filename") or "", ctx)
        name = safe_name(rendered or os.path.splitext(src.get("name") or asset.title)[0], src.get("ext"))
        rel = "/".join(x for x in (_rel_path(render_template(ctx.params.get("subdir") or "", ctx)), name) if x)
        await_job(ctx, "deliver", {"target_id": target["id"], "source_key": src["key"], "size": src.get("size"),
                                   "path": rel, "conflict": ctx.params.get("conflict", "fail"), **package_of(src, name)},
                  {"source": src.get("label"), "target": target["name"]})
    job = await_job(ctx, "deliver", {})
    r = job.result or {}
    return {"delivered": True, "target": r.get("target"), "path": r.get("path"), "size": r.get("size"),
            "vars": {"path": r.get("path"), "size": r.get("size"), "target": r.get("target")},
            "message": f"{r.get('target')} › {r.get('path')} ({(r.get('size') or 0) / 1024 ** 2:.1f} Mo)"}


# --- Archiver / Restaurer --------------------------------------------------------------------------------------------

ARCHIVE_MODES = {"remote": "Destination distante (S3, SFTP, FTP)", "storage": "Stockage SMB/NFS en écriture"}


def _validate_archive(db: Session, principal: Principal, params: dict) -> dict:
    errors: dict = {}
    mode = params.get("mode") or "remote"
    out: dict = {"mode": mode}
    if mode not in ARCHIVE_MODES:
        errors["mode"] = "choix inconnu"
    elif mode == "remote":
        out["target_id"] = str(params.get("target_id") or "")
        if transfer.get_file_target(db, out["target_id"]) is None:
            errors["target_id"] = "choisissez une destination (Paramètres → Destinations)"
    else:
        out["storage_id"] = str(params.get("storage_id") or "")
        if out["storage_id"] not in {str(s.id) for s in deposit_targets(db, principal) if not s.is_playout}:
            errors["storage_id"] = "choisissez un stockage en écriture autorisé"
    try:
        out["subdir"] = _text_param(params, "subdir", False, 300)
    except BrickInvalid as exc:
        errors.update(exc.errors)
    if ".." in (out.get("subdir") or "").replace("\\", "/").split("/"):
        errors["subdir"] = "« .. » interdit"
    _templates(params, ("subdir",), errors)
    if errors:
        raise BrickInvalid(errors)
    return out


def _archive_target(ctx: StepContext) -> tuple[dict | None, Storage | None]:
    if ctx.params["mode"] == "remote":
        t = transfer.get_target(ctx.db, ctx.params["target_id"])
        if t is None:
            raise BrickError("destination supprimée (Paramètres → Destinations)")
        return t, None
    st = next((s for s in deposit_targets(ctx.db, ctx.principal) if str(s.id) == ctx.params["storage_id"]), None)
    if st is None:
        raise BrickError("le propriétaire du workflow ne peut plus déposer sur ce stockage (droits, stockage désactivé "
                         "ou en lecture seule)")
    return None, st


def _wait_original_free(ctx: StepContext, asset: Asset) -> None:
    """L'original sert encore (vignette ou proxy pas encore faits, format pivot en cours, autre traitement de workflow) :
    l'étape attend. Retiré trop tôt, le proxy ne pouvait plus jamais être créé."""
    from mam.reconcile import EXPECTED_DERIVATIVES
    rows = {d.kind.value: d for d in ctx.db.scalars(select(Derivative).where(Derivative.asset_id == asset.id))}
    detected = (asset.media_metadata or {}).get("detected_kind")
    busy = [k for k in EXPECTED_DERIVATIVES.get(detected, ()) if k not in rows]
    busy += [k for k, d in rows.items() if d.removed_at is None and k != "waveform"      # forme d'onde : lue sur le proxy
             and d.status in (DerivativeStatus.PENDING, DerivativeStatus.PROCESSING)]
    if not busy and ctx.db.scalar(select(WorkflowMediaJob.id).where(
            WorkflowMediaJob.asset_id == asset.id, WorkflowMediaJob.status.in_(("pending", "processing"))).limit(1)) is None:
        return
    out = dict(ctx.output or {})
    started = datetime.fromisoformat(out["busy_since"]) if out.get("busy_since") else ctx.now
    if ctx.now - started > BUSY_MAX:
        raise BrickError("l'original est encore utilisé par d'autres traitements au bout de 12 h : archivage abandonné")
    out.update(busy_since=started.isoformat(), waiting=True,
               detail="en attente des traitements de l'original" + (f" ({', '.join(sorted(set(busy)))})" if busy else ""))
    raise Postpone(ctx.now + BUSY_RECHECK, out, status="running")


def _run_archive(ctx: StepContext) -> dict:
    """Original envoyé à la destination, vérifié, puis retiré du stockage objet de Theia (le proxy, les vignettes et
    les métadonnées restent). Stockage SMB/NFS : l'original y reste lisible (média « en place »)."""
    asset = _require_asset(ctx)
    if asset.subclip_id is not None:
        raise BrickError("subclip : son original est celui du média d'origine, archivez ou restaurez ce dernier")
    folder = ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None
    _check_right(ctx, folder, Right.EDIT, "le dossier du média")
    if (ctx.output or {}).get("media_job") is None:
        if asset.archive:
            return {"archived": False, "skipped": True, "message": f"déjà archivé ({asset.archive.get('target')})"}
        if asset.storage_id is not None:
            raise BrickError("l'original est déjà sur un stockage SMB/NFS (média indexé en place) : rien à archiver")
        if shared_by_others(ctx.db, asset):
            raise BrickError("une copie virtuelle ou une version désigne cet original : archivage refusé")
        require_indexed(ctx, asset)
        _wait_original_free(ctx, asset)
        target, storage = _archive_target(ctx)
        sub = _rel_path(render_template(ctx.params.get("subdir") or "", ctx))
        name = safe_name(f"{asset.code}_{os.path.splitext(asset.filename or asset.title)[0]}",
                         os.path.splitext(asset.filename or "")[1].lstrip(".").lower() or None)
        common = {"source_key": asset.storage_key, "size": asset.size_bytes, "file_version": asset.file_version}
        if target is not None:
            await_job(ctx, "archive", {**common, "target_id": target["id"], "path": "/".join(x for x in (sub, name) if x),
                                       "conflict": "rename"}, {"target": target["name"]})
        else:
            await_job(ctx, "deposit", {**common, "storage_id": str(storage.id), "subdir": sub or None, "filename": name,
                                       "conflict": "rename"}, {"target": storage.name})
    job = await_job(ctx, ctx.params["mode"] == "remote" and "archive" or "deposit", {})
    r = job.result or {}
    asset = ctx.db.scalar(select(Asset).where(Asset.id == asset.id).with_for_update()
                          .execution_options(populate_existing=True))
    if asset.storage_key != (job.params or {}).get("source_key") or asset.file_version != (job.params or {}).get("file_version"):
        raise BrickError("l'original a changé pendant l'archivage (nouvelle version) : relancez l'étape")
    if shared_by_others(ctx.db, asset):               # copie virtuelle créée pendant l'envoi : son fichier est gardé
        raise BrickError("une copie virtuelle de cet original a été créée pendant l'archivage : original gardé dans Theia "
                         f"(copie déjà envoyée : {r.get('path')})")
    old_key = asset.storage_key
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    asset.restored_at = None
    if ctx.params["mode"] == "remote":
        asset.archive = {"kind": "remote", "target_id": ctx.params["target_id"], "target": r.get("target"),
                         "path": r.get("path"), "size": r.get("size"), "storage_class": r.get("storage_class"), "at": now,
                         "run_id": ctx.run_id}
    else:
        from mam.storages.files import external_key
        sid = uuid.UUID(ctx.params["storage_id"])
        asset.storage_key, asset.storage_id = external_key(sid, r["path"]), sid
        asset.location_path, asset.location_mtime, asset.missing_since = r["path"], r.get("mtime"), None
        asset.archive = {"kind": "storage", "storage_id": str(sid), "target": r.get("storage"), "path": r.get("path"),
                         "size": r.get("size"), "at": now, "run_id": ctx.run_id}
    ctx.db.flush()

    def purge() -> None:
        from mam.storage import get_storage
        try:
            get_storage().delete(old_key)
        except Exception:
            import logging
            logging.getLogger(__name__).error(
                "original archivé mais resté dans le stockage objet", extra={"event": "storage_orphans", "orphans": [old_key],
                                                                         "run_id": ctx.run_id})
    ctx.after_commit.append(purge)
    a = asset.archive
    return {"archived": True, "target": a["target"], "path": a["path"], "size": a["size"],
            "vars": {"target": a["target"], "path": a["path"]},
            "message": f"original archivé : {a['target']} › {a['path']}"}


def _validate_restore(db: Session, principal: Principal, params: dict) -> dict:
    return {"keep_archive": bool(params.get("keep_archive", True))}


def _keep_on_storage(db: Session, asset: Asset, archive: dict) -> bool:
    """Original restauré d'un stockage SMB/NFS : sa copie archivée est notée pour que le prochain scan n'en fasse pas un second média.
    Rend vrai si elle doit rester (stockage en lecture seule). Sans taille : Theia ne l'a pas forcément écrite, elle n'est jamais supprimée avec le média."""
    from mam.models import Storage, StorageCompanionFile
    storage = db.get(Storage, uuid.UUID(archive["storage_id"]))
    if storage is None:
        return True
    row = db.scalar(select(StorageCompanionFile).where(StorageCompanionFile.storage_id == storage.id, StorageCompanionFile.path == archive["path"]))
    if row is None:
        row = StorageCompanionFile(storage_id=storage.id, path=archive["path"])
        db.add(row)
    row.asset_id, row.size, row.mtime, row.written_at = asset.id, None, None, datetime.now(timezone.utc)
    return bool(storage.read_only)


def _run_restore(ctx: StepContext) -> dict:
    """Original rapatrié dans le stockage objet de Theia depuis son archive (S3 froid : restauration demandée au
    service, l'étape attend et réessaie toutes les 30 min)."""
    asset = _require_asset(ctx)
    if asset.subclip_id is not None:
        raise BrickError("subclip : son original est celui du média d'origine, archivez ou restaurez ce dernier")
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.EDIT, "le dossier du média")
    if (ctx.output or {}).get("phase") == "cleanup":     # 2e travail : copie archivée supprimée, original déjà revenu
        job = await_job(ctx, "unarchive", {})
        removed = bool((job.result or {}).get("removed"))
        return {"restored": True, "archive_removed": removed, "message": f"original restauré depuis {ctx.output.get('target')}"
                + (" (archive supprimée)" if removed else " (copie archivée non supprimée : voir les journaux)")}
    a = asset.archive
    if not a:
        return {"restored": False, "skipped": True, "message": "original non archivé : rien à restaurer"}
    out = dict(ctx.output or {})
    if out.get("media_job") is None:
        # Clé neuve, comme pour une nouvelle version : « originals/<id> » peut être le fichier de la version 1.
        params = {"dest_key": f"originals/{asset.id}/{uuid.uuid4()}", "size": a.get("size") or asset.size_bytes,
                  "mime": asset.mime_type}
        if a["kind"] == "remote":
            if transfer.get_target(ctx.db, a["target_id"]) is None:
                raise BrickError(f"destination de l'archive supprimée ({a.get('target')}) : recréez-la dans Paramètres")
            params.update(target_id=a["target_id"], path=a["path"])
        else:
            params.update(source_key=asset.storage_key, storage_id=a["storage_id"], path=a["path"])
        await_job(ctx, "restore", params, {"target": a.get("target"), **({"cold_since": out["cold_since"]} if out.get("cold_since") else {})})
    job = await_job(ctx, "restore", {})
    r = job.result or {}
    if r.get("cold"):                                 # S3 Glacier : restauration en cours chez le fournisseur
        raise Postpone(ctx.now + COLD_RETRY, {"media_job": None, "cold_since": out.get("cold_since") or ctx.now.isoformat(),
                                              "detail": r.get("message"), "message": r.get("message")}, status="on_hold")
    asset = ctx.db.scalar(select(Asset).where(Asset.id == asset.id).with_for_update()
                          .execution_options(populate_existing=True))
    if asset.archive != a:
        raise BrickError("le média a changé pendant la restauration : relancez l'étape")
    asset.storage_key = (job.params or {})["dest_key"]
    keep = bool(ctx.params.get("keep_archive", True))
    if a["kind"] == "storage":
        keep = _keep_on_storage(ctx.db, asset, a) or keep
        asset.storage_id = asset.location_path = asset.location_mtime = asset.missing_since = None
    asset.archive, asset.restored_at = None, ctx.now
    ctx.db.flush()
    if not keep:
        # Copie archivée supprimée par un 2e travail, lancé dans la transaction qui enregistre le retour de l'original :
        # jamais une archive supprimée alors que l'asset la désigne encore.
        ctx.output = None
        where = {"target_id": a["target_id"]} if a["kind"] == "remote" else {"storage_id": a["storage_id"]}
        await_job(ctx, "unarchive", {**where, "path": a["path"]}, {"phase": "cleanup", "target": a.get("target")})
    return {"restored": True, "message": f"original restauré depuis {a.get('target')}"}


def _validate_restore_part(db: Session, principal: Principal, params: dict) -> dict:
    errors: dict = {}
    out: dict = {}
    for key in ("start", "end", "filename"):
        try:
            out[key] = _text_param(params, key, False, 300)
        except BrickInvalid as exc:
            errors.update(exc.errors)
    _templates(params, ("start", "end", "filename"), errors)
    if bool(out.get("start")) != bool(out.get("end")):
        errors["end" if out.get("start") else "start"] = "indiquez le début et la fin, ou aucun des deux (subclip)"
    for key in ("start", "end"):
        if out.get(key) and "{" not in out[key] and key not in errors and not POINT_RE.fullmatch(out[key].strip()):
            errors[key] = "timecode attendu HH:MM:SS:II, ou un nombre de secondes"
    try:
        out["handles"] = float(params.get("handles") or 0)
    except (TypeError, ValueError):
        out["handles"] = -1
    if not 0 <= out["handles"] <= 60:
        errors["handles"] = "entre 0 et 60 secondes"
    if errors:
        raise BrickInvalid(errors)
    return out


POINT_RE = re.compile(r"\d{1,2}:\d{2}:\d{2}([:;]\d{2}|[.,]\d+)?|\d+([.,]\d+)?")


def _point(text: str, asset: Asset) -> float:
    """Secondes depuis le début du média : timecode compté depuis le début du fichier (celui affiché par Theia), ou secondes."""
    from mam.workflows.media_ops import probe_fps, tc_to_frames
    text = text.strip()
    if not POINT_RE.fullmatch(text):
        raise BrickError(f"point « {text} » illisible (attendu HH:MM:SS:II, ou un nombre de secondes)")
    if ":" not in text:
        return float(text.replace(",", "."))
    parts = re.split("[:;]", text)
    if len(parts) == 4:
        fps = probe_fps(asset.media_metadata or {}) or 25.0
        try:
            return tc_to_frames(text, fps) / fps
        except ValueError as exc:
            raise BrickError(str(exc)) from None
    h, m, s = parts
    return int(h) * 3600 + int(m) * 60 + float(s.replace(",", "."))


def _run_restore_part(ctx: StepContext) -> dict:
    """Extrait de l'original recopié sans réencodage dans un fichier de travail ; l'original reste archivé."""
    asset = _require_asset(ctx)
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.READ, "le dossier du média")
    out = dict(ctx.output or {})
    if out.get("media_job") is None:
        begin, end = (render_template(ctx.params.get(k) or "", ctx) for k in ("start", "end"))
        if begin and end:
            offset = float(ctx.clip["tc_in"]) if ctx.clip and asset.subclip_id is not None else 0.0      # points comptés dans le subclip
            a, b = offset + _point(begin, asset), offset + _point(end, asset)
        elif ctx.clip:
            a, b = float(ctx.clip["tc_in"]), float(ctx.clip["tc_out"])
        else:
            raise BrickError("indiquez le début et la fin de l'extrait, ou lancez le workflow sur un subclip")
        if b <= a:
            raise BrickError("la fin de l'extrait doit être après son début")
        owner = asset
        if asset.subclip_id is not None and asset.subclip is not None:
            owner = ctx.db.get(Asset, asset.subclip.asset_id) or asset
        total, handles = owner.duration_seconds, float(ctx.params.get("handles") or 0)
        if total and a >= total:
            raise BrickError(f"l'extrait commence après la fin du média ({total:.1f} s)")
        a, b = max(0.0, a - handles), min(b + handles, total or b + handles)
        stem = render_template(ctx.params.get("filename") or "", ctx) or f"{os.path.splitext(asset.filename or asset.title)[0]}_extrait"
        ext = os.path.splitext(owner.filename or "")[1].lstrip(".").lower()
        params = {"start": round(a, 3), "end": round(b, 3), "duration": total, "ext": ext if ext.isalnum() and len(ext) < 8 else "mov",
                  "output_key": f"{media.WORK_PREFIX}{ctx.run_id}/{uuid.uuid4().hex}.mov", "filename": safe_name(stem, "mov")}
        archive = owner.archive or {}
        if archive.get("kind") == "remote":
            if transfer.get_target(ctx.db, archive["target_id"]) is None:
                raise BrickError(f"destination de l'archive supprimée ({archive.get('target')}) : recréez-la dans Paramètres")
            params.update(target_id=archive["target_id"], path=archive["path"], size=archive.get("size"))
        else:
            params["source_key"] = owner.storage_key
        await_job(ctx, "restore_part", params, {"source": archive.get("target") or "original",
                                                **({"cold_since": out["cold_since"]} if out.get("cold_since") else {})})
    job = await_job(ctx, "restore_part", {})
    r, p = job.result or {}, job.params or {}
    if r.get("cold"):
        raise Postpone(ctx.now + COLD_RETRY, {"media_job": None, "cold_since": out.get("cold_since") or ctx.now.isoformat(),
                                              "detail": r.get("message"), "message": r.get("message")}, status="on_hold")
    read, total = (r.get(k) or 0 for k in ("read", "total"))
    return {"file": r["file"], "read_bytes": read, "total_bytes": total,
            "vars": {"read": read, "total": total, "duration": r["file"].get("duration")},
            "message": f"{(r['file'].get('duration') or 0):.1f} s extraites, {read / 1024 ** 2:.0f} Mo lus sur {total / 1024 ** 2:.0f} Mo"
                       + (f" (fichier entier : {r['whole']})" if r.get("whole") and p.get("target_id") else "")}


REMOTE_ACTIONS = {
    "delivery.send": (Brick("delivery.send", "action", "Livrer (SFTP / FTP / S3)",
                            "Envoie le fichier à une destination distante de Paramètres → Destinations (SFTP, FTPS, FTP, "
                            "S3 : AWS, MinIO, Ceph…) : client, diffuseur, cloud. Envoi atomique (fichier temporaire puis "
                            "renommage), depuis le worker. Variables : chemin, taille.", "upload", "Intégrations",
                            (Param("target_id", "delivery_target", "Destination", required=True),
                             Param("source", "choice", "Fichier", default="last", choices=SOURCES_FILE),
                             Param("subdir", "template", "Sous-dossier distant",
                                   help="Sous le dossier de base de la destination ; variables possibles (ex. {const.client}/"
                                        "{date}). " + TEMPLATE_HELP),
                             Param("filename", "template", "Nom du fichier (sans extension)",
                                   help="Vide : nom du fichier source. " + TEMPLATE_HELP),
                             Param("conflict", "choice", "Si le nom existe déjà", default="fail", choices=transfer.CONFLICTS)),
                            produces=(("path", "chemin distant"), ("size", "taille envoyée (octets)"), ("target", "destination"))),
                      _validate_deliver, _run_deliver),
    "asset.archive": (Brick("asset.archive", "action", "Archiver",
                            "Envoie l'original vers une archive (seau S3 — classe Glacier possible —, serveur SFTP/FTP, ou "
                            "NAS SMB/NFS), vérifie la copie puis le retire du stockage de Theia : le proxy, les vignettes et "
                            "les métadonnées restent, l'asset est marqué « archivé ». Sur un NAS, l'original reste lisible. "
                            "« Restaurer » le rapatrie.", "download", "Médias",
                            (Param("mode", "choice", "Archive", default="remote", choices=ARCHIVE_MODES),
                             Param("target_id", "delivery_target", "Destination", when=("mode", ("remote",))),
                             Param("storage_id", "deposit_storage", "Stockage", when=("mode", ("storage",))),
                             Param("subdir", "template", "Sous-dossier", help="Ex. {date} ou {asset.fields.programme}. "
                                   "Nom du fichier : <ID court>_<nom d'origine>. " + TEMPLATE_HELP)),
                            produces=(("target", "archive"), ("path", "chemin de l'original archivé"))),
                      _validate_archive, _run_archive),
    "asset.restore": (Brick("asset.restore", "action", "Restaurer",
                            "Rapatrie dans Theia l'original d'un média archivé (téléchargement, traitements, Send to à "
                            "nouveau possibles). S3 Glacier : restauration demandée au service, l'étape attend (quelques "
                            "heures) et réessaie toutes les 30 min. Média non archivé : rien à faire.", "upload", "Médias",
                            (Param("keep_archive", "bool", "Garder la copie archivée", default=True),)),
                      _validate_restore, _run_restore),
    "asset.restore_part": (Brick("asset.restore_part", "action", "Restaurer un extrait",
                                 "Rapatrie seulement un passage de l'original archivé, sans lire tout le fichier ni réencoder. Sur un subclip, "
                                 "l'extrait est le subclip lui-même. L'original reste archivé ; la suite du workflow reçoit l'extrait (Créer un "
                                 "asset, Transcoder, Livrer…). MOV, MP4, MXF, TS : lecture partielle ; autre format : fichier entier lu.",
                                 "upload", "Médias",
                                 (Param("start", "template", "Début", help="HH:MM:SS:II depuis le début du média, ou secondes. Vide : le subclip."),
                                  Param("end", "template", "Fin", help="Même format. Vide : le subclip."),
                                  Param("handles", "number", "Marge avant et après (secondes)", default=0, min=0, max=60),
                                  Param("filename", "template", "Nom du fichier (sans extension)", help="Vide : nom du média suivi de « _extrait ». "
                                        + TEMPLATE_HELP)),
                                 produces=(("read", "octets lus dans l'archive"), ("total", "taille de l'original (octets)"), ("duration", "durée de l'extrait (s)"))),
                           _validate_restore_part, _run_restore_part),
}
ACTIONS.update(REMOTE_ACTIONS)
