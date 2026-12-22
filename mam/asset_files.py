"""Tous les fichiers d'un média : l'original (« fichier noble ») et ce que Theia en a tiré — proxy, vignette, forme
d'onde, format pivot, versions, sous-titres et autres fichiers des workflows, rapports joints, fichiers écrits à côté
de l'original. Sert à l'arborescence de la fiche (GET /assets/{id}/files) et à la suppression du média, qui ne laisse
aucun de ces fichiers derrière elle."""
from __future__ import annotations

import os

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from mam.models import (NO_FOLDER, Asset, Derivative, DerivativeKind, Storage, StorageCompanionFile, Workflow, WorkflowMediaJob,
                        WorkflowRun, WorkflowStep)

MAX_WORK_JOBS = 200          # fiche : travaux de workflow les plus récents (un média n'en a que quelques-uns)


def release_files(db: Session, asset: Asset, network: bool) -> int:
    """À appeler juste AVANT de supprimer la fiche, dans la même transaction. Fichiers de travail des workflows
    (sous-titres, transcodages…) : marqués, supprimés par le nettoyage du service workflow dès que leur job est
    terminé (10 min au plus). `network` : fichiers écrits par Theia à côté de l'original, supprimés du partage par le
    service transcoder (seul à monter les stockages en écriture). Renvoie le nombre de ces fichiers.
    Les originaux, dérivés, versions et pièces jointes restent à la charge de l'appelant."""
    db.execute(update(WorkflowMediaJob).where(WorkflowMediaJob.asset_id == asset.id).values(discard=True)
               .execution_options(synchronize_session=False))
    # Exécutions du média : son dossier actuel, pour qu'elles ne deviennent pas visibles à tous une fois l'asset supprimé.
    db.execute(update(WorkflowRun).where(WorkflowRun.asset_id == asset.id).values(folder_id=asset.folder_id or NO_FOLDER)
               .execution_options(synchronize_session=False))
    if not network:
        return 0
    rows = list(db.scalars(select(StorageCompanionFile).where(StorageCompanionFile.asset_id == asset.id)))
    if rows:
        db.add(WorkflowMediaJob(kind="purge_files", status="pending", params={"title": asset.title, "files": [
            {"id": str(r.id), "storage_id": str(r.storage_id), "path": r.path, "size": r.size, "mtime": r.mtime} for r in rows]}))
    return len(rows)


def _node(node_id: str, parent: str | None, kind: str, name: str, path: str | None, **extra) -> dict:
    return {"id": node_id, "parent": parent, "kind": kind, "name": name, "path": path, "storage": None, "size_bytes": None,
            "status": "ready", "source": None, "attachment_id": None, "created_at": None, **extra}


def files_of(db: Session, asset: Asset, bucket: str) -> list[dict]:
    """Arborescence à plat ({id, parent…}) : l'original d'abord, puis ses fichiers. `storage` : nom du stockage
    SMB/NFS ou de l'archive ; None : stockage de Theia (MinIO), `path` = « bucket/clé »."""
    def objects(key: str | None) -> str | None:
        return f"{bucket}/{key}" if key else None
    archive = asset.archive or {}
    root = _node("original", None, "original", asset.filename, objects(asset.storage_key), size_bytes=asset.size_bytes,
                 created_at=asset.file_version_at or asset.created_at)
    if asset.storage_id is not None:
        root.update(storage=asset.storage.name if asset.storage else None, path=asset.location_path,
                    status="missing" if asset.missing_since else "ready")
    elif archive.get("kind") == "remote":
        root.update(storage=archive.get("target"), path=archive.get("path"), status="archived")
    elif (asset.storage_key or "").startswith("storages/"):         # copie virtuelle d'un original SMB/NFS
        from mam.storages.files import parse_key
        sid, rel = parse_key(asset.storage_key)
        other = db.get(Storage, sid)
        root.update(storage=other.name if other else None, path=rel)
    out = [root]
    derivs: dict[DerivativeKind, Derivative] = {d.kind: d for d in asset.derivatives}
    for kind in (DerivativeKind.PROXY, DerivativeKind.WAVEFORM, DerivativeKind.THUMBNAIL, DerivativeKind.PIVOT):
        d = derivs.get(kind)
        if d is None:
            continue
        # La forme d'onde est calculée sur le proxy.
        parent = "proxy" if kind is DerivativeKind.WAVEFORM and DerivativeKind.PROXY in derivs else "original"
        done = d.status.value == "ready"
        out.append(_node(kind.value, parent, kind.value, asset.filename if d.uses_original else os.path.basename(d.storage_key),
                         root["path"] if d.uses_original else objects(d.storage_key) if done else None,
                         storage=root["storage"] if d.uses_original else None, size_bytes=d.size_bytes,
                         status="original" if d.uses_original else d.status.value))
    for c in db.execute(select(StorageCompanionFile, Storage.name).join(Storage, Storage.id == StorageCompanionFile.storage_id)
                        .where(StorageCompanionFile.asset_id == asset.id).order_by(StorageCompanionFile.path)).all():
        out.append(_node(f"companion-{c[0].id}", "original", "companion", os.path.basename(c[0].path), c[0].path, storage=c[1],
                         size_bytes=c[0].size, created_at=c[0].written_at))
    out += _work_files(db, asset, objects)
    for a in asset.attachments:
        out.append(_node(f"attachment-{a.id}", "original", "attachment", a.name, objects(a.storage_key), size_bytes=a.size_bytes,
                         source=a.source, attachment_id=str(a.id), created_at=a.created_at))
    for v in asset.versions:
        out.append(_node(f"version-{v.number}", "original", "version", f"v{v.number} · {v.filename}", objects(v.storage_key),
                         size_bytes=v.size_bytes, created_at=v.created_at))
    return out


def _work_files(db: Session, asset: Asset, objects) -> list[dict]:
    from mam.workflows.bricks import ACTIONS
    rows = db.execute(select(WorkflowMediaJob, WorkflowStep.brick, Workflow.name)
                      .outerjoin(WorkflowStep, WorkflowStep.id == WorkflowMediaJob.step_id)
                      .outerjoin(WorkflowRun, WorkflowRun.id == WorkflowMediaJob.run_id)
                      .outerjoin(Workflow, Workflow.id == WorkflowRun.workflow_id)
                      .where(WorkflowMediaJob.asset_id == asset.id, WorkflowMediaJob.status == "done",
                             WorkflowMediaJob.cleaned.is_(False))
                      .order_by(WorkflowMediaJob.created_at.desc()).limit(MAX_WORK_JOBS)).all()
    out, seen = [], {asset.storage_key}
    for job, brick, workflow in reversed(rows):
        r = job.result or {}
        files = list(r["files"].values()) if isinstance(r.get("files"), dict) else []
        for f in [r.get("file"), *files]:
            key = f.get("key") if isinstance(f, dict) else None
            if not key or key in seen or not key.startswith("workflow/"):
                continue
            seen.add(key)
            label = ACTIONS[brick][0].label if brick in ACTIONS else None
            out.append(_node(f"work-{job.id}-{len(out)}", "original", "work", f.get("name") or os.path.basename(key), objects(key),
                             size_bytes=f.get("size"), source=" · ".join(x for x in (label, workflow) if x) or None,
                             created_at=job.finished_at))
    return out
