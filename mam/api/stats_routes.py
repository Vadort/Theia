"""Statistiques d'activité (mam.activity_stats) et passages à l'antenne lus dans les journaux du playout (mam.airlog)."""
import csv
import io
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from mam import activity_stats, airlog
from mam.api.asset_routes import _asset_for
from mam.api.deps import audit_event, get_db, require_capability, require_scope
from mam.api.uploads import MULTIPART_OVERHEAD
from mam.auth import Principal
from mam.models import AirEvent, AppSetting, Asset, Storage
from mam.permissions import Right

router = APIRouter(tags=["stats"])


class Amount(BaseModel):
    count: int
    seconds: float
    bytes: int


class ActivityRow(BaseModel):
    month: str = Field(description="AAAA-MM")
    folder: str = Field(description="dossier de premier niveau")
    ingested: Amount
    delivered: Amount
    stored: Amount = Field(description="médias présents au dernier relevé du mois")


class ActivityOut(BaseModel):
    months: list[str]
    folders: list[str]
    rows: list[ActivityRow]
    stock_since: date | None = Field(description="premier relevé du stock dans cette période (il n'existe pas d'historique avant la mise en service)")


@router.get("/stats/activity", response_model=ActivityOut)
def activity(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(require_capability("stats.view"))],
             months: Annotated[int, Query(ge=1, le=60)] = 12) -> dict:
    """Heures ingérées, livrées et stockées, par mois et par dossier de premier niveau. Mis à jour toutes les 10 minutes."""
    return activity_stats.report(db, months)


# --- Journal de diffusion ------------------------------------------------------------------------------------------

class AirEventOut(BaseModel):
    id: uuid.UUID
    channel: str
    house_id: str | None
    title: str | None
    started_at: datetime
    duration: float | None
    status: Literal["aired", "partial", "failed"]
    asset_id: uuid.UUID | None


class AirSummary(BaseModel):
    count: int = Field(description="passages à l'antenne, entiers ou partiels")
    seconds: float
    first: datetime | None
    last: datetime | None
    items: list[AirEventOut] = Field(description="les plus récents d'abord, 200 au plus")


def _event(e: AirEvent) -> AirEventOut:
    return AirEventOut(id=e.id, channel=e.channel, house_id=e.house_id, title=e.title, started_at=e.started_at, duration=e.duration,
                       status=e.status, asset_id=e.asset_id)


@router.get("/assets/{asset_id}/air-events", response_model=AirSummary)
def asset_air_events(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                     principal: Annotated[Principal, Depends(require_scope("read"))]) -> AirSummary:
    """Passages à l'antenne de ce média."""
    asset = _asset_for(db, principal, asset_id, Right.READ)
    n, seconds, first, last = db.execute(select(func.count(), func.sum(AirEvent.duration), func.min(AirEvent.started_at), func.max(AirEvent.started_at))
                                         .where(AirEvent.asset_id == asset.id, AirEvent.status != "failed")).one()
    items = db.scalars(select(AirEvent).where(AirEvent.asset_id == asset.id).order_by(AirEvent.started_at.desc()).limit(200))
    return AirSummary(count=n, seconds=float(seconds or 0), first=first, last=last, items=[_event(e) for e in items])


class AirMedia(BaseModel):
    asset_id: uuid.UUID | None
    code: str | None
    title: str
    house_id: str | None
    channel: str
    count: int
    seconds: float
    first: datetime
    last: datetime


class AirReport(BaseModel):
    total: int = Field(description="passages de la période")
    unknown: int = Field(description="passages sans média reconnu dans Theia")
    failed: int
    items: list[AirMedia]


def _report(db: Session, start: date, end: date, limit: int | None) -> AirReport:
    if end < start or (end - start).days > 3660:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "période incorrecte")
    zone = activity_stats.local_zone(db)
    span = (AirEvent.started_at >= datetime.combine(start, time(), zone).astimezone(timezone.utc),
            AirEvent.started_at < datetime.combine(end + timedelta(days=1), time(), zone).astimezone(timezone.utc))
    aired = (*span, AirEvent.status != "failed")
    total = db.scalar(select(func.count()).select_from(AirEvent).where(*aired))
    unknown = db.scalar(select(func.count()).select_from(AirEvent).where(*aired, AirEvent.asset_id.is_(None)))
    failed = db.scalar(select(func.count()).select_from(AirEvent).where(*span, AirEvent.status == "failed"))
    n = func.count().label("n")
    query = (select(AirEvent.asset_id, Asset.code, func.coalesce(Asset.title, func.max(AirEvent.title), func.max(AirEvent.house_id)), func.max(AirEvent.house_id),
                    AirEvent.channel, n, func.sum(func.coalesce(AirEvent.duration, 0.0)), func.min(AirEvent.started_at), func.max(AirEvent.started_at))
             .join(Asset, Asset.id == AirEvent.asset_id, isouter=True).where(*aired)
             .group_by(AirEvent.asset_id, Asset.code, Asset.title, func.coalesce(Asset.code, AirEvent.house_id, AirEvent.title), AirEvent.channel)
             .order_by(n.desc(), func.max(AirEvent.started_at).desc()))
    rows = db.execute(query.limit(limit) if limit else query).all()
    keys = ("asset_id", "code", "title", "house_id", "channel", "count", "seconds", "first", "last")
    return AirReport(total=total, unknown=unknown, failed=failed, items=[AirMedia(**dict(zip(keys, r))) for r in rows])


@router.get("/air-events/report", response_model=AirReport)
def air_report(start: date, end: date, db: Annotated[Session, Depends(get_db)],
               principal: Annotated[Principal, Depends(require_capability("stats.view"))]) -> AirReport:
    """Nombre de passages et durée diffusée par média et par chaîne, les plus diffusés d'abord (500 au plus)."""
    return _report(db, start, end, 500)


@router.get("/air-events/report.csv", response_class=Response)
def air_report_csv(start: date, end: date, db: Annotated[Session, Depends(get_db)],
                   principal: Annotated[Principal, Depends(require_capability("stats.view"))]) -> Response:
    """Le même rapport, complet, en CSV (déclarations de droits, tableur)."""
    zone = activity_stats.local_zone(db)

    def safe(text) -> str:                       # un tableur exécuterait un titre commençant par « = »
        text = str(text or "")
        return f"'{text}" if text[:1] in "=+-@\t\r" and text else text

    def local(at: datetime) -> str:
        return (at if at.tzinfo else at.replace(tzinfo=ZoneInfo("UTC"))).astimezone(zone).strftime("%Y-%m-%d %H:%M:%S")
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["ID Theia", "Titre", "Identifiant playout", "Chaîne", "Passages", "Durée diffusée (s)", "Premier passage", "Dernier passage"])
    for r in _report(db, start, end, None).items:
        w.writerow([r.code or "", safe(r.title), safe(r.house_id), safe(r.channel), r.count, round(r.seconds, 2), local(r.first), local(r.last)])
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="diffusion_{start}_{end}.csv"', "Cache-Control": "no-store"})


class AirImportOut(BaseModel):
    read: int
    added: int
    matched: int = Field(description="nouveaux passages rattachés à un média")
    skipped: int = Field(description="lignes sans heure, ou sans identifiant ni titre")


@router.post("/air-events/import", response_model=AirImportOut, max_body_size=airlog.MAX_BYTES + MULTIPART_OVERHEAD)
def import_air_log(file: Annotated[UploadFile, File()], db: Annotated[Session, Depends(get_db)],
                   principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> dict:
    """Lit un journal de diffusion (CSV, texte à colonnes ou XML). Le relire n'ajoute rien en double."""
    data = file.file.read(airlog.MAX_BYTES + 1)
    if len(data) > airlog.MAX_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "journal trop gros (32 Mo au plus)")
    try:
        result = airlog.import_log(db, data, file.filename or "journal", airlog.get_config(db))
    except airlog.AirlogError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
    audit_event(db, "airlog_imported", user_id=str(principal.user.id), target_type="settings", target_id=airlog.SETTING_KEY, **result)
    return result


class AirlogIn(BaseModel):
    enabled: bool = False
    storage_id: uuid.UUID | None = None
    path: str = Field("", max_length=500, description="dossier du stockage où le playout dépose ses journaux")
    channel: str = Field("Antenne", min_length=1, max_length=100, description="chaîne, quand le journal ne la donne pas")
    timezone: str = Field("Europe/Paris", max_length=64)
    columns: dict[Literal["date", "start", "duration", "end", "house_id", "title", "channel", "status"], str] = Field(
        default_factory=dict, description="nom des colonnes du journal ; vide : reconnues toutes seules")

    @field_validator("columns")
    @classmethod
    def _columns(cls, value: dict) -> dict:
        return {k: v.strip()[:100] for k, v in value.items() if v.strip()}


class AirlogStorage(BaseModel):
    id: uuid.UUID
    name: str


class AirlogOut(AirlogIn):
    error: str | None = None
    last_at: datetime | None = None
    last_added: int | None = None
    storages: list[AirlogStorage]


def _airlog_out(db: Session) -> AirlogOut:
    state = airlog.get_state(db)
    return AirlogOut(**airlog.get_config(db), **{k: state.get(k) for k in ("error", "last_at", "last_added")},
                     storages=[AirlogStorage(id=s.id, name=s.name) for s in db.scalars(select(Storage).where(Storage.enabled.is_(True)).order_by(Storage.name))])


@router.get("/settings/airlog", response_model=AirlogOut)
def get_airlog(db: Annotated[Session, Depends(get_db)],
               principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> AirlogOut:
    """Lecture automatique des journaux de diffusion du playout."""
    return _airlog_out(db)


@router.put("/settings/airlog", response_model=AirlogOut)
def put_airlog(body: AirlogIn, db: Annotated[Session, Depends(get_db)],
               principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> AirlogOut:
    """Enregistre les réglages ; le dossier est relu dans la minute."""
    from mam.storages.spec import SpecError, validate_subdir

    def bad(field: str, msg: str) -> HTTPException:
        return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, [{"loc": ["body", field], "type": "value_error", "msg": msg}])
    path = body.path.strip().strip("/")
    try:
        path = validate_subdir(path, "path") if path else ""
    except SpecError as exc:
        raise bad("path", str(exc)) from None
    try:
        ZoneInfo(body.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise bad("timezone", "fuseau horaire inconnu (ex. Europe/Paris)") from None
    if body.enabled and (body.storage_id is None or db.get(Storage, body.storage_id) is None):
        raise bad("storage_id", "choisissez le stockage où le playout dépose ses journaux")
    if body.enabled and not path:
        raise bad("path", "dossier obligatoire")
    value = {**body.model_dump(mode="json"), "path": path}
    row = db.get(AppSetting, airlog.SETTING_KEY)
    if row is None:
        db.add(AppSetting(key=airlog.SETTING_KEY, value=value, updated_by=principal.user.id))
    else:
        row.value, row.updated_by = value, principal.user.id
    # Réglages changés : tous les journaux sont relus (les passages déjà connus ne sont pas ajoutés en double).
    if state := db.get(AppSetting, airlog.STATE_KEY):
        state.value = {**state.value, "files": {}, "error": None}
    db.commit()
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=airlog.SETTING_KEY, enabled=body.enabled)
    return _airlog_out(db)
