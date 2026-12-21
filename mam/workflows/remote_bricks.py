"""Briques « Livrer » (SFTP, FTPS, FTP, S3), « Archiver » et « Restaurer » : transferts exécutés sur le nœud media
(service transcoder) vers les destinations de Paramètres → Destinations (mam.workflows.transfer)."""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.models import Asset, AssetVersion, Folder, Storage
from mam.permissions import Right
from mam.workflows import transfer
from mam.workflows.bricks import (ACTIONS, TEMPLATE_HELP, Brick, BrickError, BrickInvalid, Param, Postpone, StepContext,
                                  _check_right, _require_asset, _text_param, render_template, template_errors)
from mam.workflows.media_bricks import SOURCES_FILE, await_job, deposit_targets, safe_name, source_file

COLD_RETRY = timedelta(minutes=30)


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
    if transfer.get_target(db, target_id) is None:
        errors["target_id"] = "choisissez une destination (Paramètres → Destinations)"
    source = params.get("source") or "last"
    if source not in SOURCES_FILE:
        errors["source"] = "choix inconnu"
    conflict = params.get("conflict") or "fail"
    if conflict not in transfer.CONFLICTS:
        errors["conflict"] = "choix inconnu"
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
                                   "path": rel, "conflict": ctx.params.get("conflict", "fail")},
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
        if transfer.get_target(db, out["target_id"]) is None:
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


def _run_archive(ctx: StepContext) -> dict:
    """Original envoyé à la destination, vérifié, puis retiré du stockage objet de Theia (le proxy, les vignettes et
    les métadonnées restent). Stockage SMB/NFS : l'original y reste lisible (média « en place »)."""
    asset = _require_asset(ctx)
    folder = ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None
    _check_right(ctx, folder, Right.EDIT, "le dossier du média")
    if (ctx.output or {}).get("media_job") is None:
        if asset.archive:
            return {"archived": False, "skipped": True, "message": f"déjà archivé ({asset.archive.get('target')})"}
        if asset.storage_id is not None:
            raise BrickError("l'original est déjà sur un stockage SMB/NFS (média indexé en place) : rien à archiver")
        others = ctx.db.scalar(select(Asset.id).where(Asset.storage_key == asset.storage_key, Asset.id != asset.id).limit(1))
        if others is not None or ctx.db.scalar(select(AssetVersion.id).where(AssetVersion.storage_key == asset.storage_key).limit(1)):
            raise BrickError("une copie virtuelle ou une version désigne cet original : archivage refusé")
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
    asset = ctx.db.scalar(select(Asset).where(Asset.id == asset.id).with_for_update())
    if asset.storage_key != (job.params or {}).get("source_key") or asset.file_version != (job.params or {}).get("file_version"):
        raise BrickError("l'original a changé pendant l'archivage (nouvelle version) : relancez l'étape")
    old_key = asset.storage_key
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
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


def _run_restore(ctx: StepContext) -> dict:
    """Original rapatrié dans le stockage objet de Theia depuis son archive (S3 froid : restauration demandée au
    service, l'étape attend et réessaie toutes les 30 min)."""
    asset = _require_asset(ctx)
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.EDIT, "le dossier du média")
    a = asset.archive
    if not a:
        return {"restored": False, "skipped": True, "message": "original non archivé : rien à restaurer"}
    out = dict(ctx.output or {})
    if out.get("media_job") is None:
        dest = f"originals/{asset.id}"
        params = {"dest_key": dest, "size": a.get("size") or asset.size_bytes, "delete_after": not ctx.params.get("keep_archive", True),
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
    asset = ctx.db.scalar(select(Asset).where(Asset.id == asset.id).with_for_update())
    asset.storage_key = (job.params or {})["dest_key"]
    if a["kind"] == "storage":
        asset.storage_id = asset.location_path = asset.location_mtime = asset.missing_since = None
    asset.archive = None
    ctx.db.flush()
    return {"restored": True, "message": f"original restauré depuis {a.get('target')}"
            + ("" if ctx.params.get("keep_archive", True) else " (archive supprimée)")}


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
}
ACTIONS.update(REMOTE_ACTIONS)
