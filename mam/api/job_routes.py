"""Jobs de traitement des médias : génération de vignettes et transcodage des proxys.

Un job est un dérivé (table `derivatives`, un par asset et par type) avec son état, son avancement,
ses tentatives et sa dernière erreur. La liste est limitée aux assets que le principal peut lire ;
la relance exige le droit `edit` sur le dossier de l'asset (contrôlé ici, pas seulement dans l'interface).
"""
import logging
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, load_only

from mam.api.asset_routes import DERIVE_QUEUE, _asset_for
from mam.api.deps import audit_event, get_db, require_scope
from mam.auth import Principal
from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus
from mam.permissions import ALL_RIGHTS, Right, folder_rights_map
from mam.queue import TaskQueue, get_queue

log = logging.getLogger("mam.api.jobs")
router = APIRouter(tags=["jobs"])


class JobAsset(BaseModel):
    id: uuid.UUID
    title: str
    mime_type: str
    folder_id: uuid.UUID | None


class JobOut(BaseModel):
    id: uuid.UUID
    kind: DerivativeKind
    status: DerivativeStatus
    progress: int | None = Field(description="0-100 pendant le traitement d'un proxy ; null si inconnu")
    attempts: int
    error: str | None
    format: str
    created_at: datetime
    updated_at: datetime
    asset: JobAsset
    can_retry: bool = Field(description="job en échec et droit edit sur le dossier de l'asset")


class JobListOut(BaseModel):
    items: list[JobOut]
    total: int
    limit: int
    offset: int
    counts: dict[str, int] = Field(description="nombre de jobs visibles par état (sans les filtres)")


def _rights_lookup(db: Session, principal: Principal):
    """Fonction dossier → droits ; None si tout est visible (administrateur connecté par session)."""
    if principal.user.is_admin and not principal.is_token:
        return None, lambda folder_id: ALL_RIGHTS
    rights = folder_rights_map(db, principal)
    return ({fid for fid, r in rights.items() if Right.READ in r},
            lambda folder_id: rights.get(folder_id, frozenset()) if folder_id else frozenset())


def _job_out(d: Derivative, a: Asset, rights) -> JobOut:
    return JobOut(id=d.id, kind=d.kind, status=d.status, progress=d.progress, attempts=d.attempts, error=d.error,
                  format=d.format, created_at=d.created_at, updated_at=d.updated_at,
                  asset=JobAsset(id=a.id, title=a.title, mime_type=a.mime_type, folder_id=a.folder_id),
                  can_retry=d.status is DerivativeStatus.FAILED and Right.EDIT in rights(a.folder_id))


@router.get("/jobs", response_model=JobListOut)
def list_jobs(db: Annotated[Session, Depends(get_db)],
              principal: Annotated[Principal, Depends(require_scope("read"))],
              status_: Annotated[DerivativeStatus | None, Query(alias="status")] = None,
              kind: Annotated[DerivativeKind | None, Query()] = None,
              asset_id: Annotated[uuid.UUID | None, Query()] = None,
              limit: Annotated[int, Query(ge=1, le=100)] = 50,
              offset: Annotated[int, Query(ge=0, le=10_000)] = 0) -> JobListOut:
    """Jobs visibles, du plus actif au plus ancien : en cours, en attente, en échec, terminés."""
    readable, rights = _rights_lookup(db, principal)
    visible = [] if readable is None else [Asset.folder_id.in_(readable)]
    filters = [*visible]
    if status_:
        filters.append(Derivative.status == status_)
    if kind:
        filters.append(Derivative.kind == kind)
    if asset_id:
        filters.append(Derivative.asset_id == asset_id)
    order = case({DerivativeStatus.PROCESSING: 0, DerivativeStatus.PENDING: 1, DerivativeStatus.FAILED: 2},
                 value=Derivative.status, else_=3)
    # 1. Tri sur des colonnes étroites seulement (identifiant, état, date), puis 2. chargement des seules
    # lignes affichées, sans les colonnes lourdes de l'asset (métadonnées JSON). Même ordre et mêmes
    # résultats qu'une requête unique ; mesures dans scripts/bench/RESULTS.md.
    page_ids = list(db.scalars(select(Derivative.id).join(Asset, Asset.id == Derivative.asset_id).where(*filters)
                               .order_by(order, Derivative.updated_at.desc(), Derivative.id).limit(limit).offset(offset)))
    rows = db.execute(select(Derivative, Asset).join(Asset, Asset.id == Derivative.asset_id)
                      .where(Derivative.id.in_(page_ids))
                      .options(load_only(Asset.id, Asset.title, Asset.mime_type, Asset.folder_id))).all() if page_ids else []
    rank = {jid: n for n, jid in enumerate(page_ids)}
    rows.sort(key=lambda row: rank[row[0].id])
    counts = {s.value: 0 for s in DerivativeStatus}
    for st, n in db.execute(select(Derivative.status, func.count()).join(Asset, Asset.id == Derivative.asset_id)
                            .where(*visible).group_by(Derivative.status)).all():
        counts[st.value] = n
    if kind or asset_id:                       # filtres absents des compteurs : comptage dédié
        total = db.scalar(select(func.count()).select_from(Derivative).join(Asset, Asset.id == Derivative.asset_id).where(*filters))
    else:                                      # compteurs des jobs visibles = total, pour un état ou tous
        total = counts[status_.value] if status_ else sum(counts.values())
    return JobListOut(items=[_job_out(d, a, rights) for d, a in rows], total=total, limit=limit, offset=offset,
                      counts=counts)


@router.post("/jobs/{job_id}/retry", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
def retry_job(job_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
              queue: Annotated[TaskQueue, Depends(get_queue)],
              principal: Annotated[Principal, Depends(require_scope("edit"))]) -> JobOut:
    """Relance un job en échec. Ligne verrouillée : deux relances simultanées n'en produisent qu'une
    (la seconde reçoit 409) ; la file refuse aussi une tâche déjà en attente."""
    deriv = db.get(Derivative, job_id, with_for_update=True)
    if deriv is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job introuvable")
    asset = _asset_for(db, principal, deriv.asset_id, Right.EDIT)  # 404 si illisible, 403 sans droit edit
    if deriv.status is not DerivativeStatus.FAILED:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"seul un job en échec peut être relancé (état : {deriv.status.value})")
    if asset.status is not AssetStatus.INDEXED:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "l'indexation du média doit d'abord réussir (relancer depuis sa fiche)")
    deriv.status, deriv.error, deriv.progress = DerivativeStatus.PENDING, None, None
    db.commit()  # état `pending` d'abord : si la file est indisponible, le rattrapage relancera
    try:
        queue.enqueue(DERIVE_QUEUE, deriv.kind.value, str(asset.id))
    except Exception as exc:
        log.exception("relance du job : file indisponible", extra={"asset_id": str(asset.id)})
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "file de tâches indisponible ; la relance sera reprise automatiquement") from exc
    audit_event(db, "job_retried", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                job_id=str(deriv.id), kind=deriv.kind.value,
                token_id=str(principal.token.id) if principal.token else None)
    _, rights = _rights_lookup(db, principal)
    return _job_out(deriv, asset, rights)
