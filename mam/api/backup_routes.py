"""Sauvegardes de la base (Paramètres) : réglages, lancement, historique, suppression ; état de la réplique ; restauration.

Réservé aux administrateurs connectés : un dump contient tous les comptes et toutes les métadonnées. Le travail est fait
par le service transcoder (mam.dbbackup) ; l'API n'écrit que des demandes en base."""
import uuid
from datetime import datetime
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

import redis
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from mam import dbbackup, dbrestore
from mam.api.deps import audit_event, client_ip, get_db, get_login_limiter, require_admin
from mam.api.ingest_routes import field_error
from mam.api.uploads import MULTIPART_OVERHEAD, UploadForm, multipart_schema, read_upload_form
from mam.auth import LoginLimiter, Principal, TooManyAttempts, authenticate
from mam.config import get_settings
from mam.models import AppSetting, DbBackup, Storage
from mam.queue import TaskQueue, get_queue
from mam.storage import S3Storage, StorageError, get_s3_storage

router = APIRouter(prefix="/settings/db-backup", tags=["settings"])
Admin = Annotated[Principal, Depends(require_admin)]
Db = Annotated[Session, Depends(get_db)]


class BackupConfig(BaseModel):
    local: bool = Field(True, description="copie planifiée sur la machine locale (/srv/DB_PGSQL/BACKUP), en plus de la destination")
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
    from mam.workflows.transfer import file_targets, label
    cfg = dbbackup.get_config(db)
    rows = db.scalars(select(DbBackup).where(DbBackup.status != "deleted").order_by(DbBackup.created_at.desc()).limit(50))
    return DbBackupOut(config=BackupConfig(**{k: v for k, v in cfg.items() if k in BackupConfig.model_fields}),
                       next_at=dbbackup.next_slot(cfg, dbbackup.utcnow()),
                       storages=[Choice(id=str(s.id), name=s.name) for s in _storages(db)],
                       targets=[Choice(id=t["id"], name=label(t)) for t in file_targets(db)],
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
    from mam.workflows.transfer import get_file_target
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
        if (body.target_id or body.enabled) and get_file_target(db, body.target_id or "") is None:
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


# --- Restauration (mam.dbrestore) -----------------------------------------------------------------------------------

Queue = Annotated[TaskQueue, Depends(get_queue)]
WORD = "Restaurer"


class RestoreCount(BaseModel):
    what: str = Field(description="assets | folders | users | groups | workflows | subclips | storages | ingest_sources")
    now: int
    backup: int


class LostAsset(BaseModel):
    code: str
    title: str


class RestorePreview(BaseModel):
    made_at: datetime | None = Field(description="date de la sauvegarde")
    last_activity: datetime | None = Field(description="dernière action enregistrée dans la sauvegarde")
    version: str
    upgraded: bool = Field(description="sauvegarde d'une version antérieure de Theia, mise à niveau")
    counts: list[RestoreCount]
    lost: int = Field(description="médias actuels absents de la sauvegarde")
    lost_sample: list[LostAsset]
    back: int = Field(description="médias supprimés depuis, qui reviendraient")
    back_without_file: int = Field(description="parmi eux, ceux dont le fichier n'existe plus")
    running: int = Field(description="jobs de workflow en cours aujourd'hui")


class PreviousDatabase(BaseModel):
    name: str
    size: int
    created_at: datetime


class RestoreOut(BaseModel):
    id: str | None = None
    status: str | None = Field(None, description="waiting | fetching | preparing | ready | apply | applying | revert | cancel | done | failed ; null : aucune")
    step: str | None = None
    name: str | None = Field(None, description="sauvegarde concernée")
    by: str | None = None
    action: str | None = Field(None, description="restore | revert, une fois terminée")
    error: str | None = None
    preview: RestorePreview | None = None
    previous: list[PreviousDatabase] = Field(default=[], description="anciennes bases gardées")


class RestoreIn(BaseModel):
    backup_id: uuid.UUID


class ConfirmIn(BaseModel):
    word: str = Field(max_length=32, description=f"« {WORD} »")
    password: str = Field(max_length=1024, description="mot de passe du compte connecté")


class ApplyIn(ConfirmIn):
    id: str = Field(max_length=64, description="restauration dont l'aperçu a été lu")


class RevertIn(ConfirmIn):
    name: str = Field(max_length=64, description="ancienne base à remettre en service")


def _restore_out(queue: TaskQueue) -> RestoreOut:
    state = dbrestore.load(queue.r) or {}
    url = get_settings().database_url
    kept = dbrestore.previous(url) if url.startswith("postgresql") else []
    return RestoreOut(**{k: state.get(k) for k in ("id", "status", "step", "action", "error", "preview")},
                      name=(state.get("source") or {}).get("name"), by=state.get("by_name"), previous=kept)


def _guard(call):
    try:
        return call()
    except dbrestore.RestoreConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None


def _confirm(body: ConfirmIn, request: Request, db: Session, principal: Principal, limiter: LoginLimiter) -> None:
    """Action qui remplace toute la base : mot saisi et mot de passe redemandé, mêmes limites que la connexion."""
    from mam.ldapsync.directory import DirectoryUnavailable
    if body.word.strip() != WORD:
        raise field_error(["word"], f"saisissez « {WORD} »")
    ip, name = client_ip(request), principal.user.username
    try:
        limiter.check(name, ip)
        user = authenticate(db, name, body.password)
    except TooManyAttempts as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "trop de tentatives, réessayer plus tard", headers={"Retry-After": str(exc.retry_after)}) from None
    except (redis.RedisError, DirectoryUnavailable):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "vérification du mot de passe impossible pour le moment") from None
    if user is None or user.id != principal.user.id:
        limiter.failure(name, ip)
        audit_event(db, "access_denied", user_id=str(principal.user.id), reason="db_restore_password")
        raise field_error(["password"], "mot de passe incorrect")
    limiter.success(name, ip)


@router.get("/restore", response_model=RestoreOut)
def get_restore(principal: Admin, queue: Queue) -> RestoreOut:
    """Restauration en cours (étape, aperçu, résultat) et anciennes bases gardées."""
    return _restore_out(queue)


@router.post("/restore", response_model=RestoreOut, status_code=202, responses={409: {"description": "restauration déjà en cours ou prête"}})
def prepare_restore(body: RestoreIn, db: Db, principal: Admin, queue: Queue) -> RestoreOut:
    """Prépare la restauration d'une sauvegarde de l'historique, dans une base à part : Theia n'est pas modifié."""
    row = db.get(DbBackup, body.backup_id)
    if row is None or row.status != "done" or not row.path:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "sauvegarde introuvable")
    source = {"name": row.path.rsplit("/", 1)[-1], "backup_id": str(row.id), "fetch": row.destination != "local"}
    _guard(lambda: dbrestore.request(queue.r, source, principal.user.id, principal.user.username))
    audit_event(db, "db_restore_prepared", user_id=str(principal.user.id), target_type="db_backup", target_id=str(row.id))
    return _restore_out(queue)


async def _restore_upload(request: Request, principal: Admin, db: Db):
    await run_in_threadpool(db.commit)                     # connexion rendue avant la lecture du fichier
    async with read_upload_form(request, ()) as form:
        yield principal, form


@router.post("/restore/upload", response_model=RestoreOut, status_code=202, max_body_size=dbrestore.UPLOAD_MAX + MULTIPART_OVERHEAD,
             openapi_extra=multipart_schema(["file"], {}), responses={409: {"description": "restauration déjà en cours ou prête"}})
def upload_restore(upload: Annotated[tuple[Principal, UploadForm], Depends(_restore_upload)], db: Db, queue: Queue,
                   storage: Annotated[S3Storage, Depends(get_s3_storage)]) -> RestoreOut:
    """Dépose un fichier `.dump` et prépare sa restauration, dans une base à part : Theia n'est pas modifié."""
    principal, form = upload
    if form.file.file.read(5) != b"PGDMP":
        raise field_error(["file"], "ce fichier n'est pas une sauvegarde de Theia (fichier .dump attendu)")
    form.file.file.seek(0)
    if (state := dbrestore.load(queue.r)) and state["status"] in (*dbrestore.BUSY, "ready"):
        raise HTTPException(status.HTTP_409_CONFLICT, "une restauration est déjà en cours ou prête : terminez-la ou annulez-la d'abord")
    key = f"{dbrestore.OBJECT_PREFIX}{uuid.uuid4().hex}.dump"
    name = (form.file.filename or "fichier.dump").replace("\\", "/").rsplit("/", 1)[-1][:200]
    try:
        storage.put(key, form.file.file, "application/octet-stream")
        dbrestore.request(queue.r, {"name": name, "key": key}, principal.user.id, principal.user.username)
    except StorageError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "stockage objet indisponible") from exc
    except dbrestore.RestoreConflict as exc:
        storage.delete(key)
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    audit_event(db, "db_restore_prepared", user_id=str(principal.user.id), target_type="db_backup", target_id=name[:64], uploaded=True)
    return _restore_out(queue)


@router.post("/restore/apply", response_model=RestoreOut, status_code=202, responses={409: {"description": "aperçu périmé"}})
def apply_restore(body: ApplyIn, request: Request, db: Db, principal: Admin, queue: Queue,
                  limiter: Annotated[LoginLimiter, Depends(get_login_limiter)]) -> RestoreOut:
    """Remplace la base par celle de l'aperçu. Tout le monde est déconnecté ; l'ancienne base est gardée."""
    _confirm(body, request, db, principal, limiter)
    _guard(lambda: dbrestore.change(queue.r, ("ready",), {"status": "apply", "step": None, "by": str(principal.user.id), "by_name": principal.user.username}, body.id))
    audit_event(db, "db_restore_confirmed", user_id=str(principal.user.id), target_type="db_backup")
    return _restore_out(queue)


@router.post("/restore/cancel", response_model=RestoreOut, status_code=202)
def cancel_restore(db: Db, principal: Admin, queue: Queue) -> RestoreOut:
    """Abandonne la préparation ou l'aperçu : la base préparée est supprimée, celle en service n'est pas touchée."""
    _guard(lambda: dbrestore.change(queue.r, ("waiting", "fetching", "preparing", "ready", "failed", "done"), {"status": "cancel", "step": None}))
    return _restore_out(queue)


@router.post("/restore/revert", response_model=RestoreOut, status_code=202)
def revert_restore(body: RevertIn, request: Request, db: Db, principal: Admin, queue: Queue,
                   limiter: Annotated[LoginLimiter, Depends(get_login_limiter)]) -> RestoreOut:
    """Remet en service une ancienne base gardée ; l'actuelle est gardée à son tour."""
    if body.name not in {p["name"] for p in dbrestore.previous(get_settings().database_url)}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "ancienne base introuvable")
    _confirm(body, request, db, principal, limiter)
    state = {"id": uuid.uuid4().hex, "status": "revert", "step": None, "source": {"name": body.name}, "by": str(principal.user.id),
             "by_name": principal.user.username, "created_at": dbrestore.utcnow().isoformat(), "error": None, "preview": None, "new": None, "old": body.name}
    _guard(lambda: dbrestore.change(queue.r, (None, "done", "failed"), state, replace=True))
    audit_event(db, "db_restore_confirmed", user_id=str(principal.user.id), target_type="db_backup", target_id=body.name)
    return _restore_out(queue)


@router.delete("/restore/previous/{name}", response_model=RestoreOut)
def delete_previous(name: str, db: Db, principal: Admin, queue: Queue) -> RestoreOut:
    """Supprime définitivement une ancienne base gardée après une restauration."""
    if (state := dbrestore.load(queue.r)) and state["status"] in ("apply", "applying", "revert"):
        raise HTTPException(status.HTTP_409_CONFLICT, "une restauration est en cours : attendez la fin")
    _guard(lambda: dbrestore.drop_previous(get_settings().database_url, name))
    audit_event(db, "db_previous_deleted", user_id=str(principal.user.id), target_type="db_backup", target_id=name)
    return _restore_out(queue)
