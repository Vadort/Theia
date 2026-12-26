"""Boutons « Archiver » et « Restaurer » de la fiche d'un média : un job d'une ou deux briques, avec les droits de la personne qui clique.

Un subclip ne rapatrie que son passage, dans un nouveau média ; l'original entier reste archivé."""
import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam.api.asset_routes import _asset_for
from mam.api.deps import audit_event, get_db, require_capability
from mam.auth import Principal
from mam.models import Asset, AssetStatus, Storage, Workflow, WorkflowRun, WorkflowStep
from mam.permissions import Right
from mam.storage_refs import shared_by_others
from mam.workflows import bricks, transfer
from mam.workflows.engine import create_run

router = APIRouter(tags=["assets"])
Allowed = Annotated[Principal, Depends(require_capability("assets.archive"))]
Db = Annotated[Session, Depends(get_db)]
NAMES = {"archive": "Archiver (fiche du média)", "restore": "Restaurer (fiche du média)", "restore_part": "Restaurer un extrait (fiche du subclip)"}
STATES = ("pending", "running")


class ArchiveTarget(BaseModel):
    id: str
    name: str
    kind: str = Field(description="s3, sftp, ftp… ou storage (stockage SMB/NFS : l'original y reste lisible)")


class ArchiveJob(BaseModel):
    id: uuid.UUID
    action: Literal["archive", "restore", "restore_part"]
    status: str
    detail: str | None
    progress: float | None
    error: str | None
    result_asset_id: uuid.UUID | None = Field(description="média créé avec l'extrait d'un subclip")
    created_at: datetime


class ArchiveView(BaseModel):
    action: Literal["archive", "restore", "restore_part"] | None = Field(description="action possible maintenant")
    reason: str | None = Field(description="pourquoi l'archivage n'est pas possible")
    targets: list[ArchiveTarget]
    keep_only: bool = Field(False, description="l'archive est en lecture seule : sa copie est toujours gardée")
    job: ArchiveJob | None = Field(description="dernier job lancé depuis la fiche")


class ArchiveIn(BaseModel):
    action: Literal["archive", "restore", "restore_part"]
    target: str | None = Field(None, max_length=64, description="archivage : identifiant de la destination")
    handles: float = Field(0, ge=0, le=60, description="subclip : marge avant et après, en secondes")
    keep_archive: bool = Field(True, description="restauration : garder la copie archivée")


def _targets(db: Session, principal: Principal) -> list[ArchiveTarget]:
    from mam.workflows.media_bricks import deposit_targets
    return [ArchiveTarget(id=t["id"], name=t["name"], kind=t["kind"]) for t in transfer.file_targets(db)] + [
        ArchiveTarget(id=str(s.id), name=s.name, kind="storage") for s in deposit_targets(db, principal) if not s.is_playout]


def _action(db: Session, asset: Asset) -> tuple[str | None, str | None]:
    if asset.subclip_id is not None:
        return ("restore_part", None) if asset.archive else (None, "l'original de ce subclip n'est pas archivé : rien à restaurer")
    if asset.archive:
        return "restore", None
    if asset.storage_id is not None:
        return None, "l'original est déjà sur un stockage SMB/NFS, il n'occupe pas le stockage de Theia"
    if asset.status != AssetStatus.INDEXED:
        return None, "l'indexation du média n'est pas terminée"
    if shared_by_others(db, asset):
        return None, "une copie virtuelle ou une version utilise le même fichier"
    return "archive", None


def _read_only(db: Session, asset: Asset) -> bool:
    if asset.archive["kind"] != "storage":
        return False
    storage = db.get(Storage, uuid.UUID(asset.archive["storage_id"]))
    return storage is None or bool(storage.read_only)


def _last(db: Session, asset: Asset) -> tuple[WorkflowRun, Workflow] | None:
    return db.execute(select(WorkflowRun, Workflow).join(Workflow, Workflow.id == WorkflowRun.workflow_id)
                      .where(WorkflowRun.asset_id == asset.id, Workflow.builtin.is_not(None)).order_by(WorkflowRun.created_at.desc(), WorkflowRun.started_at.desc().nulls_first()).limit(1)).tuples().first()


def _job(db: Session, asset: Asset) -> ArchiveJob | None:
    found = _last(db, asset)
    if found is None:
        return None
    run, wf = found
    steps = list(db.scalars(select(WorkflowStep).where(WorkflowStep.run_id == run.id).order_by(WorkflowStep.position, WorkflowStep.created_at)))
    now = next((s for s in reversed(steps) if s.finished_at is None), steps[-1] if steps else None)
    out = (now.output or {}) if now else {}
    made = next((s.output.get("new_asset_id") for s in reversed(steps) if s.brick == "asset.create" and s.status == "succeeded" and s.output), None)
    return ArchiveJob(id=run.id, action=wf.builtin, status=run.status, detail=out.get("detail") or out.get("message"), progress=out.get("progress"),
                      error=run.error, result_asset_id=made, created_at=run.created_at)


@router.get("/assets/{asset_id}/archive", response_model=ArchiveView)
def archive_view(asset_id: uuid.UUID, db: Db, principal: Allowed) -> ArchiveView:
    """Ce que la fiche peut proposer : archiver, restaurer, ou restaurer l'extrait d'un subclip ; et le dernier job."""
    asset = _asset_for(db, principal, asset_id, Right.READ)
    action, reason = _action(db, asset)
    return ArchiveView(action=action, reason=reason, targets=_targets(db, principal) if action == "archive" else [], job=_job(db, asset),
                       keep_only=action == "restore" and _read_only(db, asset))


def _builtin(db: Session, action: str) -> Workflow:
    """Workflow interne qui porte les jobs de ce bouton (absent des listes), créé au premier clic."""
    wf = db.scalar(select(Workflow).where(Workflow.builtin == action))
    if wf is None:
        try:
            with db.begin_nested():
                wf = Workflow(name=NAMES[action], builtin=action, enabled=True, trigger={"brick": "manual", "params": {}}, graph=_graph(action, {}, {}))
                db.add(wf)
        except IntegrityError:
            wf = db.scalar(select(Workflow).where(Workflow.builtin == action))
    return wf


def _graph(action: str, params: dict, create: dict) -> dict:
    """Le graphe exécuté. Extrait : les octets utiles, puis un nouveau média dans le dossier du subclip."""
    nodes = [{"id": "start", "brick": "manual", "params": {}, "x": 40, "y": 80}, {"id": "main", "brick": f"asset.{action}", "params": params, "x": 260, "y": 80}]
    edges = [{"from": "start", "port": "out", "to": "main"}]
    if action == "restore_part":
        nodes.append({"id": "new", "brick": "asset.create", "params": create, "x": 480, "y": 80})
        edges.append({"from": "main", "port": "out", "to": "new"})
    return {"nodes": nodes, "edges": edges}


@router.post("/assets/{asset_id}/archive", response_model=ArchiveView, status_code=status.HTTP_202_ACCEPTED)
def start_archive(asset_id: uuid.UUID, body: ArchiveIn, db: Db, principal: Allowed) -> ArchiveView:
    """Archive ou restaure un média. Archiver retire l'original du stockage de Theia une fois la copie vérifiée ; proxy, vignettes et
    métadonnées restent."""
    asset = _asset_for(db, principal, asset_id, Right.UPLOAD if body.action == "restore_part" else Right.EDIT)
    action, reason = _action(db, asset)
    if action != body.action:
        raise HTTPException(status.HTTP_409_CONFLICT, reason or "l'état du média a changé : rechargez la fiche")
    family = select(Asset.id).where(Asset.storage_key == asset.storage_key) if body.action != "restore_part" else select(Asset.id).where(Asset.id == asset.id)
    if db.scalar(select(WorkflowRun.id).join(Workflow, Workflow.id == WorkflowRun.workflow_id)
                 .where(or_(WorkflowRun.asset_id == asset.id, WorkflowRun.asset_id.in_(family)), WorkflowRun.status.in_(STATES), Workflow.builtin.is_not(None)).limit(1)):
        raise HTTPException(status.HTTP_409_CONFLICT, "un archivage ou une restauration de ce média est déjà en cours")
    params: dict = {}
    if body.action == "archive":
        target = next((t for t in _targets(db, principal) if t.id == body.target), None)
        if target is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "choisissez une destination")
        params = {"mode": "storage", "storage_id": target.id} if target.kind == "storage" else {"mode": "remote", "target_id": target.id}
    elif body.action == "restore":
        params = {"keep_archive": body.keep_archive}
    else:
        params = {"handles": body.handles, "filename": "{asset.title}"}
    graph = _graph(body.action, bricks.ACTIONS[f"asset.{body.action}"][1](db, principal, params),
                   bricks.ACTIONS["asset.create"][1](db, principal, {"source": "last", "target": "media", "title": "{asset.title} (extrait restauré)", "copy_fields": True})
                   if body.action == "restore_part" else {})
    run = create_run(db, _builtin(db, body.action), asset, f"manual:{uuid.uuid4()}", "manual", started_by=principal.user.id, graph=graph)
    db.commit()
    audit_event(db, f"asset_{body.action}_requested", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id), run_id=str(run.id))
    return archive_view(asset_id, db, principal)
