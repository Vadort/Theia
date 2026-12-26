"""Essai d'un script de workflow avant de l'enregistrer (éditeur de la brique « Script ») : administrateurs seulement.

Le script tourne comme en production (même conteneur jetable, même accès réseau, même durée limitée), confié au service transcoder par un travail
« script_test » sans exécution de workflow. Son résultat est montré, jamais appliqué : aucune métadonnée n'est écrite. Ses appels réseau sont réels."""
import json
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from mam.api.deps import audit_event, get_db, require_capability
from mam.auth import Principal, utcnow
from mam.models import Asset, Folder, Workflow, WorkflowMediaJob, WorkflowRun
from mam.permissions import Right, effective_rights
from mam.workflows import bricks, integrations

router = APIRouter(tags=["workflows"])
MANAGE = require_capability("workflows.manage")
KIND = "script_test"


class ScriptTestIn(BaseModel):
    code: str = Field(max_length=integrations.MAX_SCRIPT)
    timeout: int = Field(60, ge=1, le=integrations.MAX_SCRIPT_SECONDS)
    network: str = Field("none", max_length=16, description="none | hosts | free")
    file: str = Field("none", max_length=16, description="none | original | proxy | last (dans un essai : l'original)")
    asset_code: str | None = Field(None, max_length=6, description="ID court du média donné au script ; vide : sans média")
    workflow_id: uuid.UUID | None = Field(None, description="context['steps'] : sorties du dernier job de ce workflow")


class ScriptTestOut(BaseModel):
    id: uuid.UUID
    status: str = Field(description="pending | processing | done | failed | cancelled")
    detail: str | None = None
    ok: bool | None = Field(None, description="le script est allé à son terme sans erreur")
    error: str | None = None
    message: str | None = None
    fields: dict | None = Field(None, description="métadonnées que le script écrirait (rien n'est écrit)")
    fields_error: str | None = Field(None, description="raison pour laquelle ces métadonnées seraient refusées")
    data: object | None = None
    log: str | None = None
    calls: list | None = Field(None, description="connexions réseau faites pendant l'essai")
    seconds: float | None = None


def _asset(db: Session, principal: Principal, code: str | None) -> Asset | None:
    if not (code or "").strip():
        return None
    asset = db.scalar(select(Asset).where(Asset.code == code.strip().upper()))
    folder = db.get(Folder, asset.folder_id) if asset is not None and asset.folder_id else None
    if asset is None or (folder is None and not principal.user.is_admin) or (folder and Right.READ not in effective_rights(db, principal, folder)):
        raise _invalid("asset_code", "aucun média lisible avec cet ID")
    return asset


def _invalid(field: str, message: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, [{"loc": ["body", field], "msg": message, "type": "value_error"}])


def _own(db: Session, principal: Principal, test_id: uuid.UUID) -> WorkflowMediaJob:
    job = db.get(WorkflowMediaJob, test_id)
    if job is None or job.kind != KIND or (job.params or {}).get("user_id") != str(principal.user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "essai introuvable")
    return job


@router.post("/workflows/script-tests", response_model=ScriptTestOut, status_code=status.HTTP_201_CREATED)
def start_script_test(body: ScriptTestIn, db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(MANAGE)]) -> ScriptTestOut:
    """Lance un essai ; suivi par `GET /workflows/script-tests/{id}`."""
    if not principal.user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "brique « Script » réservée aux comptes administrateurs")
    from mam.workflows.media_bricks import source_file
    try:
        clean = integrations._validate_script(db, principal, body.model_dump(include={"code", "timeout", "network", "file"}))
    except bricks.BrickInvalid as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            [{"loc": ["body", k], "msg": v, "type": "value_error"} for k, v in exc.errors.items()]) from None
    asset = _asset(db, principal, body.asset_code)
    wf = db.get(Workflow, body.workflow_id) if body.workflow_id else None
    last = None
    if wf is not None:                                     # même média d'abord, puis le plus récent
        query = select(WorkflowRun.id).where(WorkflowRun.workflow_id == wf.id).order_by(WorkflowRun.created_at.desc()).limit(1)
        last = (db.scalar(query.where(WorkflowRun.asset_id == asset.id)) if asset else None) or db.scalar(query)
    ctx = bricks.StepContext(db=db, principal=principal, asset=asset, params=clean, workflow_name=wf.name if wf else "", run_id=str(last or ""))
    params = {"code": clean["code"], "timeout": clean["timeout"], "network": clean["network"], "context": integrations.script_context(ctx),
              "user_id": str(principal.user.id)}
    if clean["file"] != "none":
        if asset is None:
            raise _invalid("asset_code", "choisissez un média : le script demande un fichier")
        try:
            src = source_file(ctx, "proxy" if clean["file"] == "proxy" else "original")
        except bricks.BrickError as exc:
            raise _invalid("asset_code", str(exc)) from None
        except bricks.Postpone:
            raise _invalid("asset_code", "le proxy de ce média n'est pas prêt") from None
        params.update(source_key=src["key"], source_ext=src.get("ext") or "bin")
    db.execute(update(WorkflowMediaJob).where(WorkflowMediaJob.kind == KIND, WorkflowMediaJob.status == "pending",
                                              WorkflowMediaJob.params["user_id"].as_string() == str(principal.user.id))
               .values(status="cancelled", finished_at=utcnow()).execution_options(synchronize_session=False))   # un seul essai à la fois par personne
    job = WorkflowMediaJob(kind=KIND, params=params, status="pending", detail="en attente du service transcoder", asset_id=asset.id if asset else None)
    db.add(job)
    db.commit()
    audit_event(db, "workflow_script_tested", user_id=str(principal.user.id), target_type="workflow", target_id=str(wf.id) if wf else None,
                asset_id=str(asset.id) if asset else None, network=clean["network"])
    return _out(db, principal, job)


@router.get("/workflows/script-tests/{test_id}", response_model=ScriptTestOut)
def get_script_test(test_id: uuid.UUID, db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(MANAGE)]) -> ScriptTestOut:
    """État et résultat d'un essai lancé par soi."""
    return _out(db, principal, _own(db, principal, test_id))


@router.delete("/workflows/script-tests/{test_id}", status_code=status.HTTP_204_NO_CONTENT)
def cancel_script_test(test_id: uuid.UUID, db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(MANAGE)]) -> Response:
    """Arrête un essai (fenêtre fermée, bouton « Arrêter ») ; sans effet s'il est terminé."""
    job = _own(db, principal, test_id)
    db.execute(update(WorkflowMediaJob).where(WorkflowMediaJob.id == job.id, WorkflowMediaJob.status.in_(("pending", "processing")))
               .values(status="cancelled", finished_at=utcnow(), detail="essai arrêté"))
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _out(db: Session, principal: Principal, job: WorkflowMediaJob) -> ScriptTestOut:
    r = job.result or {}
    out = ScriptTestOut(id=job.id, status=job.status, detail=job.detail, error=job.error)
    if job.started_at and job.finished_at:
        out.seconds = round((job.finished_at - job.started_at).total_seconds(), 1)
    if job.status != "done":
        return out
    result = r.get("result") or {}
    out.ok, out.error, out.log, out.calls = bool(r.get("ok")), r.get("error") or job.error, r.get("log") or None, r.get("calls")
    if result.get("message"):
        out.message = str(result["message"])[:500]
    if (data := result.get("data")) is not None:
        small = len(json.dumps(data, default=str)) <= integrations.MAX_JSON_KEEP
        out.data = data if small else "trop volumineux : ne serait pas gardé (16 Ko au plus)"
    if fields := result.get("fields"):
        if not isinstance(fields, dict):
            out.ok, out.error = False, "result['fields'] doit être un dictionnaire {champ: valeur}"
            return out
        out.fields = fields
        try:
            bricks.ACTIONS["metadata.set"][1](db, principal, {"fields": fields})
        except bricks.BrickInvalid as exc:
            out.fields_error = "; ".join(f"{k} : {v}" for k, v in exc.errors.items())
    return out
