"""Accueil : médias à reprendre, traitements en cours, dépôts des sept derniers jours.

« Reprendre » garde, pour chaque personne, ses derniers médias ouverts et l'endroit où elle s'est arrêtée (table
`asset_views`, KEEP lignes au plus). Personne d'autre ne les voit, administrateurs compris. Tout est limité aux médias
que la personne peut encore lire.
"""
import uuid
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import case, delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, load_only

from mam.api.asset_routes import _asset_for
from mam.api.deps import get_db, get_session_principal
from mam.auth import Principal, utcnow
from mam.models import (Asset, AssetView, Derivative, DerivativeKind, DerivativeStatus, SendJob, Storage, WorkflowMediaJob,
                        WorkflowStep)
from mam.permissions import Right, in_folders, readable_folder_ids

router = APIRouter(tags=["accueil"])

KEEP = 30                 # médias ouverts gardés par personne
RESUME = 5
RUNNING = 5
DAYS = 7
NEARLY_DONE = 0.95        # au-delà, le média est vu : rien à reprendre


class ViewIn(BaseModel):
    position_seconds: float | None = Field(None, ge=0, le=1_000_000, description="position du lecteur ; absent : média seulement ouvert")


class ResumeOut(BaseModel):
    id: uuid.UUID
    title: str
    filename: str
    duration_seconds: float | None
    thumbnail_ready: bool
    clip: bool = Field(description="subclip")
    position_seconds: float | None = Field(description="où reprendre la lecture ; null : au début")
    viewed_at: datetime


class RunningOut(BaseModel):
    kind: str = Field(description="proxy, thumbnail, waveform, pivot, send ou workflow")
    label: str | None = Field(description="brique du workflow, ou stockage de destination")
    asset_id: uuid.UUID | None
    title: str | None
    progress: int | None = Field(description="0-100 ; null si inconnu")
    waiting: bool = Field(description="attend une place FFmpeg")


class DayOut(BaseModel):
    day: datetime = Field(description="début de la journée")
    count: int
    size_bytes: int


class HomeOut(BaseModel):
    resume: list[ResumeOut]
    running: list[RunningOut]
    failed: int
    processing: int
    pending: int
    done_today: int
    deposits: list[DayOut] = Field(description="du plus ancien au plus récent, subclips exclus")


@router.put("/assets/{asset_id}/view", status_code=status.HTTP_204_NO_CONTENT)
def record_view(asset_id: uuid.UUID, body: ViewIn, db: Annotated[Session, Depends(get_db)],
                principal: Annotated[Principal, Depends(get_session_principal)]) -> Response:
    """Note que la personne a ouvert ce média et, si elle est donnée, sa position de lecture (section « Reprendre »)."""
    asset, user_id = _asset_for(db, principal, asset_id, Right.READ), principal.user.id
    view = db.get(AssetView, (user_id, asset.id))
    new = view is None
    if new:
        view = AssetView(user_id=user_id, asset_id=asset.id)
        db.add(view)
    view.viewed_at = utcnow()
    if body.position_seconds is not None:
        view.position_seconds = body.position_seconds
    try:
        db.commit()
    except IntegrityError:                    # même média ouvert au même instant dans deux onglets, ou supprimé entre-temps
        db.rollback()
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    if new:
        old = db.scalars(select(AssetView.asset_id).where(AssetView.user_id == user_id)
                         .order_by(AssetView.viewed_at.desc()).offset(KEEP)).all()
        if old:
            db.execute(delete(AssetView).where(AssetView.user_id == user_id, AssetView.asset_id.in_(old)))
            db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _resume(db: Session, user_id: uuid.UUID, visible) -> list[ResumeOut]:
    rows = db.execute(select(AssetView, Asset).join(Asset, Asset.id == AssetView.asset_id)
                      .where(AssetView.user_id == user_id, *visible).order_by(AssetView.viewed_at.desc()).limit(RESUME)
                      .options(load_only(Asset.id, Asset.title, Asset.filename, Asset.duration_seconds, Asset.subclip_id))).all()
    ids = [a.id for _, a in rows]
    thumbs = set(db.scalars(select(Derivative.asset_id).where(
        Derivative.asset_id.in_(ids), Derivative.kind == DerivativeKind.THUMBNAIL,
        Derivative.status == DerivativeStatus.READY))) if ids else set()
    out = []
    for v, a in rows:
        at = v.position_seconds or None
        if at and a.duration_seconds and at >= a.duration_seconds * NEARLY_DONE:
            at = None
        out.append(ResumeOut(id=a.id, title=a.title, filename=a.filename, duration_seconds=a.duration_seconds, thumbnail_ready=a.id in thumbs,
                             clip=a.subclip_id is not None, position_seconds=at, viewed_at=v.viewed_at))
    return out


def _running(db: Session, visible) -> list[RunningOut]:
    from mam.workflows.bricks import ACTIONS
    out = []
    for d, a in db.execute(select(Derivative, Asset).join(Asset, Asset.id == Derivative.asset_id)
                           .where(Derivative.status == DerivativeStatus.PROCESSING, Derivative.removed_at.is_(None), *visible)
                           .order_by(Derivative.waiting, Derivative.updated_at.desc()).limit(RUNNING)
                           .options(load_only(Asset.id, Asset.title))):
        out.append(RunningOut(kind=d.kind.value, label=None, asset_id=a.id, title=a.title, progress=d.progress, waiting=d.waiting))
    for j, a, storage in db.execute(select(SendJob, Asset, Storage.name).join(Asset, Asset.id == SendJob.asset_id)
                                    .join(Storage, Storage.id == SendJob.storage_id).where(SendJob.status == "processing", *visible)
                                    .order_by(SendJob.created_at.desc()).limit(RUNNING).options(load_only(Asset.id, Asset.title))):
        out.append(RunningOut(kind="send", label=storage, asset_id=a.id, title=j.clip_title or a.title, progress=j.progress, waiting=False))
    for progress, brick, a in db.execute(select(WorkflowMediaJob.progress, WorkflowStep.brick, Asset)
                                         .join(Asset, Asset.id == WorkflowMediaJob.asset_id)
                                         .outerjoin(WorkflowStep, WorkflowStep.id == WorkflowMediaJob.step_id)
                                         .where(WorkflowMediaJob.status == "processing", *visible)
                                         .order_by(WorkflowMediaJob.created_at.desc()).limit(RUNNING).options(load_only(Asset.id, Asset.title))):
        known = ACTIONS.get(brick)
        out.append(RunningOut(kind="workflow", label=known[0].label if known else None, asset_id=a.id, title=a.title,
                              progress=progress, waiting=False))
    out.sort(key=lambda r: (r.waiting, -(r.progress or 0)))
    return out[:RUNNING]


def _counts(db: Session, visible, today: datetime) -> dict[str, int]:
    """Jobs, envois et traitements de workflow par état ; « terminés » depuis le début de la journée. Les traitements de
    workflow en échec ou terminés ne comptent pas : la page Workflows montre le résultat du workflow entier."""
    out = {"failed": 0, "processing": 0, "pending": 0, "done_today": 0}
    names = {DerivativeStatus.FAILED: "failed", DerivativeStatus.PROCESSING: "processing", DerivativeStatus.PENDING: "pending"}
    for state, n in db.execute(select(Derivative.status, func.count()).join(Asset, Asset.id == Derivative.asset_id)
                               .where(Derivative.status.in_(list(names)), Derivative.removed_at.is_(None), *visible).group_by(Derivative.status)):
        out[names[state]] += n
    out["done_today"] += db.scalar(select(func.count()).select_from(Derivative).join(Asset, Asset.id == Derivative.asset_id).where(
        Derivative.status == DerivativeStatus.READY, Derivative.removed_at.is_(None), Derivative.updated_at >= today, *visible)) or 0
    for model, states in ((SendJob, ("failed", "processing", "pending")), (WorkflowMediaJob, ("processing", "pending"))):
        for state, n in db.execute(select(model.status, func.count()).join(Asset, Asset.id == model.asset_id)
                                   .where(model.status.in_(states), *visible).group_by(model.status)):
            out[state] += n
    out["done_today"] += db.scalar(select(func.count()).select_from(SendJob).join(Asset, Asset.id == SendJob.asset_id).where(
        SendJob.status == "done", SendJob.finished_at >= today, *visible)) or 0
    return out


def _deposits(db: Session, visible, today: datetime) -> list[DayOut]:
    starts = [today - timedelta(days=n) for n in range(DAYS - 1, -1, -1)]
    bucket = case(*((Asset.created_at >= start, i) for i, start in reversed(list(enumerate(starts)))), else_=0).label("bucket")
    days = select(bucket, Asset.size_bytes).where(Asset.created_at >= starts[0], Asset.subclip_id.is_(None), *visible).subquery()
    found = {i: (n, int(size or 0)) for i, n, size in
             db.execute(select(days.c.bucket, func.count(), func.sum(days.c.size_bytes)).group_by(days.c.bucket))}
    return [DayOut(day=start, count=found.get(i, (0, 0))[0], size_bytes=found.get(i, (0, 0))[1]) for i, start in enumerate(starts)]


@router.get("/home", response_model=HomeOut)
def home(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(get_session_principal)],
         tz: Annotated[int, Query(ge=-840, le=840, description="décalage horaire en minutes : UTC moins heure locale (« getTimezoneOffset » du navigateur)")] = 0) -> HomeOut:
    """Contenu de l'accueil pour la personne connectée, limité aux médias qu'elle peut lire."""
    readable = None if principal.user.is_admin else readable_folder_ids(db, principal)
    visible = [] if readable is None else [in_folders(db, Asset.folder_id, readable)]
    shift = timedelta(minutes=tz)
    today = (utcnow() - shift).replace(hour=0, minute=0, second=0, microsecond=0) + shift
    return HomeOut(resume=_resume(db, principal.user.id, visible), running=_running(db, visible),
                   deposits=_deposits(db, visible, today), **_counts(db, visible, today))
