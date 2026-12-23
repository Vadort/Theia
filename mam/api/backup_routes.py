"""Sauvegardes de la base (Paramètres) : réglages, lancement, historique, suppression ; état de la réplique.

Réservé aux administrateurs connectés : un dump contient tous les comptes et toutes les métadonnées. Le travail est fait
par le service transcoder (mam.dbbackup) ; l'API n'écrit que des demandes en base."""
import uuid
from datetime import datetime
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from mam import dbbackup
from mam.api.deps import audit_event, get_db, require_admin
from mam.api.ingest_routes import field_error
from mam.auth import Principal
from mam.models import AppSetting, DbBackup, Storage

router = APIRouter(prefix="/settings/db-backup", tags=["settings"])
Admin = Annotated[Principal, Depends(require_admin)]
Db = Annotated[Session, Depends(get_db)]


class BackupConfig(BaseModel):
    local: bool = Field(True, description="copie planifiée sur la machine locale (volume DB_PGSQL, dossier BACKUP), en plus de la destination")
    enabled: bool = Field(False, description="sauvegardes planifiées vers la destination actives")
    mode: Literal["daily", "hours"] = Field("daily", description="certains jours à heure fixe, ou toutes les N heures")
    time: str = Field("02:30", pattern=r"^([01]\d|2[0-3]):[0-5]\d$", description="heure (HH:MM), mode « daily »")
    days: list[Annotated[int, Field(ge=0, le=6)]] = Field(default=[0, 1, 2, 3, 4, 5, 6], max_length=7,
                                                          description="jours, 0 = lundi, mode « daily »")
    every_hours: Literal[1, 2, 3, 4, 6, 8, 12] = Field(6, description="mode « hours »")
    timezone: str = Field("Europe/Paris", max_length=64)
    keep: int = Field(14, ge=1, le=1000, description="sauvegardes planifiées gardées sur la destination")
    destination: Literal["storage", "target"] = Field("storage", description="stockage SMB/NFS monté, ou destination (SFTP, FTPS, FTP, S3)")
    storage_id: uuid.UUID | None = None
    target_id: str | None = Field(None, max_length=64)
    folder: str = Field("theia-sauvegardes", max_length=500, description="dossier, relatif au stockage ou à la destination")


class Choice(BaseModel):
    id: str
    name: str


class BackupOut(BaseModel):
    id: uuid.UUID
    origin: str
    status: str = Field(description="pending | running | done | failed | deleting | deleted")
    destination_name: str
    path: str | None
    size: int | None
    tables: int | None
    sha256: str | None
    error: str | None
    created_at: datetime
    finished_at: datetime | None


class ReplicaOut(BaseModel):
    connected: bool
    lag_bytes: int | None
    lag_seconds: float | None
    on_replica: bool = Field(description="la base principale est sur le worker (après une bascule)")


class DbBackupOut(BaseModel):
    config: BackupConfig
    next_at: datetime | None
    storages: list[Choice] = Field(description="stockages SMB/NFS en écriture")
    targets: list[Choice]
    backups: list[BackupOut]
    replica: ReplicaOut | None = Field(description="null : pas de réplique")


def _storages(db: Session) -> list[Storage]:
    return [s for s in db.scalars(select(Storage).where(Storage.enabled.is_(True), Storage.read_only.is_(False))
                                  .order_by(Storage.name)) if not s.is_playout]


def _out(db: Session) -> DbBackupOut:
    from mam.workflows.transfer import get_targets, label
    cfg = dbbackup.get_config(db)
    rows = db.scalars(select(DbBackup).where(DbBackup.status != "deleted").order_by(DbBackup.created_at.desc()).limit(50))
    return DbBackupOut(config=BackupConfig(**{k: v for k, v in cfg.items() if k in BackupConfig.model_fields}),
                       next_at=dbbackup.next_slot(cfg, dbbackup.utcnow()),
                       storages=[Choice(id=str(s.id), name=s.name) for s in _storages(db)],
                       targets=[Choice(id=t["id"], name=label(t)) for t in get_targets(db)],
                       backups=[BackupOut.model_validate(r, from_attributes=True) for r in rows],
                       replica=dbbackup.replica_status(db))


@router.get("", response_model=DbBackupOut)
def get_db_backup(db: Db, principal: Admin) -> DbBackupOut:
    """Réglages, prochaines sauvegardes, historique et état de la réplique."""
    return _out(db)


@router.put("", response_model=DbBackupOut)
def put_db_backup(body: BackupConfig, db: Db, principal: Admin) -> DbBackupOut:
    """Enregistre la planification et la destination des sauvegardes."""
    from mam.storages.spec import SpecError, validate_subdir
    from mam.workflows.transfer import get_target
    try:
        ZoneInfo(body.timezone)
    except Exception:
        raise field_error(["timezone"], "fuseau horaire inconnu (ex. Europe/Paris)") from None
    if (body.enabled or body.local) and body.mode == "daily" and not body.days:
        raise field_error(["days"], "choisissez au moins un jour")
    folder = body.folder.strip().strip("/")
    try:
        folder = validate_subdir(folder, "folder") if folder else ""
    except SpecError as exc:
        raise field_error(["folder"], str(exc)) from None
    value = {**body.model_dump(mode="json"), "folder": folder, "days": sorted(set(body.days))}
    if body.destination == "storage":
        value["target_id"] = None
        if not folder:
            raise field_error(["folder"], "dossier requis sur un stockage (il est retiré de l'indexation des médias)")
        if (body.storage_id or body.enabled) and body.storage_id not in {s.id for s in _storages(db)}:
            raise field_error(["storage_id"], "choisissez un stockage SMB/NFS en lecture et écriture")
        from mam.workflows.triggers import watch_dirs
        if body.storage_id and any(dbbackup.folders_overlap(folder, d) for d in watch_dirs(db, body.storage_id)):
            raise field_error(["folder"], "ce dossier est surveillé par un workflow (Watch folder) : choisissez-en un autre")
    else:
        value["storage_id"] = None
        if (body.target_id or body.enabled) and get_target(db, body.target_id or "") is None:
            raise field_error(["target_id"], "choisissez une destination enregistrée (Paramètres → Destinations)")
    old = dbbackup.get_config(db)
    schedule = ("enabled", "local", "mode", "time", "days", "every_hours", "timezone")
    # Créneaux antérieurs au réglage : pas rattrapés (activer à 14 h ne lance pas la sauvegarde de 2 h).
    same = all(old[k] == value[k] for k in schedule) and old.get("since")
    value["since"] = old["since"] if same else dbbackup.utcnow().isoformat()
    row = db.get(AppSetting, dbbackup.SETTING_KEY)
    if row is None:
        db.add(AppSetting(key=dbbackup.SETTING_KEY, value=value, updated_by=principal.user.id))
    else:
        row.value, row.updated_by = value, principal.user.id
    db.commit()
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=dbbackup.SETTING_KEY,
                enabled=body.enabled, local=body.local, destination=body.destination, keep=body.keep)
    return _out(db)


@router.post("/run", response_model=DbBackupOut, status_code=202, responses={409: {"description": "destination absente, ou sauvegarde déjà en cours"}})
def run_db_backup(db: Db, principal: Admin) -> DbBackupOut:
    """Demande une sauvegarde immédiate : machine locale (si active) et destination enregistrée."""
    cfg = dbbackup.get_config(db)
    todo = dbbackup.plans(cfg, scheduled=False)
    if not todo:
        raise HTTPException(status.HTTP_409_CONFLICT, "activez la copie locale, ou choisissez et enregistrez d'abord une destination")
    if db.scalar(select(DbBackup.id).where(DbBackup.status.in_(("pending", "running")), DbBackup.next_at.is_(None)).limit(1)):
        raise HTTPException(status.HTTP_409_CONFLICT, "une sauvegarde est déjà demandée ou en cours")
    ids = [str(dbbackup.new_backup(db, plan, "manual", user_id=principal.user.id).id) for plan in todo]
    db.commit()
    for backup_id in ids:
        audit_event(db, "db_backup_requested", user_id=str(principal.user.id), target_type="db_backup", target_id=backup_id)
    return _out(db)


@router.delete("/backups/{backup_id}", response_model=DbBackupOut)
def delete_db_backup(backup_id: uuid.UUID, db: Db, principal: Admin) -> DbBackupOut:
    """Supprime une sauvegarde : fichier sur la destination, puis ligne de l'historique."""
    row = db.get(DbBackup, backup_id)
    if row is None or row.status == "deleted":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "sauvegarde introuvable")
    if row.status == "running":
        raise HTTPException(status.HTTP_409_CONFLICT, "sauvegarde en cours : attendez la fin")
    row.status, row.next_at = "deleting", None
    db.commit()
    audit_event(db, "db_backup_deleted", user_id=str(principal.user.id), target_type="db_backup", target_id=str(backup_id))
    return _out(db)
