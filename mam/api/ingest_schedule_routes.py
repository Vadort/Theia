"""Planification des enregistrements SRT (page Ingest) : créneaux, répétitions, marges, conflits, annulation.

Droits : « Ingest : enregistrer » (`ingest.record`) et dépôt sur le dossier où le média sera créé (celui de la
planification, sinon celui de la source) ; la source doit être visible (lecture de son dossier). Le service
d'enregistrement relit les planifications toutes les quelques secondes (mam.ingest.recorder.load_schedules).
"""
import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from mam.api.asset_routes import MetadataIn, MetadataItemIn
from mam.api.deps import audit_event, check_capability, get_db, has_capability, require_capability, require_scope
from mam.api.ingest_routes import _rights, field_error
from mam.auth import Principal
from mam.ingest import schedule as sched
from mam.ingest.connectors import get_connector
from mam.models import Folder, IngestRecording, IngestSchedule, IngestSource
from mam.permissions import Right

log = logging.getLogger("mam.api.ingest")
router = APIRouter(prefix="/ingest", tags=["ingest"])
MAX_WINDOW = timedelta(days=62)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ScheduleIn(BaseModel):
    source_id: uuid.UUID
    title: str = Field(min_length=1, max_length=200)
    starts_at: datetime = Field(description="début du premier créneau (avec fuseau)")
    ends_at: datetime
    timezone: str = Field("UTC", max_length=64, description="fuseau de saisie (IANA, ex. Europe/Paris) : les répétitions gardent l'heure locale")
    repeat: str = Field("none", description="none | daily | weekdays | weekly")
    repeat_days: list[int] = Field(default_factory=list, max_length=7, description="weekly : 0 = lundi … 6 = dimanche")
    repeat_until: date | None = Field(None, description="dernier jour (inclus) ; sans fin si absent")
    pre_roll_seconds: int = Field(0, ge=0, le=sched.MAX_MARGIN_SECONDS)
    post_roll_seconds: int = Field(0, ge=0, le=sched.MAX_MARGIN_SECONDS)
    folder_id: uuid.UUID | None = Field(None, description="dossier du média créé (défaut : celui de la source)")
    custom_metadata: list[MetadataItemIn] = Field(default_factory=list, max_length=50)

    @field_validator("title")
    @classmethod
    def _title(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("titre obligatoire")
        return v

    @field_validator("starts_at", "ends_at")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("date avec fuseau attendue (ex. 2026-12-07T13:00:00+01:00)")
        return v.astimezone(timezone.utc)

    @field_validator("custom_metadata")
    @classmethod
    def _meta(cls, items: list[MetadataItemIn]) -> list[MetadataItemIn]:
        return MetadataIn(items=items).items          # clés uniques (casse ignorée), mêmes règles que la fiche

    def rule(self, skipped=()) -> sched.Rule:
        return sched.Rule(starts_at=self.starts_at, ends_at=self.ends_at, timezone=self.timezone, repeat=self.repeat,
                          repeat_days=tuple(sorted(set(self.repeat_days))), repeat_until=self.repeat_until,
                          pre_roll_seconds=self.pre_roll_seconds, post_roll_seconds=self.post_roll_seconds,
                          skipped=frozenset(skipped))


class ScheduleOut(BaseModel):
    id: uuid.UUID
    source_id: uuid.UUID
    source_name: str
    title: str
    starts_at: datetime
    ends_at: datetime
    timezone: str
    repeat: str
    repeat_days: list[int]
    repeat_until: date | None
    pre_roll_seconds: int
    post_roll_seconds: int
    folder_id: uuid.UUID | None
    custom_metadata: list[dict]
    can_edit: bool


class OccurrenceOut(BaseModel):
    schedule_id: uuid.UUID
    source_id: uuid.UUID
    title: str
    start: datetime
    end: datetime
    record_from: datetime = Field(description="début de l'enregistrement (marge avant comprise)")
    record_until: datetime = Field(description="fin de l'enregistrement (marge après comprise)")
    state: str = Field(description="planned | waiting (créneau en cours, pas encore de flux) | recording | done | failed | "
                                   "missed (créneau passé sans flux) | skipped (annulé)")
    recording_ids: list[uuid.UUID]
    repeat: str


class SchedulesOut(BaseModel):
    items: list[ScheduleOut]
    occurrences: list[OccurrenceOut]


class SkipIn(BaseModel):
    occurrence_start: datetime


def _out(s: IngestSchedule, source: IngestSource, can_edit: bool) -> ScheduleOut:
    return ScheduleOut(id=s.id, source_id=s.source_id, source_name=source.name, title=s.title,
                       starts_at=sched.aware(s.starts_at), ends_at=sched.aware(s.ends_at), timezone=s.timezone,
                       repeat=s.repeat, repeat_days=list(s.repeat_days or []), repeat_until=s.repeat_until,
                       pre_roll_seconds=s.pre_roll_seconds, post_roll_seconds=s.post_roll_seconds, folder_id=s.folder_id,
                       custom_metadata=list(s.custom_metadata or []), can_edit=can_edit)


def _source_for(db: Session, principal: Principal, source_id: uuid.UUID) -> IngestSource:
    source = db.get(IngestSource, source_id)
    if source is None or not (has_capability(db, principal, "ingest.manage") or Right.READ in _rights(db, principal)(source.folder_id)):
        raise field_error(["source_id"], "source introuvable", 404)
    if not get_connector(source.protocol).gated:
        raise field_error(["source_id"], "planification disponible pour les sources SRT seulement", 409)
    return source


def _check_folder(db: Session, principal: Principal, source: IngestSource, folder_id: uuid.UUID | None) -> None:
    target = folder_id or source.folder_id
    if db.get(Folder, target) is None:
        raise field_error(["folder_id"], "dossier introuvable")
    if Right.UPLOAD not in _rights(db, principal)(target):
        audit_event(db, "access_denied", user_id=str(principal.user.id), target_type="ingest_source",
                    target_id=str(source.id), reason="ingest_schedule_without_upload")
        raise field_error(["folder_id"], "droit de dépôt requis sur le dossier du média", 403)


def _validate(db: Session, body: ScheduleIn, current: IngestSchedule | None) -> sched.Rule:
    rule = body.rule(current.skipped or () if current else ())
    try:
        sched.validate(rule, utcnow())
    except ValueError as exc:
        field = ("timezone" if "fuseau" in str(exc) else "repeat_days" if "jour de la semaine" in str(exc)
                 else "repeat_until" if "répétition" in str(exc) else "pre_roll_seconds" if "marge" in str(exc) else "ends_at")
        raise field_error([field], str(exc)) from exc
    # Une source n'enregistre qu'un flux à la fois : aucun créneau ne doit en chevaucher un autre (marges comprises).
    for other in db.scalars(select(IngestSchedule).where(IngestSchedule.source_id == body.source_id)):
        if current is not None and other.id == current.id:
            continue
        hit = sched.overlaps(rule, sched.Rule.of(other))
        if hit:
            raise field_error(["starts_at"], f"créneau occupé sur cette source : « {other.title} » chevauche le créneau du "
                                             f"{hit[0]:%d/%m/%Y à %H:%M} UTC (marges comprises)", 409)
    return rule


@router.get("/schedules", response_model=SchedulesOut, summary="Planifications et créneaux d'une plage horaire")
def list_schedules(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(require_scope("read"))],
                   since: Annotated[datetime, Query(description="début de la plage")],
                   until: Annotated[datetime, Query(description="fin de la plage (62 jours au plus)")]) -> SchedulesOut:
    """Planifications des sources visibles et leurs créneaux qui chevauchent [since, until[, avec leur état :
    planifié, en attente du flux, en cours, terminé, en échec, manqué (aucun flux pendant le créneau) ou annulé.
    Droit « Ingest : voir » requis."""
    check_capability(db, principal, "ingest.view")
    since, until = sched.aware(since), sched.aware(until)
    if until <= since or until - since > MAX_WINDOW:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "plage invalide : « until » après « since », 62 jours au plus")
    rights = _rights(db, principal)
    manager = has_capability(db, principal, "ingest.manage")
    record = has_capability(db, principal, "ingest.record")
    sources = {s.id: s for s in db.scalars(select(IngestSource)) if manager or Right.READ in rights(s.folder_id)}
    schedules = [x for x in db.scalars(select(IngestSchedule).order_by(IngestSchedule.starts_at)) if x.source_id in sources]
    recs: dict[tuple, list[IngestRecording]] = {}
    if schedules:
        for r in db.scalars(select(IngestRecording).where(IngestRecording.schedule_id.in_([x.id for x in schedules]),
                                                          IngestRecording.occurrence_start >= since - timedelta(days=1))):
            recs.setdefault((r.schedule_id, sched.iso(r.occurrence_start)), []).append(r)
    now = utcnow()
    occurrences = []
    for x in schedules:
        try:
            rule = sched.Rule.of(x)
            slots = list(sched.occurrences(rule, since, until, with_skipped=True))
        except ValueError:
            continue
        for start, end in slots:
            key = sched.iso(start)
            linked = recs.get((x.id, key), [])
            statuses = {r.status for r in linked}
            if key in rule.skipped and not linked:
                state = "skipped"
            elif "receiving" in statuses:
                state = "recording"
            elif statuses & {"finalizing", "completed"}:
                state = "done"
            elif "failed" in statuses:
                state = "failed"
            elif now < start - rule.pre:
                state = "planned"
            elif now < end + rule.post:
                state = "skipped" if key in rule.skipped else "waiting"
            else:
                state = "missed"
            occurrences.append(OccurrenceOut(schedule_id=x.id, source_id=x.source_id, title=x.title, start=start, end=end,
                                             record_from=start - rule.pre, record_until=end + rule.post, state=state,
                                             recording_ids=[r.id for r in linked], repeat=x.repeat))
    items = [_out(x, sources[x.source_id], record and Right.UPLOAD in rights(x.folder_id or sources[x.source_id].folder_id))
             for x in schedules]
    return SchedulesOut(items=items, occurrences=occurrences)


@router.post("/schedules", response_model=ScheduleOut, status_code=status.HTTP_201_CREATED, summary="Planifier un enregistrement")
def create_schedule(body: ScheduleIn, db: Annotated[Session, Depends(get_db)],
                    principal: Annotated[Principal, Depends(require_capability("ingest.record"))]) -> ScheduleOut:
    """Planifie un enregistrement (une fois ou répété) sur une source SRT. 409 si un créneau de la même source le
    chevauche (marges comprises) ; 422 pour une saisie invalide (message par champ) ; 403 sans droit de dépôt sur le
    dossier du média (audité). Audit `ingest_schedule_created`."""
    source = _source_for(db, principal, body.source_id)
    _check_folder(db, principal, source, body.folder_id)
    _validate(db, body, None)
    x = IngestSchedule(source_id=source.id, title=body.title, starts_at=body.starts_at, ends_at=body.ends_at,
                       timezone=body.timezone, repeat=body.repeat, repeat_days=sorted(set(body.repeat_days)),
                       repeat_until=body.repeat_until, pre_roll_seconds=body.pre_roll_seconds,
                       post_roll_seconds=body.post_roll_seconds, folder_id=body.folder_id,
                       custom_metadata=[i.model_dump() for i in body.custom_metadata] or None, skipped=[],
                       created_by=principal.user.id)
    db.add(x)
    db.commit()
    db.refresh(x)
    audit_event(db, "ingest_schedule_created", user_id=str(principal.user.id), target_type="ingest_schedule",
                target_id=str(x.id), source_id=str(source.id), title=x.title, starts_at=sched.iso(x.starts_at), repeat=x.repeat)
    return _out(x, source, True)


def _schedule_for(db: Session, principal: Principal, schedule_id: uuid.UUID) -> tuple[IngestSchedule, IngestSource]:
    x = db.get(IngestSchedule, schedule_id)
    if x is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "planification introuvable")
    try:
        source = _source_for(db, principal, x.source_id)
    except HTTPException:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "planification introuvable") from None
    _check_folder(db, principal, source, x.folder_id)
    return x, source


@router.put("/schedules/{schedule_id}", response_model=ScheduleOut, summary="Modifier une planification")
def update_schedule(schedule_id: uuid.UUID, body: ScheduleIn, db: Annotated[Session, Depends(get_db)],
                    principal: Annotated[Principal, Depends(require_capability("ingest.record"))]) -> ScheduleOut:
    """Remplace la planification (mêmes contrôles qu'à la création). Un créneau en cours dont le début change est
    terminé et le nouveau créneau enregistré à part. Audit `ingest_schedule_updated`."""
    x, _ = _schedule_for(db, principal, schedule_id)
    source = _source_for(db, principal, body.source_id)
    _check_folder(db, principal, source, body.folder_id)
    _validate(db, body, x)
    x.source_id, x.title, x.starts_at, x.ends_at, x.timezone = source.id, body.title, body.starts_at, body.ends_at, body.timezone
    x.repeat, x.repeat_days, x.repeat_until = body.repeat, sorted(set(body.repeat_days)), body.repeat_until
    x.pre_roll_seconds, x.post_roll_seconds, x.folder_id = body.pre_roll_seconds, body.post_roll_seconds, body.folder_id
    x.custom_metadata = [i.model_dump() for i in body.custom_metadata] or None
    db.commit()
    db.refresh(x)
    audit_event(db, "ingest_schedule_updated", user_id=str(principal.user.id), target_type="ingest_schedule",
                target_id=str(x.id), title=x.title, starts_at=sched.iso(x.starts_at), repeat=x.repeat)
    return _out(x, source, True)


@router.delete("/schedules/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Supprimer une planification")
def delete_schedule(schedule_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                    principal: Annotated[Principal, Depends(require_capability("ingest.record"))]) -> Response:
    """Supprime la planification et toutes ses occurrences à venir. Un enregistrement en cours pour elle se termine
    (envoyé dans la médiathèque). Les médias déjà enregistrés sont conservés. Audit `ingest_schedule_deleted`."""
    x, _ = _schedule_for(db, principal, schedule_id)
    title = x.title
    db.delete(x)
    db.commit()
    audit_event(db, "ingest_schedule_deleted", user_id=str(principal.user.id), target_type="ingest_schedule",
                target_id=str(schedule_id), title=title)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def skip_occurrence(db: Session, x: IngestSchedule, start: datetime) -> bool:
    """Annule une occurrence (ajoutée à `skipped`) ; False si ce n'est pas une occurrence de la planification."""
    rule = sched.Rule.of(x)
    start = sched.aware(start)
    key = sched.iso(start)
    if not any(sched.iso(s) == key for s, _ in sched.occurrences(rule, start - timedelta(seconds=1), start + timedelta(seconds=1), with_skipped=True)):
        return False
    if key not in (x.skipped or []):
        x.skipped = [*(x.skipped or []), key]
    return True


@router.post("/schedules/{schedule_id}/skip", response_model=ScheduleOut, summary="Annuler une occurrence")
def skip_schedule_occurrence(schedule_id: uuid.UUID, body: SkipIn, db: Annotated[Session, Depends(get_db)],
                             principal: Annotated[Principal, Depends(require_capability("ingest.record"))]) -> ScheduleOut:
    """Annule une seule occurrence d'une planification (les autres restent prévues) ; en cours, son enregistrement
    se termine. 422 si la date n'est pas une occurrence. Audit `ingest_schedule_skipped`."""
    x, source = _schedule_for(db, principal, schedule_id)
    if not skip_occurrence(db, x, body.occurrence_start):
        raise field_error(["occurrence_start"], "aucune occurrence de cette planification à cette date")
    db.commit()
    db.refresh(x)
    audit_event(db, "ingest_schedule_skipped", user_id=str(principal.user.id), target_type="ingest_schedule",
                target_id=str(x.id), occurrence_start=sched.iso(body.occurrence_start))
    return _out(x, source, True)


def active_schedule(db: Session, source_id: uuid.UUID, now: datetime | None = None) -> tuple[IngestSchedule, datetime, datetime] | None:
    """Créneau planifié en cours sur une source (non annulé), marges comprises."""
    now = now or utcnow()
    for x in db.scalars(select(IngestSchedule).where(IngestSchedule.source_id == source_id)):
        try:
            occ = sched.active(sched.Rule.of(x), now)
        except ValueError:
            continue
        if occ:
            return x, occ[0], occ[1]
    return None
