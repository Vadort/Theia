"""Workflows : automatismes construits avec des briques posées sur un canevas et reliées (graphe).

- Catalogue des briques (`GET /workflows/bricks`) : déclencheurs, actions, leurs sorties et leurs paramètres.
- Un workflow est validé à l'enregistrement avec les droits de la personne qui l'enregistre, qui en devient le
  propriétaire : ses actions s'exécutent avec ces droits, revérifiés à chaque étape (mam.workflows.engine).
- Exécutions (« jobs ») : créées par le déclencheur (média prêt) ou à la main sur un média ; suivies brique par
  brique (en attente, en action, en pause, terminée, en échec, abandonnée) avec le nombre d'étapes restant ; vue en
  direct d'un canevas (`GET /workflows/{id}/live`) : jobs présents sur chaque brique et passages récents d'une
  brique à l'autre. Relance d'une exécution en échec, annulation d'une exécution en cours.
- Validation par une personne : jobs en pause sur une brique « Validation » (`GET /workflow-approvals`), décision
  (`POST /workflow-runs/{id}/steps/{step}/decision`) : le job repart par la sortie « validé » ou « refusé ».
Droits : `workflows.view` pour voir, `workflows.manage` pour créer, modifier, lancer, relancer et annuler, `workflows.run` pour seulement lancer,
`workflows.approve` pour valider ou refuser (session).
Les exécutions affichées sont limitées aux médias que l'on peut lire."""
import json
import os
import re
import uuid
from urllib.parse import quote
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi.concurrency import run_in_threadpool
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer, load_only
from sqlalchemy.orm.attributes import set_committed_value

from mam.api.deps import audit_event, get_db, get_session_principal, require_any_capability, require_capability
from mam.auth import Principal
from mam.models import Asset, User, Workflow, WorkflowMediaJob, WorkflowRun, WorkflowStep
from mam.permissions import Right, effective_rights, in_folders, readable_folder_ids
from mam.priority import LEVELS, Priority, PriorityIn, name_of
from mam.projects import not_sendable
from mam.workflows import bricks, loops
from mam.workflows.flow import ERROR_LABEL, ERROR_PORT
from mam.workflows.engine import ACTIVE_RUN, ACTIVE_STEP, cancel_run, create_run, retry_run, set_priority

router = APIRouter(tags=["workflows"])
VIEW = require_capability("workflows.view")
MANAGE = require_capability("workflows.manage")
RUN = require_any_capability("workflows.run", "workflows.manage")
LIST = require_any_capability("workflows.view", "workflows.run")       # lancer depuis un média : choisir dans la liste
RUN_STATUSES = ("pending", "running", "succeeded", "failed", "cancelled")
LIVE_MOVES_SECONDS = 20


class GraphIn(BaseModel):
    nodes: list[dict] = Field(default_factory=list, max_length=bricks.MAX_NODES,
                              description="briques : {id, brick, params, x, y} (catalogue : GET /workflows/bricks)")
    edges: list[dict] = Field(default_factory=list, max_length=4 * bricks.MAX_NODES,
                              description="liens : {from, port, to} (port : sortie de la brique de départ, « out » par défaut)")


class WorkflowIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(None, max_length=2000)
    enabled: bool = True
    graph: GraphIn


class WorkflowPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = Field(None, max_length=2000)
    enabled: bool | None = None
    graph: GraphIn | None = None


class WorkflowOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None
    enabled: bool
    graph: dict
    trigger: dict
    version: int
    owner: str | None = Field(description="compte dont les droits s'appliquent aux actions")
    runs: dict[str, int] = Field(description="nombre d'exécutions par état")
    active_jobs: int = Field(description="jobs en cours (en attente, en action ou en pause)")
    last_run_at: datetime | None
    created_at: datetime | None
    updated_at: datetime | None
    webhook_url: str | None = Field(None, description="déclencheur Webhook : adresse secrète à appeler (gestionnaires "
                                                       "des workflows seulement)")


class StepOut(BaseModel):
    id: uuid.UUID
    node_id: str
    from_node_id: str | None
    brick: str
    label: str
    params: dict
    status: str
    attempts: int
    worker: str | None = Field(None, description="nœud qui fait, ou a fait, le travail média de l'étape ; après un échec, celui du dernier essai")
    output: dict | None
    exit: dict | None = Field(None, description="sortie empruntée si la brique en a plusieurs : `key`, `label` ; null : sortie unique ou sans nom")
    error: str | None
    next_attempt_at: datetime | None
    created_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None


class RunOut(BaseModel):
    id: uuid.UUID
    workflow_id: uuid.UUID
    workflow_name: str
    builtin: bool = Field(False, description="job d'un bouton de Theia (Archiver, Restaurer) : pas de workflow à ouvrir")
    workflow_version: int
    asset_id: uuid.UUID | None
    asset_code: str | None
    asset_title: str | None
    triggered_by: str
    subclip_id: uuid.UUID | None = None
    subclip_title: str | None = None
    clip_in: float | None = Field(None, description="exécution sur un subclip : point d'entrée (s)")
    clip_out: float | None = None
    status: str
    state: str = Field(description="état affiché : waiting | running | on_hold | succeeded | failed | cancelled")
    priority: Priority | None = Field(None, description="priorité : urgent | high | medium | null (aucune)")
    steps_done: int
    steps_left: int = Field(description="briques restant au plus jusqu'à la fin (0 : terminée)")
    current: list[str] = Field(description="briques où se trouve le job")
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
    subclip_id: uuid.UUID | None = Field(None, description="ou un subclip : le workflow traite seulement ce segment du média parent")


class OptionsOut(BaseModel):
    storages: list[dict] = Field(description="stockages de playout utilisables par la brique « Send to »")
    saved_searches: list[dict] = Field(default_factory=list, description="recherches enregistrées utilisables comme déclencheur")
    naming: list[dict] = Field(default_factory=list, description="conventions de nommage (Paramètres)")
    deposit_storages: list[dict] = Field(default_factory=list,
                                         description="stockages SMB/NFS en écriture utilisables par « Déposer sur un stockage »")
    copy_storages: list[dict] = Field(default_factory=list,
                                      description="stockages SMB/NFS en lecture et écriture utilisables par « Copie physique »")
    api_endpoints: list[dict] = Field(default_factory=list, description="hôtes d'API autorisés (sans secret) pour « Appel d'API »")
    delivery_targets: list[dict] = Field(default_factory=list, description="destinations distantes (sans secret) pour "
                                                                           "« Livrer » et « Archiver »")
    constants: list[dict] = Field(default_factory=list, description="variables globales {const.<nom>} (Paramètres → Variables)")
    logos: list[dict] = Field(default_factory=list, description="logos de la brique « Incrustation » (Paramètres → Logos)")
    notify_channels: list[dict] = Field(default_factory=list, description="canaux de notification (sans secret)")
    watch_storages: list[dict] = Field(default_factory=list, description="stockages surveillables (« Attendre un événement »)")
    workflows: list[dict] = Field(default_factory=list, description="workflows appelables (« Sous-workflow », « Pour chaque »)")
    is_admin: bool = Field(False, description="le compte peut utiliser la brique « Script » (administrateur)")


class ApprovalOut(BaseModel):
    run_id: uuid.UUID
    step_id: uuid.UUID
    workflow_id: uuid.UUID
    workflow_name: str
    asset_id: uuid.UUID | None
    asset_code: str | None
    asset_title: str | None
    message: str
    since: str | None
    timeout_at: datetime | None = Field(None, description="fin du délai (sortie « délai dépassé »), si un délai est fixé")


class DecisionIn(BaseModel):
    decision: str = Field(pattern="^(approved|rejected)$", description="approved (valider) ou rejected (refuser)")
    comment: str | None = Field(None, max_length=500)


LIVE_JOBS_PER_NODE = 50


class LiveOut(BaseModel):
    nodes: dict[str, dict[str, int]] = Field(description="par brique : jobs ready / running / on_hold / failed")
    moves: list[dict] = Field(description=f"passages d'une brique à l'autre des {LIVE_MOVES_SECONDS} dernières secondes")
    active_jobs: int
    jobs: dict[str, list[dict]] = Field(default_factory=dict,
                                        description=f"par brique : jobs présents ({LIVE_JOBS_PER_NODE} au plus), avec leur média")


class NodePassageOut(BaseModel):
    run_id: uuid.UUID
    asset_id: uuid.UUID | None
    asset_code: str | None
    asset_title: str | None
    status: str = Field(description="issue du passage : succeeded | failed | cancelled ; déclencheur : état du job lancé (aussi pending, running)")
    exit: dict | None = Field(None, description="sortie empruntée si la brique en a plusieurs : `key`, `label` ; null : sortie unique ou sans nom")
    arrived_at: datetime | None
    finished_at: datetime | None
    seconds: float | None = Field(description="temps passé dans la brique, attente comprise (null : déclencheur)")
    previous: dict | None = Field(None, description="brique précédente du job : `label`, `seconds`")


class NodeHistoryOut(BaseModel):
    total: int = Field(description="passages terminés sur cette brique (jobs conservés, médias lisibles)")
    items: list[NodePassageOut] = Field(description="les plus récents d'abord")


# --- Outils ---------------------------------------------------------------------------------------------------------

def _invalid(errors: dict[str, str]) -> HTTPException:
    detail = []
    for where, msg in errors.items():
        parts = [int(p) if p.isdigit() else p for p in where.split(".")]
        detail.append({"loc": ["body", "graph", *parts], "msg": msg, "type": "value_error"})
    return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail)


def _get(db: Session, workflow_id: uuid.UUID) -> Workflow:
    wf = db.get(Workflow, workflow_id)
    if wf is None or wf.builtin:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "workflow introuvable")
    return wf


SECRET_MASK = "••••••••"


def _masked(params: dict | None, brick: str | None) -> dict:
    """Paramètres d'un déclencheur Webhook : secret de signature jamais renvoyé (masqué s'il est renseigné)."""
    params = dict(params or {})
    if brick == "webhook.receive" and params.get("secret"):
        params["secret"] = SECRET_MASK
    return params


def _masked_graph(graph: dict) -> dict:
    nodes = [{**n, "params": _masked(n.get("params"), n.get("brick"))} for n in (graph or {}).get("nodes") or []]
    return {**(graph or {}), "nodes": nodes}


def _unmask(graph: GraphIn, wf: Workflow | None) -> None:
    """Secret masqué renvoyé tel quel par l'éditeur : le secret enregistré est gardé (vide pour un nouveau workflow)."""
    old = ((wf.trigger or {}).get("params") or {}).get("secret", "") if wf is not None \
        and (wf.trigger or {}).get("brick") == "webhook.receive" else ""
    for n in graph.nodes:
        if n.get("brick") == "webhook.receive" and (n.get("params") or {}).get("secret") == SECRET_MASK:
            n["params"]["secret"] = old


def _out(db: Session, wf: Workflow, manage: bool = False) -> WorkflowOut:
    counts = {s: 0 for s in RUN_STATUSES}
    for st, n in db.execute(select(WorkflowRun.status, func.count()).where(WorkflowRun.workflow_id == wf.id)
                            .group_by(WorkflowRun.status)).all():
        counts[st] = n
    owner = db.get(User, wf.owner_id) if wf.owner_id else None
    last = db.scalar(select(func.max(WorkflowRun.created_at)).where(WorkflowRun.workflow_id == wf.id))
    from mam.workflows.triggers import webhook_url
    trigger = {**(wf.trigger or {}), "params": _masked((wf.trigger or {}).get("params"), (wf.trigger or {}).get("brick"))}
    return WorkflowOut(id=wf.id, name=wf.name, description=wf.description, enabled=wf.enabled, graph=_masked_graph(wf.graph),
                       trigger=trigger, version=wf.version, owner=(owner.username or owner.email) if owner else None,
                       runs=counts, active_jobs=counts["pending"] + counts["running"], last_run_at=last,
                       created_at=wf.created_at, updated_at=wf.updated_at, webhook_url=webhook_url(wf) if manage else None)


def _manager(db: Session, principal: Principal) -> bool:
    from mam.api.deps import has_capability
    return has_capability(db, principal, "workflows.manage")


def _label(key: str) -> str:
    b = bricks.brick_of(key)
    return b.label if b else key


def _run_out(db: Session, run: WorkflowRun, wf: Workflow | None = None, with_steps: bool = False,
             manage: bool = False, progress: tuple[list[WorkflowStep], set[str], int] | None = None) -> RunOut:
    """`progress` : avancement déjà lu (liste d'exécutions, _progress_of), sinon les étapes sont lues ici."""
    wf = wf or db.get(Workflow, run.workflow_id)
    asset = db.get(Asset, run.asset_id) if run.asset_id else None
    steps = []
    if progress is None:
        steps = list(db.scalars(select(WorkflowStep).where(WorkflowStep.run_id == run.id).order_by(WorkflowStep.position)))
        succeeded = [s.node_id for s in steps if s.status == "succeeded"]
        progress = [s for s in steps if s.status in ACTIVE_STEP], set(succeeded), len(succeeded)
    active, done, steps_done = progress
    if run.status in ACTIVE_RUN:
        kinds = {"ready" if s.status == "running" and (s.output or {}).get("waiting") else s.status for s in active}
        state = "running" if "running" in kinds else "waiting" if "ready" in kinds or not kinds else "on_hold"   # jonction : suit ses branches
        left = max((bricks.steps_to_end(run.graph, s.node_id, done) for s in active), default=0)
    else:
        state, left = run.status, 0
    return RunOut(
        id=run.id, workflow_id=run.workflow_id, workflow_name=wf.name if wf else "—", builtin=bool(wf and wf.builtin), workflow_version=run.workflow_version,
        asset_id=run.asset_id, asset_code=asset.code if asset else None, asset_title=asset.title if asset else None,
        triggered_by=run.triggered_by, subclip_id=run.subclip_id, subclip_title=run.subclip_title, clip_in=run.clip_in,
        clip_out=run.clip_out, status=run.status, state=state, priority=name_of(run.priority),
        steps_done=steps_done, steps_left=left,
        current=[_label(s.brick) for s in active], error=run.error, created_at=run.created_at,
        started_at=run.started_at, finished_at=run.finished_at,
        steps=_steps_out(db, run, steps, manage) if with_steps else None)


def _steps_out(db: Session, run: WorkflowRun, steps: list[WorkflowStep], manage: bool) -> list[StepOut]:
    """Étapes avec leur worker : dernier travail média de l'étape, ou celui qu'elle partage (analyses regroupées)."""
    jobs = db.execute(select(WorkflowMediaJob.id, WorkflowMediaJob.step_id, WorkflowMediaJob.node)
                      .where(WorkflowMediaJob.run_id == run.id, WorkflowMediaJob.node.is_not(None)).order_by(WorkflowMediaJob.created_at)).all()
    by_step, by_id = {step_id: node for _, step_id, node in jobs}, {str(jid): node for jid, _, node in jobs}
    out = [_step_out(s, manage) for s in steps]
    for s in out:
        s.worker = by_id.get(str((s.output or {}).get("media_job"))) or by_step.get(s.id)
    return out


def _progress_of(db: Session, runs: list[WorkflowRun]) -> dict[uuid.UUID, tuple[list[WorkflowStep], set[str], int]]:
    """Avancement de plusieurs exécutions : (étapes actives, briques faites, nombre d'étapes faites). Requêtes en nombre fixe, étapes finies
    seulement comptées par la base ; graphe et briques faites lus pour les seules exécutions en cours (le reste à faire en dépend)."""
    ids, running = [r.id for r in runs], [r.id for r in runs if r.status in ACTIVE_RUN]
    if not ids:
        return {}
    done = WorkflowStep.status == "succeeded"
    counts = dict(db.execute(select(WorkflowStep.run_id, func.count()).where(done, WorkflowStep.run_id.in_(ids)).group_by(WorkflowStep.run_id)).all())
    active: dict[uuid.UUID, list[WorkflowStep]] = {i: [] for i in ids}
    for s in db.scalars(select(WorkflowStep).where(WorkflowStep.status.in_(ACTIVE_STEP), WorkflowStep.run_id.in_(ids)).order_by(WorkflowStep.position)):
        active[s.run_id].append(s)
    nodes: dict[uuid.UUID, set[str]] = {i: set() for i in ids}
    if running:
        for run_id, node in db.execute(select(WorkflowStep.run_id, WorkflowStep.node_id).where(done, WorkflowStep.run_id.in_(running))):
            nodes[run_id].add(node)
        graphs = dict(db.execute(select(WorkflowRun.id, WorkflowRun.graph).where(WorkflowRun.id.in_(running))).all())
        for r in runs:
            if r.id in graphs:
                set_committed_value(r, "graph", graphs[r.id])
    return {i: (active[i], nodes[i], counts.get(i, 0)) for i in ids}


def _step_out(s: WorkflowStep, manage: bool = False) -> StepOut:
    """`manage` : faux, l'adresse de rappel de « Attendre un événement » est retirée (qui l'a peut faire avancer le job)."""
    output = s.output if manage or not s.output else {k: v for k, v in s.output.items() if k != "hook"}
    return StepOut(id=s.id, node_id=s.node_id, from_node_id=s.from_node_id, brick=s.brick, label=_label(s.brick),
                   params=s.params or {}, status=s.status, attempts=s.attempts, output=output,
                   exit=_exit(s.brick, s.status, (s.output or {}).get("_port"), (s.output or {}).get("route")), error=s.error,
                   next_attempt_at=s.next_attempt_at, created_at=s.created_at, started_at=s.started_at,
                   finished_at=s.finished_at)


def _exit(brick: str, state: str, port: str | None, route: str | None) -> dict | None:
    """Sortie par laquelle le job a quitté la brique. `route` : libellé d'une sortie personnalisée, gardé avec l'étape."""
    if state == "failed" and port == ERROR_PORT:
        return {"key": port, "label": ERROR_LABEL}
    b = bricks.brick_of(brick)
    if state != "succeeded" or b is None:
        return None
    key = port or "out"
    label = route or dict(b.outputs).get(key)
    return {"key": key, "label": label} if label else None


def _spent(start: datetime | None, end: datetime | None) -> float | None:
    """Secondes entre l'arrivée d'un job sur une brique et sa sortie."""
    if start is None or end is None:
        return None
    utc = lambda d: d if d.tzinfo else d.replace(tzinfo=timezone.utc)      # noqa: E731 (SQLite : dates sans fuseau)
    return max(0.0, round((utc(end) - utc(start)).total_seconds(), 1))


def _previous_steps(db: Session, pairs: set[tuple[uuid.UUID, str | None]]) -> dict[tuple[uuid.UUID, str], dict]:
    """Brique précédente (exécution, brique d'origine) → son nom et le temps que le job y a passé."""
    pairs = {p for p in pairs if p[1]}
    if not pairs:
        return {}
    rows = db.execute(select(WorkflowStep.run_id, WorkflowStep.node_id, WorkflowStep.brick, WorkflowStep.created_at,
                             WorkflowStep.finished_at)
                      .where(tuple_(WorkflowStep.run_id, WorkflowStep.node_id).in_(pairs))).all()
    return {(r, n): {"label": _label(b), "seconds": _spent(a, f)} for r, n, b, a, f in rows}


def _visible_runs(db: Session, principal: Principal):
    q = select(WorkflowRun)
    if not principal.user.is_admin:                 # jamais une exécution sur un média non lisible, même supprimé depuis
        readable = readable_folder_ids(db, principal)
        q = q.outerjoin(Asset, Asset.id == WorkflowRun.asset_id).where(
            in_folders(db, Asset.folder_id, readable)
            | (WorkflowRun.asset_id.is_(None) & (WorkflowRun.folder_id.is_(None) | in_folders(db, WorkflowRun.folder_id, readable))))
    return q


def _run_for(db: Session, principal: Principal, run_id: uuid.UUID) -> WorkflowRun:
    run = db.scalar(_visible_runs(db, principal).where(WorkflowRun.id == run_id))
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "exécution introuvable")
    return run


def _actor(principal: Principal) -> dict:
    return {"user_id": str(principal.user.id)}


def _validated(db: Session, principal: Principal, graph: GraphIn, workflow_id: uuid.UUID | None = None) -> dict:
    from mam.workflows.composition import call_cycle
    clean, errors = bricks.validate_graph(db, principal, graph.model_dump())
    if not errors and (cycle := call_cycle(db, workflow_id, clean)):
        errors["graph"] = "boucle de sous-workflows : " + " → ".join(cycle) + " (un workflow ne peut pas se relancer lui-même)"
    if errors:
        raise _invalid(errors)
    return clean


# --- Catalogue ------------------------------------------------------------------------------------------------------

@router.get("/workflows/bricks")
def list_bricks(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(VIEW)]) -> dict:
    """Catalogue des briques : déclencheurs et actions, leurs sorties et leurs paramètres (canevas de l'interface)."""
    from mam.encode_profiles import add_to_catalog
    return {"bricks": add_to_catalog(db, bricks.catalog()), "categories": bricks.CATEGORIES, "max_nodes": bricks.MAX_NODES,
            "template_vars": bricks.TEMPLATE_VARS}


@router.get("/workflows/options", response_model=OptionsOut)
def workflow_options(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(MANAGE)]) -> OptionsOut:
    """Choix proposés dans les paramètres des briques : stockages de playout autorisés pour « Send to », recherches
    enregistrées (déclencheur), conventions de nommage (« Renommer »)."""
    from mam.api.saved_search_routes import visible_searches
    from mam.api.send_routes import _targets
    from mam.api.settings_routes import get_naming
    from mam.models import SavedSearch
    from mam.api.settings_routes import get_api_endpoints
    from mam.workflows.media_bricks import copy_storages, deposit_targets
    from mam.workflows.events import watch_storages
    from mam.workflows.notify import get_channels
    from mam.logos import get_logos
    from mam.workflows.constants import get_constants
    from mam.workflows.transfer import get_targets
    return OptionsOut(storages=[{"id": str(s.id), "name": s.name} for s in _targets(db, principal)],
                      saved_searches=[{"id": str(x.id), "name": x.name, "shared": x.shared, "params": x.params}
                                      for x in db.scalars(visible_searches(db, principal).order_by(SavedSearch.name))],
                      naming=[{"id": c["id"], "name": c["name"], "pattern": c["pattern"]} for c in get_naming(db)],
                      deposit_storages=[{"id": str(s.id), "name": s.name, "playout": s.is_playout}
                                        for s in deposit_targets(db, principal)],
                      copy_storages=[{"id": str(s.id), "name": s.name} for s in copy_storages(db, principal)],
                      api_endpoints=[{"id": e["id"], "name": e["name"], "base_url": e["base_url"]} for e in get_api_endpoints(db)],
                      delivery_targets=[{"id": t["id"], "name": t["name"], "kind": t["kind"],
                                         "where": t.get("bucket") if t["kind"] == "s3" else t.get("host") or t.get("endpoint_url")}
                                        for t in get_targets(db)],
                      constants=[{"name": c["name"], "value": c.get("value") or "", "description": c.get("description")}
                                 for c in get_constants(db)],
                      logos=[{"id": x["id"], "name": x["name"]} for x in get_logos(db)],
                      watch_storages=[{"id": str(s.id), "name": s.name} for s in watch_storages(db, principal)],
                      notify_channels=[{"id": c["id"], "name": c["name"], "kind": c["kind"]} for c in get_channels(db)],
                      workflows=[{"id": str(w.id), "name": w.name,
                                  "callable": (bricks.trigger_node(w.graph) or {}).get("brick") == "workflow.call"}
                                 for w in db.scalars(select(Workflow).where(Workflow.builtin.is_(None)).order_by(Workflow.name))],
                      is_admin=bool(principal.user.is_admin))


# --- Validation par une personne -----------------------------------------------------------------------------------

def _can_view_approvals(db: Session, principal: Principal) -> None:
    from mam.api.deps import has_capability
    if not (has_capability(db, principal, "workflows.approve") or has_capability(db, principal, "workflows.view")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "droit « Workflows : voir » ou « Workflows : valider » requis")


def _pending_approvals(db: Session, principal: Principal):
    return (select(WorkflowStep, WorkflowRun)
            .join(WorkflowRun, WorkflowRun.id == WorkflowStep.run_id)
            .where(WorkflowStep.brick == "user.approve", WorkflowStep.status == "on_hold",
                   WorkflowRun.id.in_(_visible_runs(db, principal).with_only_columns(WorkflowRun.id)))
            .order_by(WorkflowStep.created_at))


@router.get("/workflow-approvals", response_model=list[ApprovalOut])
def list_approvals(db: Annotated[Session, Depends(get_db)],
                   principal: Annotated[Principal, Depends(get_session_principal)]) -> list[ApprovalOut]:
    """Jobs en pause sur une brique « Validation par une personne », les plus anciens d'abord (médias lisibles)."""
    _can_view_approvals(db, principal)
    out = []
    for step, run in db.execute(_pending_approvals(db, principal).limit(200)).all():
        o = step.output or {}
        if o.get("awaiting") != "decision" or o.get("decision"):
            continue
        wf = db.get(Workflow, run.workflow_id)
        asset = db.get(Asset, run.asset_id) if run.asset_id else None
        hours = int((step.params or {}).get("timeout_hours") or 0)
        out.append(ApprovalOut(run_id=run.id, step_id=step.id, workflow_id=run.workflow_id, workflow_name=wf.name if wf else "",
                               asset_id=asset.id if asset else None, asset_code=asset.code if asset else None,
                               asset_title=asset.title if asset else None, message=o.get("message") or "",
                               since=o.get("since"), timeout_at=step.next_attempt_at if hours else None))
    return out


@router.post("/workflow-runs/{run_id}/steps/{step_id}/decision", response_model=StepOut)
def decide(run_id: uuid.UUID, step_id: uuid.UUID, body: DecisionIn, db: Annotated[Session, Depends(get_db)],
           principal: Annotated[Principal, Depends(require_capability("workflows.approve"))]) -> StepOut:
    """Valide ou refuse un job en attente de décision : il repart par la sortie choisie dès la prochaine seconde.
    Une seule décision par étape (409 si déjà décidée ou plus en attente)."""
    run = _run_for(db, principal, run_id)
    step = db.scalar(select(WorkflowStep).where(WorkflowStep.id == step_id, WorkflowStep.run_id == run.id).with_for_update())
    if step is None or step.brick != "user.approve":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "étape de validation introuvable")
    if step.status != "on_hold" or (step.output or {}).get("decision") or run.status not in ACTIVE_RUN:
        raise HTTPException(status.HTTP_409_CONFLICT, "ce job n'attend plus de décision")
    now = datetime.now(timezone.utc)
    step.output = {**(step.output or {}), "decision": body.decision, "decided_by": principal.user.email,
                   "comment": (body.comment or "").strip() or None, "decided_at": now.isoformat()}
    step.next_attempt_at = now                         # repris par le moteur à son prochain passage
    db.commit()
    audit_event(db, "workflow_step_decided", user_id=str(principal.user.id), target_type="workflow",
                target_id=str(run.workflow_id), run_id=str(run.id), step_id=str(step.id), decision=body.decision)
    return _step_out(step)


# --- Statistiques (page Activité) -----------------------------------------------------------------------------------

class BrickStat(BaseModel):
    brick: str
    label: str
    count: int


class WorkflowStatsOut(BaseModel):
    workflows_enabled: int
    workflows_total: int
    runs: dict[str, int] = Field(description="jobs visibles par statut (pending, running, succeeded, failed, cancelled)")
    on_hold: int = Field(description="jobs en pause (attente, délai, nouvel essai)")
    awaiting_approval: int = Field(description="étapes « Validation par une personne » en attente")
    last_24h: dict[str, int] = Field(description="jobs terminés ces dernières 24 h : succeeded, failed")
    avg_duration_seconds: float | None = Field(description="durée moyenne des jobs réussis ces dernières 24 h")
    media_jobs: dict[str, int] = Field(description="travaux média (nœud media) : pending, processing")
    oldest_ready_seconds: float = Field(description="retard du moteur : plus ancienne étape prête (0 : aucune)")
    busy_bricks: list[BrickStat] = Field(description="briques où se trouvent le plus de jobs actifs")
    failing_bricks: list[BrickStat] = Field(description="briques en échec le plus souvent ces dernières 24 h")


@router.get("/workflows/stats", response_model=WorkflowStatsOut)
def workflow_stats(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(VIEW)]) -> WorkflowStatsOut:
    """Synthèse des workflows pour la page Activité (jobs limités aux médias lisibles, comme la liste des jobs)."""
    now = datetime.now(timezone.utc)
    day = now - timedelta(hours=24)
    visible = _visible_runs(db, principal).with_only_columns(WorkflowRun.id)
    runs = {s: 0 for s in RUN_STATUSES}
    runs.update(dict(db.execute(select(WorkflowRun.status, func.count()).where(WorkflowRun.id.in_(visible))
                                .group_by(WorkflowRun.status)).all()))
    on_hold = db.scalar(select(func.count(func.distinct(WorkflowStep.run_id))).where(
        WorkflowStep.run_id.in_(visible), WorkflowStep.status == "on_hold")) or 0
    approval = db.scalar(select(func.count()).where(WorkflowStep.run_id.in_(visible), WorkflowStep.status == "on_hold",
                                                    WorkflowStep.brick == "user.approve")) or 0
    last = dict(db.execute(select(WorkflowRun.status, func.count()).where(
        WorkflowRun.id.in_(visible), WorkflowRun.finished_at >= day, WorkflowRun.status.in_(("succeeded", "failed")))
        .group_by(WorkflowRun.status)).all())
    durations = [(f - s).total_seconds() for s, f in db.execute(
        select(WorkflowRun.started_at, WorkflowRun.finished_at).where(
            WorkflowRun.id.in_(visible), WorkflowRun.status == "succeeded", WorkflowRun.finished_at >= day,
            WorkflowRun.started_at.is_not(None)).limit(5000)) if s and f]
    media = {"pending": 0, "processing": 0}
    media.update(dict(db.execute(select(WorkflowMediaJob.status, func.count()).where(
        WorkflowMediaJob.status.in_(("pending", "processing"))).group_by(WorkflowMediaJob.status)).all()))
    oldest = db.scalar(select(func.min(func.coalesce(WorkflowStep.next_attempt_at, WorkflowStep.created_at))).where(
        WorkflowStep.status == "ready", (WorkflowStep.next_attempt_at.is_(None)) | (WorkflowStep.next_attempt_at <= now)))
    if oldest is not None and oldest.tzinfo is None:
        oldest = oldest.replace(tzinfo=timezone.utc)
    label = lambda key: (bricks.brick_of(key).label if bricks.brick_of(key) else key)
    busy = db.execute(select(WorkflowStep.brick, func.count()).where(WorkflowStep.run_id.in_(visible), WorkflowStep.status.in_(ACTIVE_STEP))
                   .group_by(WorkflowStep.brick).order_by(func.count().desc()).limit(5)).all()
    failing = db.execute(select(WorkflowStep.brick, func.count()).where(
        WorkflowStep.run_id.in_(visible), WorkflowStep.status == "failed", WorkflowStep.finished_at >= day)
        .group_by(WorkflowStep.brick).order_by(func.count().desc()).limit(5)).all()
    enabled = db.scalar(select(func.count()).select_from(Workflow).where(Workflow.enabled.is_(True), Workflow.builtin.is_(None))) or 0
    return WorkflowStatsOut(
        workflows_enabled=enabled, workflows_total=db.scalar(select(func.count()).select_from(Workflow).where(Workflow.builtin.is_(None))) or 0,
        runs=runs, on_hold=on_hold, awaiting_approval=approval,
        last_24h={"succeeded": last.get("succeeded", 0), "failed": last.get("failed", 0)},
        avg_duration_seconds=round(sum(durations) / len(durations), 1) if durations else None,
        media_jobs=media, oldest_ready_seconds=round(max(0.0, (now - oldest).total_seconds()), 1) if oldest else 0.0,
        busy_bricks=[BrickStat(brick=b, label=label(b), count=n) for b, n in busy],
        failing_bricks=[BrickStat(brick=b, label=label(b), count=n) for b, n in failing])


# --- Workflows ------------------------------------------------------------------------------------------------------

@router.get("/workflows", response_model=list[WorkflowOut])
def list_workflows(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(LIST)]) -> list[WorkflowOut]:
    """Workflows, dans l'ordre choisi (sinon par nom) : graphe de briques, propriétaire, exécutions par état."""
    manage = _manager(db, principal)
    return [_out(db, wf, manage) for wf in db.scalars(_ordered(select(Workflow).where(Workflow.builtin.is_(None))))]


def _ordered(q):
    return q.order_by(Workflow.position.is_(None), Workflow.position, func.lower(Workflow.name))


class OrderIn(BaseModel):
    ids: list[uuid.UUID] = Field(max_length=5000, description="workflows dans l'ordre voulu")


@router.put("/workflows/order", status_code=status.HTTP_204_NO_CONTENT)
def order_workflows(body: OrderIn, db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(MANAGE)]) -> None:
    """Ordre de la liste, le même pour tous. Un workflow absent de `ids` (créé entre-temps) reste après ; un inconnu est ignoré.
    Ni la version ni la date de modification ne changent (le déclencheur « Planifié » s'y réfère)."""
    from sqlalchemy import update
    current = list(db.scalars(_ordered(select(Workflow.id))))
    asked = [i for i in dict.fromkeys(body.ids) if i in set(current)]
    for n, wid in enumerate(asked + [i for i in current if i not in set(asked)], 1):
        db.execute(update(Workflow).where(Workflow.id == wid).values(position=n, updated_at=Workflow.updated_at).execution_options(synchronize_session=False))
    db.commit()
    audit_event(db, "workflows_reordered", target_type="workflow", count=len(current), **_actor(principal))


@router.post("/workflows", response_model=WorkflowOut, status_code=status.HTTP_201_CREATED,
             responses={409: {"description": "nom déjà pris"}, 422: {"description": "brique, lien ou paramètre refusé"}})
def create_workflow(body: WorkflowIn, db: Annotated[Session, Depends(get_db)],
                    principal: Annotated[Principal, Depends(MANAGE)]) -> WorkflowOut:
    """Crée un workflow : briques et liens validés avec vos droits ; vous en devenez le propriétaire."""
    _unmask(body.graph, None)
    graph = _validated(db, principal, body.graph)
    trig = bricks.trigger_node(graph)
    wf = Workflow(name=" ".join(body.name.split()), description=(body.description or "").strip() or None, enabled=body.enabled,
                  trigger={"brick": trig["brick"], "params": trig["params"]}, graph=graph, owner_id=principal.user.id)
    db.add(wf)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "un workflow porte déjà ce nom") from None
    db.refresh(wf)
    audit_event(db, "workflow_created", target_type="workflow", target_id=str(wf.id), workflow_name=wf.name, **_actor(principal))
    return _out(db, wf, True)


@router.get("/workflows/{workflow_id}", response_model=WorkflowOut)
def get_workflow(workflow_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                 principal: Annotated[Principal, Depends(VIEW)]) -> WorkflowOut:
    """Un workflow."""
    return _out(db, _get(db, workflow_id), _manager(db, principal))


@router.patch("/workflows/{workflow_id}", response_model=WorkflowOut,
              responses={409: {"description": "nom déjà pris"}, 422: {"description": "brique, lien ou paramètre refusé"}})
def update_workflow(workflow_id: uuid.UUID, body: WorkflowPatch, db: Annotated[Session, Depends(get_db)],
                    principal: Annotated[Principal, Depends(MANAGE)]) -> WorkflowOut:
    """Modifie un workflow. Changer le graphe le revalide avec vos droits (vous devenez le propriétaire) ; les
    exécutions en cours gardent leur version. Activer ou désactiver ne change pas le propriétaire."""
    wf = _get(db, workflow_id)
    if body.graph is not None:
        _unmask(body.graph, wf)
        graph = _validated(db, principal, body.graph, wf.id)
        trig = bricks.trigger_node(graph)
        positions_only = _strip_positions(graph) == _strip_positions(wf.graph)
        wf.graph = graph
        wf.trigger = {"brick": trig["brick"], "params": trig["params"]}
        if not positions_only:                        # déplacer des briques n'est pas une nouvelle version
            wf.owner_id, wf.version = principal.user.id, wf.version + 1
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
    return _out(db, wf, True)


def _strip_positions(graph: dict) -> dict:
    return {"nodes": [{k: v for k, v in n.items() if k not in ("x", "y")} for n in (graph or {}).get("nodes", [])],
            "edges": (graph or {}).get("edges", [])}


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


@router.get("/workflows/{workflow_id}/live", response_model=LiveOut)
def workflow_live(workflow_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                  principal: Annotated[Principal, Depends(VIEW)]) -> LiveOut:
    """Vue en direct du canevas : jobs présents sur chaque brique (en attente, en action, en pause ; en échec pour
    les exécutions en échec) et passages récents d'une brique à l'autre (animation des jobs)."""
    _get(db, workflow_id)
    visible = _visible_runs(db, principal).where(WorkflowRun.workflow_id == workflow_id).with_only_columns(WorkflowRun.id)
    nodes: dict[str, dict[str, int]] = {}
    rows = db.execute(select(WorkflowStep.node_id, WorkflowStep.status, func.count())
                      .join(WorkflowRun, WorkflowRun.id == WorkflowStep.run_id)
                      .where(WorkflowStep.run_id.in_(visible),
                             (WorkflowStep.status.in_(ACTIVE_STEP)) | ((WorkflowStep.status == "failed") & (WorkflowRun.status == "failed")))
                      .group_by(WorkflowStep.node_id, WorkflowStep.status)).all()
    for node_id, st, n in rows:
        counts = nodes.setdefault(node_id, {"ready": 0, "running": 0, "on_hold": 0, "failed": 0})
        counts["ready" if st == "joining" else st] += n          # jonction : en attente des autres branches
    # Étapes qui attendent un service ou une place FFmpeg (travail média non commencé) : « en attente », pas « en action ».
    for node_id, output in db.execute(select(WorkflowStep.node_id, WorkflowStep.output)
                                      .where(WorkflowStep.run_id.in_(visible), WorkflowStep.status == "running")).all():
        if (output or {}).get("waiting") and node_id in nodes and nodes[node_id]["running"] > 0:
            nodes[node_id]["running"] -= 1
            nodes[node_id]["ready"] += 1
    since = datetime.now(timezone.utc) - timedelta(seconds=LIVE_MOVES_SECONDS)
    moves = [{"id": str(sid), "run": str(run_id), "from": f, "to": t, "at": at}
             for sid, run_id, f, t, at in db.execute(select(WorkflowStep.id, WorkflowStep.run_id, WorkflowStep.from_node_id,
                                                            WorkflowStep.node_id, WorkflowStep.created_at)
                                             .where(WorkflowStep.run_id.in_(visible), WorkflowStep.created_at >= since,
                                                    WorkflowStep.from_node_id.is_not(None))
                                             .order_by(WorkflowStep.created_at).limit(200)).all()]
    active = db.scalar(select(func.count()).select_from(visible.where(WorkflowRun.status.in_(ACTIVE_RUN)).subquery())) or 0
    # Médias présents sur chaque brique (clic sur une brique ou ses compteurs) : les plus anciens d'abord.
    jobs: dict[str, list[dict]] = {}
    present = db.execute(select(WorkflowStep.node_id, WorkflowStep.status, WorkflowStep.output, WorkflowStep.created_at,
                                WorkflowRun.id, WorkflowRun.asset_id, Asset.code, Asset.title, WorkflowStep.from_node_id)
                         .join(WorkflowRun, WorkflowRun.id == WorkflowStep.run_id)
                         .outerjoin(Asset, Asset.id == WorkflowRun.asset_id)
                         .where(WorkflowStep.run_id.in_(visible),
                                (WorkflowStep.status.in_(ACTIVE_STEP)) | ((WorkflowStep.status == "failed") & (WorkflowRun.status == "failed")))
                         .order_by(WorkflowStep.created_at).limit(LIVE_JOBS_PER_NODE * 20)).all()
    previous = _previous_steps(db, {(row[4], row[8]) for row in present})
    for node_id, st, output, since, run_id, asset_id, code, title, from_node in present:
        items = jobs.setdefault(node_id, [])
        if len(items) >= LIVE_JOBS_PER_NODE:
            continue
        out = output or {}
        shown = "ready" if st == "joining" or (st == "running" and out.get("waiting")) else st
        items.append({"run_id": str(run_id), "asset_id": str(asset_id) if asset_id else None, "asset_code": code,
                      "asset_title": title, "status": shown, "since": since, "previous": previous.get((run_id, from_node)),
                      "progress": out.get("progress") if shown == "running" else None,
                      "detail": out.get("detail") if st == "running" else None})
    return LiveOut(nodes=nodes, moves=moves, active_jobs=active, jobs=jobs)


@router.get("/workflows/{workflow_id}/nodes/{node_id}/history", response_model=NodeHistoryOut)
def workflow_node_history(workflow_id: uuid.UUID, node_id: str, db: Annotated[Session, Depends(get_db)],
                          principal: Annotated[Principal, Depends(VIEW)],
                          limit: Annotated[int, Query(ge=1, le=200)] = 50) -> NodeHistoryOut:
    """Médias passés sur une brique du workflow (sortis de la brique : réussie, en échec ou abandonnée), les plus récents
    d'abord, avec le temps passé dans la brique et dans la précédente. Déclencheur : les jobs lancés. L'historique suit
    la conservation des jobs (`JOBS_RETENTION_DAYS`)."""
    wf = _get(db, workflow_id)
    node = next((n for n in (wf.graph or {}).get("nodes", []) if n["id"] == node_id), None)
    if node is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "brique introuvable dans ce workflow")
    visible = _visible_runs(db, principal).where(WorkflowRun.workflow_id == wf.id).with_only_columns(WorkflowRun.id)
    if node["brick"] in bricks.TRIGGERS:
        total = db.scalar(select(func.count()).select_from(visible.subquery())) or 0
        rows = db.execute(select(WorkflowRun.id, WorkflowRun.asset_id, Asset.code, Asset.title, WorkflowRun.created_at, WorkflowRun.status)
                          .outerjoin(Asset, Asset.id == WorkflowRun.asset_id).where(WorkflowRun.id.in_(visible))
                          .order_by(WorkflowRun.created_at.desc(), WorkflowRun.id).limit(limit)).all()
        return NodeHistoryOut(total=total, items=[
            NodePassageOut(run_id=r, asset_id=a, asset_code=c, asset_title=t, status=st, arrived_at=at,
                           finished_at=at, seconds=None) for r, a, c, t, at, st in rows])
    # Même brique seulement : un identifiant réemployé par une autre brique après une modification ne compte pas.
    # `started_at` : une branche abandonnée avant d'avoir commencé n'est pas un passage.
    where = (WorkflowStep.run_id.in_(visible), WorkflowStep.node_id == node_id, WorkflowStep.brick == node["brick"],
             WorkflowStep.finished_at.is_not(None), WorkflowStep.started_at.is_not(None),
             WorkflowStep.status.in_(("succeeded", "failed", "cancelled")))
    total = db.scalar(select(func.count()).select_from(WorkflowStep).where(*where)) or 0
    rows = db.execute(select(WorkflowStep.run_id, WorkflowStep.from_node_id, WorkflowStep.status, WorkflowStep.created_at,
                             WorkflowStep.finished_at, WorkflowRun.asset_id, Asset.code, Asset.title,
                             WorkflowStep.output["_port"].as_string(), WorkflowStep.output["route"].as_string())
                      .join(WorkflowRun, WorkflowRun.id == WorkflowStep.run_id)
                      .outerjoin(Asset, Asset.id == WorkflowRun.asset_id).where(*where)
                      .order_by(WorkflowStep.finished_at.desc(), WorkflowStep.id).limit(limit)).all()
    previous = _previous_steps(db, {(r[0], r[1]) for r in rows})
    return NodeHistoryOut(total=total, items=[
        NodePassageOut(run_id=r, asset_id=a, asset_code=c, asset_title=t, status=st, arrived_at=arrived, finished_at=end,
                       seconds=_spent(arrived, end), previous=previous.get((r, origin)), exit=_exit(node["brick"], st, port, route))
        for r, origin, st, arrived, end, a, c, t, port, route in rows])


@router.post("/workflows/{workflow_id}/runs", response_model=RunOut, status_code=status.HTTP_201_CREATED)
def start_run(workflow_id: uuid.UUID, body: RunIn, db: Annotated[Session, Depends(get_db)],
              principal: Annotated[Principal, Depends(RUN)]) -> RunOut:
    """Lance le workflow maintenant sur un média (par son UUID ou son ID court) ; droit de lecture du média requis. Un workflow
    désactivé n'est lancé que par qui peut le gérer (essai avant activation)."""
    wf = _get(db, workflow_id)
    if not wf.enabled and not _manager(db, principal):
        raise HTTPException(status.HTTP_409_CONFLICT, "workflow désactivé : seule une personne qui gère les workflows peut le lancer")
    asset, clip = None, None
    if body.subclip_id is not None:
        from mam.models import Subclip
        sub = db.get(Subclip, body.subclip_id)
        if sub is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "subclip introuvable")
        clip = {"id": str(sub.id), "title": sub.title, "tc_in": sub.tc_in, "tc_out": sub.tc_out}
        body = RunIn(asset_id=sub.asset_id)
    if body.asset_id is not None:
        asset = db.get(Asset, body.asset_id)
    elif body.asset_code:
        asset = db.scalar(select(Asset).where(Asset.code == body.asset_code.strip().upper()))
    needs_asset = any((bricks.brick_of(n["brick"]) or bricks.ACTIONS["log"][0]).needs_asset
                      for n in wf.graph.get("nodes", []) if n["brick"] in bricks.ACTIONS)
    if body.asset_id is not None or body.asset_code:
        rights = effective_rights(db, principal, asset.folder) if asset and asset.folder else frozenset()
        if asset is None or (Right.READ not in rights and not principal.user.is_admin):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "média introuvable")
    elif needs_asset:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "choisissez le média sur lequel lancer le workflow")
    if reason := not_sendable(asset):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, reason)
    run = create_run(db, wf, asset, f"manual:{uuid.uuid4()}", "manual", started_by=principal.user.id, clip=clip)
    db.commit()
    audit_event(db, "workflow_run_started", target_type="workflow", target_id=str(wf.id), run_id=str(run.id),
                asset_id=str(asset.id) if asset else None, subclip_id=clip["id"] if clip else None, **_actor(principal))
    return _run_out(db, run, wf, with_steps=True, manage=_manager(db, principal))


# --- Exécutions -----------------------------------------------------------------------------------------------------

@router.get("/workflow-runs", response_model=RunListOut)
def list_runs(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(VIEW)],
              workflow_id: uuid.UUID | None = None,
              asset_id: Annotated[uuid.UUID | None, Query(description="jobs de ce média ; pour un subclip, aussi ceux lancés depuis son média d'origine")] = None,
              status_filter: Annotated[str | None, Query(alias="status", description="pending | running | succeeded | failed | cancelled")] = None,
              limit: Annotated[int, Query(ge=1, le=200)] = 50, offset: Annotated[int, Query(ge=0)] = 0) -> RunListOut:
    """Exécutions (jobs du moteur), les plus récentes d'abord (médias lisibles seulement) : état, briques en cours,
    étapes faites et restantes, erreur."""
    base = _visible_runs(db, principal)
    if workflow_id is not None:
        base = base.where(WorkflowRun.workflow_id == workflow_id)
    if asset_id is not None:
        clip = db.scalar(select(Asset.subclip_id).where(Asset.id == asset_id))
        base = base.where(WorkflowRun.asset_id == asset_id if clip is None
                          else or_(WorkflowRun.asset_id == asset_id, WorkflowRun.subclip_id == clip))
    counts = {s: 0 for s in RUN_STATUSES}
    for st, n in db.execute(base.with_only_columns(WorkflowRun.status, func.count()).group_by(WorkflowRun.status)).all():
        counts[st] = n
    if status_filter:
        if status_filter not in RUN_STATUSES:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "état inconnu")
        base = base.where(WorkflowRun.status.in_(ACTIVE_RUN) if status_filter == "running" else WorkflowRun.status == status_filter)
    total = sum(counts[s] for s in (RUN_STATUSES if not status_filter else ACTIVE_RUN if status_filter == "running" else (status_filter,)))
    runs = db.scalars(base.options(defer(WorkflowRun.graph)).order_by(WorkflowRun.created_at.desc(), WorkflowRun.id).limit(limit).offset(offset)).all()
    names = {w.id: w for w in db.scalars(select(Workflow).where(Workflow.id.in_({r.workflow_id for r in runs})))}
    progress = _progress_of(db, runs)
    # Médias chargés d'un coup : gardés par la session, où _run_out les retrouve sans nouvelle requête.
    assets = db.scalars(select(Asset).where(Asset.id.in_({r.asset_id for r in runs if r.asset_id}))
                        .options(load_only(Asset.id, Asset.code, Asset.title))).all()
    items = [_run_out(db, r, names.get(r.workflow_id), progress=progress[r.id]) for r in runs]
    del assets
    return RunListOut(items=items, total=total, counts=counts)


@router.get("/workflow-runs/{run_id}", response_model=RunOut)
def get_run(run_id: uuid.UUID, db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(VIEW)]) -> RunOut:
    """Une exécution et ses étapes : brique, d'où vient le job, état, essais, résultat, erreur."""
    return _run_out(db, _run_for(db, principal, run_id), with_steps=True, manage=_manager(db, principal))


def _seg(v) -> str:
    if isinstance(v, list):
        return ", ".join(f"{a:.2f}–{b:.2f} s" if isinstance(a, (int, float)) else str(a) for a, b in
                         (x if isinstance(x, (list, tuple)) and len(x) == 2 else (x, None) for x in v)) or "aucun"
    return "—" if v is None else str(v)


def step_report_text(run: WorkflowRun, step: WorkflowStep, asset: Asset | None, workflow_name: str) -> str:
    """Rapport lisible (texte UTF-8) d'une étape de contrôle : contrôle qualité, défauts, PSE (indicatif)."""
    from mam.workflows.bricks import brick_of
    report = (step.output or {}).get("report") or {}
    b = brick_of(step.brick)
    lines = [f"Theia — rapport « {b.label if b else step.brick} »", "=" * 44, "",
             f"Média          : {asset.title if asset else '(supprimé)'}",
             f"Fichier        : {asset.filename if asset else '—'}",
             f"Workflow       : {workflow_name}", f"Exécution      : {run.id}",
             f"Terminé le     : {step.finished_at:%Y-%m-%d %H:%M:%S} UTC" if step.finished_at else "Terminé le     : —", ""]
    if report.get("kind") == "pse":
        lines += [f"Résultat : {'PROBABLEMENT CONFORME' if report.get('probably_ok') else 'À VÉRIFIER'} (INDICATIF)", "",
                  f"Pire valeur (1 = seuil) : {report.get('worst')}" + (f" à {report.get('worst_at')} s" if report.get("worst_at") is not None else ""),
                  f"Durée signalée          : {report.get('flagged_seconds')} s", "", "Passages à vérifier :"]
        lines += [f"  - {a:.2f} s → {b2:.2f} s" for a, b2 in report.get("segments") or []] or ["  aucun"]
        lines += ["", report.get("disclaimer") or ""]
    else:
        checks = report.get("checks") or []
        verdict = "CONFORME" if report.get("passed") else "NON CONFORME"
        lines += [f"Résultat : {verdict} ({sum(1 for c in checks if c.get('ok'))}/{len(checks)} contrôles réussis)",
                  f"Durée    : {report.get('duration')} s", ""]
        for c in checks:
            lines += [f"[{'OK' if c.get('ok') else 'NON CONFORME'}] {c.get('label')}",
                      f"    attendu : {_seg(c.get('expected'))}", f"    mesuré  : {_seg(c.get('value'))}"]
    return "\n".join(lines) + "\n"


@router.get("/workflow-runs/{run_id}/steps/{step_id}/report",
            responses={200: {"content": {"text/plain": {}, "application/json": {}}, "description": "rapport (téléchargement)"},
                       404: {"description": "étape introuvable ou sans rapport"}})
def download_step_report(run_id: uuid.UUID, step_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                         principal: Annotated[Principal, Depends(VIEW)],
                         fmt: Annotated[str, Query(alias="format", pattern="^(txt|json)$")] = "txt") -> Response:
    """Rapport d'une étape de contrôle (contrôle qualité, défauts, PSE) : texte lisible ou JSON, comme Send to."""
    run = _run_for(db, principal, run_id)
    step = db.get(WorkflowStep, step_id)
    if step is None or step.run_id != run.id or not (step.output or {}).get("report"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "aucun rapport pour cette étape")
    asset = db.get(Asset, run.asset_id) if run.asset_id else None
    wf = db.get(Workflow, run.workflow_id)
    stem = re.sub(r"[^\w.() -]", "_", os.path.splitext(asset.filename or asset.title)[0] if asset else "workflow")[:120]
    if fmt == "json":
        body = json.dumps({"run_id": str(run.id), "step_id": str(step.id), "brick": step.brick,
                           "asset_id": str(run.asset_id) if run.asset_id else None, **(step.output or {})["report"]},
                          ensure_ascii=False, indent=2, default=str)
        media_type, ext = "application/json", "json"
    else:
        body, media_type, ext = step_report_text(run, step, asset, wf.name if wf else "—"), "text/plain", "txt"
    name = f"rapport-{step.brick.split('.')[-1]}-{stem}.{ext}"
    audit_event(db, "workflow_report_downloaded", user_id=str(principal.user.id), target_type="asset",
                target_id=str(run.asset_id) if run.asset_id else None, workflow_run_id=str(run.id), step_id=str(step.id))
    return Response(body.encode("utf-8"), media_type=f"{media_type}; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


class HookOut(BaseModel):
    received: bool
    message: str


JSON_MAX_DEPTH = 50


def _payload(body: bytes):
    """Corps d'un appel : JSON, ou {"text": …} s'il n'en est pas. 422 au-delà de JSON_MAX_DEPTH niveaux (une imbrication
    extrême épuisait la pile de Python : erreur 500)."""
    too_deep = HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"JSON trop imbriqué ({JSON_MAX_DEPTH} niveaux au plus)")
    try:
        payload = json.loads(body) if body.strip() else {}
    except ValueError:
        return {"text": body.decode("utf-8", errors="replace")}
    except RecursionError:
        raise too_deep from None
    level = [payload]
    for _ in range(JSON_MAX_DEPTH):
        level = [x for v in level if isinstance(v, (dict, list)) for x in (v.values() if isinstance(v, dict) else v)]
        if not level:
            return payload
    if any(isinstance(v, (dict, list)) for v in level):
        raise too_deep
    return payload


async def _small_body(request: Request, limit: int) -> bytes:
    """Corps lu en flux, arrêté dès qu'il dépasse `limit` octets (413)."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "corps trop gros (64 Kio au plus)")
    return body


@router.post("/workflow-hooks/{run_id}/{node_id}", response_model=HookOut, tags=["workflows"],
             responses={403: {"description": "signature invalide"}, 404: {"description": "exécution introuvable"},
                        409: {"description": "la brique n'attend pas (pas encore, ou plus)"},
                        413: {"description": "corps trop gros (64 Kio au plus)"}})
async def workflow_hook(run_id: uuid.UUID, node_id: str, request: Request, db: Annotated[Session, Depends(get_db)],
                        sig: Annotated[str, Query(max_length=64)] = "") -> HookOut:
    """Adresse de rappel d'une brique « Attendre un événement » ({hook.<nom>}) : sans session, la signature de l'adresse
    (propre à l'exécution et à la brique) fait foi. Corps JSON (ou texte) : variables pour la suite du job."""
    from mam.workflows.events import HOOK_MAX_BYTES, check_hook
    if not check_hook(str(run_id), node_id, sig):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "signature invalide")
    body = await _small_body(request, HOOK_MAX_BYTES)
    # Base de données hors de la boucle d'événements : une base lente bloquait tout le processus de l'API.
    return await run_in_threadpool(_hook_received, db, run_id, node_id, body, request.client.host if request.client else None)


def _hook_received(db: Session, run_id: uuid.UUID, node_id: str, body: bytes, ip: str | None) -> HookOut:
    payload = _payload(body)
    run = db.get(WorkflowRun, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "exécution introuvable")
    step = db.scalar(select(WorkflowStep).where(WorkflowStep.run_id == run.id, WorkflowStep.node_id == node_id,
                                                WorkflowStep.brick == "event.wait", WorkflowStep.status == "on_hold")
                     .with_for_update())
    if step is None or run.status not in ACTIVE_RUN or (step.output or {}).get("received") is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "cette brique n'attend pas d'appel (pas encore, ou plus)")
    now = datetime.now(timezone.utc)
    step.output = {**(step.output or {}), "received": payload, "received_at": now.isoformat()}
    step.next_attempt_at = now
    db.commit()
    audit_event(db, "workflow_hook_received", target_type="workflow", target_id=str(run.workflow_id), run_id=str(run.id),
                node_id=node_id, size=len(body), ip=ip)
    return HookOut(received=True, message="appel reçu : le job reprend")


class TriggerOut(BaseModel):
    run_id: uuid.UUID
    duplicate: bool = Field(description="appel déjà reçu (même Idempotency-Key) : exécution existante, rien de relancé")
    message: str


@router.post("/workflow-triggers/{workflow_id}/webhook", response_model=TriggerOut, status_code=status.HTTP_202_ACCEPTED,
             tags=["workflows"],
             responses={200: {"description": "appel déjà reçu (Idempotency-Key)"}, 403: {"description": "adresse ou signature invalide"},
                        404: {"description": "workflow ou média introuvable"}, 409: {"description": "workflow désactivé"},
                        413: {"description": "corps trop gros (64 Kio au plus)"}, 422: {"description": "média requis"},
                        429: {"description": "trop d'appels par minute"}})
async def workflow_trigger_webhook(workflow_id: uuid.UUID, request: Request, response: Response,
                                   db: Annotated[Session, Depends(get_db)],
                                   sig: Annotated[str, Query(max_length=64)] = "") -> TriggerOut:
    """Déclencheur « Webhook » : lance le workflow. Sans session : l'adresse signée (propre au workflow) fait foi, et
    la signature HMAC-SHA256 du corps (en-tête X-Theia-Signature: sha256=<hex>) si un secret est réglé. Corps JSON :
    variables {var.webhook.<clé>} ; « asset_id » ou « asset_code » : média sur lequel lancer le workflow."""
    from mam.workflows.triggers import WEBHOOK_MAX_BYTES
    body = await _small_body(request, WEBHOOK_MAX_BYTES)
    out = await run_in_threadpool(_webhook_received, db, workflow_id, sig, body, request.headers.get("x-theia-signature"),
                                  request.headers.get("idempotency-key"), request.client.host if request.client else None)
    if out.duplicate:
        response.status_code = status.HTTP_200_OK
    return out


def _webhook_received(db: Session, workflow_id: uuid.UUID, sig: str, body: bytes, signature: str | None,
                      idempotency_key: str | None, ip: str | None) -> TriggerOut:
    from mam.workflows.engine import _owner
    from mam.workflows.triggers import check_body_signature, check_webhook, input_vars
    wf = db.get(Workflow, workflow_id)
    if wf is None or not check_webhook(wf, sig):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "adresse invalide")
    params = (wf.trigger or {}).get("params") or {}
    if params.get("secret") and not check_body_signature(params["secret"], body, signature):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "signature du corps invalide (en-tête X-Theia-Signature)")
    if not wf.enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "workflow désactivé")
    payload = _payload(body)
    values = payload if isinstance(payload, dict) else {"body": payload}
    idem = (idempotency_key or "").strip()[:100]
    key = f"webhook:{idem}" if idem else f"webhook:{uuid.uuid4()}"
    if idem:
        existing = db.scalar(select(WorkflowRun.id).where(WorkflowRun.workflow_id == wf.id, WorkflowRun.trigger_key == key))
        if existing is not None:
            return TriggerOut(run_id=existing, duplicate=True, message="appel déjà reçu : rien de relancé")
    since = datetime.now(timezone.utc) - timedelta(minutes=1)
    recent = db.scalar(select(func.count()).select_from(WorkflowRun).where(
        WorkflowRun.workflow_id == wf.id, WorkflowRun.triggered_by == "webhook.receive", WorkflowRun.created_at >= since))
    if recent >= int(params.get("per_minute") or 60):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, f"au plus {params.get('per_minute') or 60} appels par minute")
    try:
        owner = _owner(db, wf)
    except bricks.BrickError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    asset = None
    ref_id, ref_code = values.get("asset_id"), values.get("asset_code")
    if ref_id or ref_code:
        try:
            asset = db.get(Asset, uuid.UUID(str(ref_id))) if ref_id else \
                db.scalar(select(Asset).where(Asset.code == str(ref_code).strip().upper()))
        except ValueError:
            asset = None
        rights = effective_rights(db, owner, asset.folder) if asset and asset.folder else frozenset()
        if asset is None or (Right.READ not in rights and not owner.user.is_admin):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "média introuvable (ou illisible par le propriétaire du workflow)")
    elif any((bricks.brick_of(n["brick"]) or bricks.ACTIONS["log"][0]).needs_asset
             for n in wf.graph.get("nodes", []) if n["brick"] in bricks.ACTIONS):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "ce workflow agit sur un média : donnez « asset_id » ou « asset_code » dans le corps")
    if reason := not_sendable(asset):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, reason)
    try:
        run = loops.launch(db, wf, asset, key, "webhook.receive")
        if run is not None:
            input_vars(db, run, {"webhook": values})
        db.commit()
    except IntegrityError:                            # même Idempotency-Key reçue au même instant
        db.rollback()
        existing = db.scalar(select(WorkflowRun.id).where(WorkflowRun.workflow_id == wf.id, WorkflowRun.trigger_key == key))
        return TriggerOut(run_id=existing, duplicate=True, message="appel déjà reçu : rien de relancé")
    if run is None or run.status == "failed":
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, f"{loops.PREFIX} : ce média est passé trop de fois dans ce workflow (Paramètres → Boucles de workflows)")
    audit_event(db, "workflow_webhook_triggered", target_type="workflow", target_id=str(wf.id), run_id=str(run.id),
                asset_id=str(asset.id) if asset else None, size=len(body),
                ip=ip)
    return TriggerOut(run_id=run.id, duplicate=False, message="workflow lancé")


@router.post("/workflow-runs/{run_id}/retry", response_model=RunOut, responses={409: {"description": "exécution non en échec"}})
def retry(run_id: uuid.UUID, db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(MANAGE)]) -> RunOut:
    """Relance une exécution en échec depuis la brique en échec (les étapes réussies ne sont pas refaites ; les
    branches abandonnées à cause de l'échec repartent)."""
    run = _run_for(db, principal, run_id)
    if run.status != "failed":
        raise HTTPException(status.HTTP_409_CONFLICT, "seule une exécution en échec peut être relancée")
    try:
        retry_run(db, run)
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    db.commit()
    audit_event(db, "workflow_run_retried", target_type="workflow", target_id=str(run.workflow_id), run_id=str(run.id), **_actor(principal))
    return _run_out(db, run, with_steps=True, manage=_manager(db, principal))


def _delete_runs(db: Session, ids: list[uuid.UUID]) -> None:
    """Supprime des exécutions terminées et leurs étapes ; leurs travaux média restent (exécution vidée) : leurs
    fichiers de travail sont supprimés au prochain passage du nettoyage (sweep_work_files)."""
    from sqlalchemy import delete, update
    if not ids:
        return
    db.execute(update(WorkflowMediaJob).where(WorkflowMediaJob.run_id.in_(ids)).values(run_id=None, step_id=None)
               .execution_options(synchronize_session=False))
    db.execute(delete(WorkflowStep).where(WorkflowStep.run_id.in_(ids)).execution_options(synchronize_session=False))
    db.execute(delete(WorkflowRun).where(WorkflowRun.id.in_(ids)).execution_options(synchronize_session=False))


@router.patch("/workflow-runs/{run_id}", response_model=RunOut, responses={409: {"description": "exécution terminée"}})
def set_run_priority(run_id: uuid.UUID, body: PriorityIn, db: Annotated[Session, Depends(get_db)],
                     principal: Annotated[Principal, Depends(MANAGE)]) -> RunOut:
    """Priorité d'une exécution (et de ses sous-workflows actifs) : ses étapes et ses traitements passent avant ceux des
    exécutions moins prioritaires. Un traitement déjà commencé n'est pas interrompu."""
    run = _run_for(db, principal, run_id)
    if run.status not in (*ACTIVE_RUN, "failed"):
        raise HTTPException(status.HTTP_409_CONFLICT, "job terminé : sa priorité ne change plus")
    before = name_of(run.priority)
    set_priority(db, run, LEVELS[body.priority])
    db.commit()
    audit_event(db, "job_priority_changed", target_type="workflow", target_id=str(run.workflow_id), run_id=str(run.id),
                previous=before, priority=body.priority, **_actor(principal))
    return _run_out(db, run)


class DeleteFailedIn(BaseModel):
    workflow_id: uuid.UUID | None = None
    status: Literal["failed", "cancelled"] = Field("failed", description="exécutions en échec, ou annulées")


class DeletedOut(BaseModel):
    deleted: int


@router.delete("/workflow-runs/{run_id}", status_code=status.HTTP_204_NO_CONTENT,
               responses={409: {"description": "exécution ni en échec ni annulée"}})
def delete_run(run_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
               principal: Annotated[Principal, Depends(MANAGE)]) -> Response:
    """Supprime une exécution en échec ou annulée (job et étapes) ; ses fichiers de travail partent au prochain nettoyage."""
    run = _run_for(db, principal, run_id)
    if run.status not in ("failed", "cancelled"):
        raise HTTPException(status.HTTP_409_CONFLICT, "seule une exécution en échec ou annulée peut être supprimée")
    wf_id = run.workflow_id
    _delete_runs(db, [run.id])
    db.commit()
    audit_event(db, "workflow_run_deleted", target_type="workflow", target_id=str(wf_id), run_id=str(run_id), **_actor(principal))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/workflow-runs/delete-failed", response_model=DeletedOut)
def delete_failed_runs(body: DeleteFailedIn, db: Annotated[Session, Depends(get_db)],
                       principal: Annotated[Principal, Depends(MANAGE)]) -> DeletedOut:
    """Supprime toutes les exécutions en échec (ou annulées : `status`) visibles, d'un workflow ou de tous."""
    q = _visible_runs(db, principal).where(WorkflowRun.status == body.status).with_only_columns(WorkflowRun.id)
    if body.workflow_id is not None:
        q = q.where(WorkflowRun.workflow_id == body.workflow_id)
    ids = list(db.scalars(q))
    _delete_runs(db, ids)
    db.commit()
    if ids:
        audit_event(db, "workflow_runs_deleted", target_type="workflow",
                    target_id=str(body.workflow_id) if body.workflow_id else None, count=len(ids), **_actor(principal))
    return DeletedOut(deleted=len(ids))


@router.post("/workflow-runs/{run_id}/cancel", response_model=RunOut, responses={409: {"description": "exécution déjà terminée"}})
def cancel(run_id: uuid.UUID, db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(MANAGE)]) -> RunOut:
    """Annule une exécution en attente ou en cours : les étapes restantes sont abandonnées."""
    run = _run_for(db, principal, run_id)
    if run.status not in ACTIVE_RUN:
        raise HTTPException(status.HTTP_409_CONFLICT, "cette exécution est déjà terminée")
    cancel_run(db, run)
    db.commit()
    audit_event(db, "workflow_run_cancelled", target_type="workflow", target_id=str(run.workflow_id), run_id=str(run.id), **_actor(principal))
    return _run_out(db, run, with_steps=True, manage=_manager(db, principal))
