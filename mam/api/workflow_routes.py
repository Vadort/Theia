"""Workflows : automatismes construits avec des briques (un déclencheur, puis une chaîne d'actions).

- Catalogue des briques (`GET /workflows/bricks`) : déclencheurs, actions et leurs paramètres, lus par l'interface.
- Un workflow est validé à l'enregistrement avec les droits de la personne qui l'enregistre, qui en devient le
  propriétaire : ses actions s'exécutent avec ces droits, revérifiés à chaque étape (mam.workflows.engine).
- Exécutions : créées par le déclencheur (média prêt) ou à la main sur un média ; suivies étape par étape ; relance
  d'une exécution en échec, annulation d'une exécution en cours.
Droits : `workflows.view` pour voir, `workflows.manage` pour créer, modifier, lancer, relancer et annuler (session).
Les exécutions affichées sont limitées aux médias que l'on peut lire."""
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam.api.deps import audit_event, get_db, require_capability
from mam.auth import Principal
from mam.models import Asset, User, Workflow, WorkflowRun, WorkflowStep
from mam.permissions import Right, effective_rights, readable_folder_ids
from mam.workflows import bricks
from mam.workflows.engine import ACTIVE_RUN, cancel_run, create_run, retry_run

router = APIRouter(tags=["workflows"])
VIEW = require_capability("workflows.view")
MANAGE = require_capability("workflows.manage")
RUN_STATUSES = ("pending", "running", "succeeded", "failed", "cancelled")


class BrickUse(BaseModel):
    brick: str = Field(max_length=64, description="clé de la brique (catalogue : GET /workflows/bricks)")
    params: dict = Field(default_factory=dict, description="paramètres de la brique")


class WorkflowIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(None, max_length=2000)
    enabled: bool = True
    trigger: BrickUse
    steps: list[BrickUse] = Field(default_factory=list, max_length=bricks.MAX_STEPS)


class WorkflowPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = Field(None, max_length=2000)
    enabled: bool | None = None
    trigger: BrickUse | None = None
    steps: list[BrickUse] | None = Field(None, max_length=bricks.MAX_STEPS)


class WorkflowOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None
    enabled: bool
    trigger: dict
    steps: list[dict]
    version: int
    owner: str | None = Field(description="compte dont les droits s'appliquent aux actions")
    runs: dict[str, int] = Field(description="nombre d'exécutions par état")
    last_run_at: datetime | None
    created_at: datetime | None
    updated_at: datetime | None


class StepOut(BaseModel):
    position: int
    brick: str
    label: str
    params: dict
    status: str
    attempts: int
    output: dict | None
    error: str | None
    next_attempt_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None


class RunOut(BaseModel):
    id: uuid.UUID
    workflow_id: uuid.UUID
    workflow_name: str
    workflow_version: int
    asset_id: uuid.UUID | None
    asset_code: str | None
    asset_title: str | None
    triggered_by: str
    status: str
    current_step: int
    step_count: int
    current_label: str | None
    error: str | None
    created_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    steps: list[StepOut] | None = None


class RunListOut(BaseModel):
    items: list[RunOut]
    total: int
    counts: dict[str, int]


class RunIn(BaseModel):
    asset_id: uuid.UUID | None = Field(None, description="média sur lequel lancer le workflow")
    asset_code: str | None = Field(None, max_length=6, description="ou son ID court (6 caractères)")


class OptionsOut(BaseModel):
    storages: list[dict] = Field(description="stockages de playout utilisables par la brique « Send to »")


# --- Outils ---------------------------------------------------------------------------------------------------------

def _invalid(errors: dict[str, str]) -> HTTPException:
    detail = []
    for where, msg in errors.items():
        parts = where.split(".")
        if parts[0] == "trigger":
            loc = ["body", "trigger"] + (["params", *parts[1:]] if parts[1:] != ["brick"] else ["brick"])
        elif len(parts) >= 3:
            loc = ["body", "steps", int(parts[1])] + (["brick"] if parts[2] == "brick" else ["params", parts[2]])
        else:
            loc = ["body", *[int(p) if p.isdigit() else p for p in parts]]
        detail.append({"loc": loc, "msg": msg, "type": "value_error"})
    return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail)


def _get(db: Session, workflow_id: uuid.UUID) -> Workflow:
    wf = db.get(Workflow, workflow_id)
    if wf is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "workflow introuvable")
    return wf


def _out(db: Session, wf: Workflow) -> WorkflowOut:
    counts = {s: 0 for s in RUN_STATUSES}
    for st, n in db.execute(select(WorkflowRun.status, func.count()).where(WorkflowRun.workflow_id == wf.id)
                            .group_by(WorkflowRun.status)).all():
        counts[st] = n
    owner = db.get(User, wf.owner_id) if wf.owner_id else None
    last = db.scalar(select(func.max(WorkflowRun.created_at)).where(WorkflowRun.workflow_id == wf.id))
    return WorkflowOut(id=wf.id, name=wf.name, description=wf.description, enabled=wf.enabled, trigger=wf.trigger,
                       steps=wf.steps or [], version=wf.version, owner=(owner.username or owner.email) if owner else None,
                       runs=counts, last_run_at=last, created_at=wf.created_at, updated_at=wf.updated_at)


def _run_out(db: Session, run: WorkflowRun, wf: Workflow | None = None, with_steps: bool = False) -> RunOut:
    wf = wf or db.get(Workflow, run.workflow_id)
    asset = db.get(Asset, run.asset_id) if run.asset_id else None
    steps = list(db.scalars(select(WorkflowStep).where(WorkflowStep.run_id == run.id).order_by(WorkflowStep.position)))
    current = next((s for s in steps if s.position == run.current_step), None)
    label = lambda key: bricks.ACTIONS[key][0].label if key in bricks.ACTIONS else key  # noqa: E731
    return RunOut(
        id=run.id, workflow_id=run.workflow_id, workflow_name=wf.name if wf else "—", workflow_version=run.workflow_version,
        asset_id=run.asset_id, asset_code=asset.code if asset else None, asset_title=asset.title if asset else None,
        triggered_by=run.triggered_by, status=run.status, current_step=run.current_step, step_count=len(steps),
        current_label=label(current.brick) if current else None, error=run.error, created_at=run.created_at,
        started_at=run.started_at, finished_at=run.finished_at,
        steps=[StepOut(position=s.position, brick=s.brick, label=label(s.brick), params=s.params or {}, status=s.status,
                       attempts=s.attempts, output=s.output, error=s.error, next_attempt_at=s.next_attempt_at,
                       started_at=s.started_at, finished_at=s.finished_at) for s in steps] if with_steps else None)


def _visible_runs(db: Session, principal: Principal):
    q = select(WorkflowRun)
    if not principal.user.is_admin:                 # jamais une exécution sur un média non lisible
        readable = readable_folder_ids(db, principal)
        q = q.outerjoin(Asset, Asset.id == WorkflowRun.asset_id).where(
            (WorkflowRun.asset_id.is_(None)) | (Asset.folder_id.in_(readable)))
    return q


def _run_for(db: Session, principal: Principal, run_id: uuid.UUID) -> WorkflowRun:
    run = db.scalar(_visible_runs(db, principal).where(WorkflowRun.id == run_id))
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "exécution introuvable")
    return run


def _actor(principal: Principal) -> dict:
    return {"user_id": str(principal.user.id)}


# --- Catalogue ------------------------------------------------------------------------------------------------------

@router.get("/workflows/bricks")
def list_bricks(principal: Annotated[Principal, Depends(VIEW)]) -> dict:
    """Catalogue des briques : déclencheurs et actions, avec leurs paramètres (formulaires de l'interface)."""
    return {"bricks": bricks.catalog(), "max_steps": bricks.MAX_STEPS}


@router.get("/workflows/options", response_model=OptionsOut)
def workflow_options(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(MANAGE)]) -> OptionsOut:
    """Choix proposés dans les paramètres des briques : stockages de playout autorisés pour « Send to »."""
    from mam.api.send_routes import _targets
    return OptionsOut(storages=[{"id": str(s.id), "name": s.name} for s in _targets(db, principal)])


# --- Workflows ------------------------------------------------------------------------------------------------------

@router.get("/workflows", response_model=list[WorkflowOut])
def list_workflows(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(VIEW)]) -> list[WorkflowOut]:
    """Workflows, par nom : déclencheur, briques, propriétaire, exécutions par état."""
    return [_out(db, wf) for wf in db.scalars(select(Workflow).order_by(func.lower(Workflow.name)))]


@router.post("/workflows", response_model=WorkflowOut, status_code=status.HTTP_201_CREATED,
             responses={409: {"description": "nom déjà pris"}, 422: {"description": "brique ou paramètre refusé"}})
def create_workflow(body: WorkflowIn, db: Annotated[Session, Depends(get_db)],
                    principal: Annotated[Principal, Depends(MANAGE)]) -> WorkflowOut:
    """Crée un workflow : briques validées avec vos droits ; vous en devenez le propriétaire."""
    trigger, steps, errors = bricks.validate_workflow(db, principal, body.trigger.model_dump(), [s.model_dump() for s in body.steps])
    if errors:
        raise _invalid(errors)
    wf = Workflow(name=" ".join(body.name.split()), description=(body.description or "").strip() or None, enabled=body.enabled,
                  trigger=trigger, steps=steps, owner_id=principal.user.id)
    db.add(wf)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "un workflow porte déjà ce nom") from None
    db.refresh(wf)
    audit_event(db, "workflow_created", target_type="workflow", target_id=str(wf.id), workflow_name=wf.name, **_actor(principal))
    return _out(db, wf)


@router.get("/workflows/{workflow_id}", response_model=WorkflowOut)
def get_workflow(workflow_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                 principal: Annotated[Principal, Depends(VIEW)]) -> WorkflowOut:
    """Un workflow."""
    return _out(db, _get(db, workflow_id))


@router.patch("/workflows/{workflow_id}", response_model=WorkflowOut,
              responses={409: {"description": "nom déjà pris"}, 422: {"description": "brique ou paramètre refusé"}})
def update_workflow(workflow_id: uuid.UUID, body: WorkflowPatch, db: Annotated[Session, Depends(get_db)],
                    principal: Annotated[Principal, Depends(MANAGE)]) -> WorkflowOut:
    """Modifie un workflow. Changer le déclencheur ou les briques les revalide avec vos droits (vous devenez le
    propriétaire) ; les exécutions en cours gardent leur version. Activer ou désactiver ne change pas le propriétaire."""
    wf = _get(db, workflow_id)
    if body.trigger is not None or body.steps is not None:
        trigger, steps, errors = bricks.validate_workflow(
            db, principal, body.trigger.model_dump() if body.trigger else wf.trigger,
            [s.model_dump() for s in body.steps] if body.steps is not None else wf.steps)
        if errors:
            raise _invalid(errors)
        wf.trigger, wf.steps, wf.owner_id, wf.version = trigger, steps, principal.user.id, wf.version + 1
    if body.name is not None:
        wf.name = " ".join(body.name.split())
    if "description" in body.model_fields_set:
        wf.description = (body.description or "").strip() or None
    if body.enabled is not None:
        wf.enabled = body.enabled
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "un workflow porte déjà ce nom") from None
    db.refresh(wf)
    audit_event(db, "workflow_updated", target_type="workflow", target_id=str(wf.id), workflow_name=wf.name, enabled=wf.enabled,
                version=wf.version, **_actor(principal))
    return _out(db, wf)


@router.delete("/workflows/{workflow_id}", status_code=status.HTTP_204_NO_CONTENT,
               responses={409: {"description": "exécutions en cours : les annuler ou attendre leur fin"}})
def delete_workflow(workflow_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                    principal: Annotated[Principal, Depends(MANAGE)]) -> Response:
    """Supprime un workflow et son historique d'exécutions (refusé tant qu'une exécution est en cours)."""
    wf = _get(db, workflow_id)
    active = db.scalar(select(func.count()).select_from(WorkflowRun).where(WorkflowRun.workflow_id == wf.id,
                                                                            WorkflowRun.status.in_(ACTIVE_RUN)))
    if active:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{active} exécution(s) en cours : annulez-les ou attendez leur fin")
    runs = select(WorkflowRun.id).where(WorkflowRun.workflow_id == wf.id)
    db.query(WorkflowStep).filter(WorkflowStep.run_id.in_(runs)).delete(synchronize_session=False)
    db.query(WorkflowRun).filter(WorkflowRun.workflow_id == wf.id).delete(synchronize_session=False)
    name = wf.name
    db.delete(wf)
    db.commit()
    audit_event(db, "workflow_deleted", target_type="workflow", target_id=str(workflow_id), workflow_name=name, **_actor(principal))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/workflows/{workflow_id}/runs", response_model=RunOut, status_code=status.HTTP_201_CREATED)
def start_run(workflow_id: uuid.UUID, body: RunIn, db: Annotated[Session, Depends(get_db)],
              principal: Annotated[Principal, Depends(MANAGE)]) -> RunOut:
    """Lance le workflow maintenant sur un média (par son UUID ou son ID court) ; droit de lecture du média requis."""
    wf = _get(db, workflow_id)
    if not wf.steps:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "ce workflow n'a aucune brique d'action")
    asset = None
    if body.asset_id is not None:
        asset = db.get(Asset, body.asset_id)
    elif body.asset_code:
        asset = db.scalar(select(Asset).where(Asset.code == body.asset_code.strip().upper()))
    needs_asset = any(bricks.ACTIONS[s["brick"]][0].needs_asset for s in wf.steps if s["brick"] in bricks.ACTIONS)
    if body.asset_id is not None or body.asset_code:
        rights = effective_rights(db, principal, asset.folder) if asset and asset.folder else frozenset()
        if Right.READ not in rights and not principal.user.is_admin:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "média introuvable")
        if asset is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "média introuvable")
    elif needs_asset:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "choisissez le média sur lequel lancer le workflow")
    run = create_run(db, wf, asset, f"manual:{uuid.uuid4()}", "manual", started_by=principal.user.id)
    db.commit()
    audit_event(db, "workflow_run_started", target_type="workflow", target_id=str(wf.id), run_id=str(run.id),
                asset_id=str(asset.id) if asset else None, **_actor(principal))
    return _run_out(db, run, wf, with_steps=True)


# --- Exécutions -----------------------------------------------------------------------------------------------------

@router.get("/workflow-runs", response_model=RunListOut)
def list_runs(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(VIEW)],
              workflow_id: uuid.UUID | None = None,
              status_filter: Annotated[str | None, Query(alias="status", description="pending | running | succeeded | failed | cancelled")] = None,
              limit: Annotated[int, Query(ge=1, le=200)] = 50, offset: Annotated[int, Query(ge=0)] = 0) -> RunListOut:
    """Exécutions, les plus récentes d'abord (médias lisibles seulement) : état, étape en cours, erreur."""
    base = _visible_runs(db, principal)
    if workflow_id is not None:
        base = base.where(WorkflowRun.workflow_id == workflow_id)
    counts = {s: 0 for s in RUN_STATUSES}
    for st, n in db.execute(base.with_only_columns(WorkflowRun.status, func.count()).group_by(WorkflowRun.status)).all():
        counts[st] = n
    if status_filter:
        if status_filter not in RUN_STATUSES:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "état inconnu")
        base = base.where(WorkflowRun.status == status_filter)
    total = db.scalar(select(func.count()).select_from(base.subquery()))
    runs = db.scalars(base.order_by(WorkflowRun.created_at.desc(), WorkflowRun.id).limit(limit).offset(offset)).all()
    names = {w.id: w for w in db.scalars(select(Workflow).where(Workflow.id.in_({r.workflow_id for r in runs})))}
    return RunListOut(items=[_run_out(db, r, names.get(r.workflow_id)) for r in runs], total=total or 0, counts=counts)


@router.get("/workflow-runs/{run_id}", response_model=RunOut)
def get_run(run_id: uuid.UUID, db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(VIEW)]) -> RunOut:
    """Une exécution et ses étapes : état, essais, résultat, erreur."""
    return _run_out(db, _run_for(db, principal, run_id), with_steps=True)


@router.post("/workflow-runs/{run_id}/retry", response_model=RunOut, responses={409: {"description": "exécution non en échec"}})
def retry(run_id: uuid.UUID, db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(MANAGE)]) -> RunOut:
    """Relance une exécution en échec à partir de l'étape en échec (les étapes réussies ne sont pas refaites)."""
    run = _run_for(db, principal, run_id)
    if run.status != "failed":
        raise HTTPException(status.HTTP_409_CONFLICT, "seule une exécution en échec peut être relancée")
    try:
        retry_run(db, run)
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    db.commit()
    audit_event(db, "workflow_run_retried", target_type="workflow", target_id=str(run.workflow_id), run_id=str(run.id), **_actor(principal))
    return _run_out(db, run, with_steps=True)


@router.post("/workflow-runs/{run_id}/cancel", response_model=RunOut, responses={409: {"description": "exécution déjà terminée"}})
def cancel(run_id: uuid.UUID, db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(MANAGE)]) -> RunOut:
    """Annule une exécution en attente ou en cours : les étapes restantes ne seront pas exécutées."""
    run = _run_for(db, principal, run_id)
    if run.status not in ACTIVE_RUN:
        raise HTTPException(status.HTTP_409_CONFLICT, "cette exécution est déjà terminée")
    cancel_run(db, run)
    db.commit()
    audit_event(db, "workflow_run_cancelled", target_type="workflow", target_id=str(run.workflow_id), run_id=str(run.id), **_actor(principal))
    return _run_out(db, run, with_steps=True)
