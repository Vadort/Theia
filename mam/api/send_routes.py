"""« Send to » : livraison d'un média à un stockage de playout (étiquette `ply`, SMB ou NFS monté en écriture), au profil
PAD CST-RT-040 (mam.pad, mam.send).

Droits, vérifiés ici (jamais seulement dans l'interface) :
- lecture du média (le droit qui permet déjà de télécharger l'original) ;
- dépôt (`upload`) dans le dossier rattaché au stockage de playout : c'est ce dossier qui définit qui peut envoyer
  vers ce stockage. Les administrateurs peuvent tout envoyer.
Un token d'API doit avoir la permission `upload`.

Subclip : la même fonction (POST /assets/{id}/sends) avec `subclip_id` livre seulement le segment [IN, OUT[ du
subclip, sous forme de fichier physique produit pendant l'envoi (le subclip lui-même reste virtuel). Le segment est
copié dans l'envoi à sa création.

Anti-écrasement : un nom déjà présent sur la destination est refusé (409, code `exists`) avec un nom libre proposé,
sauf confirmation explicite (`overwrite: true`). Un envoi identique déjà en attente ou en cours n'est pas dupliqué
(409, code `duplicate`)."""
import json
import logging
import os
import re
from urllib.parse import quote
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import case, delete, func, select, update
from sqlalchemy.orm import Session

from mam.api.asset_routes import _asset_for, _deny, _folder_rights
from mam.api.deps import audit_event, check_capability, get_db, has_capability, require_scope
from mam.api.ingest_routes import field_error
from mam.api.job_routes import _rights_lookup
from mam.api.storage_routes import require_mount
from mam.auth import Principal
from mam.config import get_settings
from mam.models import Asset, SendJob, Storage, Subclip
from mam.subclips import clip_of
from mam.projects import not_sendable
from mam.permissions import Right, in_folders, readable_folder_ids
from mam.priority import LEVELS, Priority, PriorityIn, name_of
from mam.queue import TaskQueue, get_queue
from mam.send import ACTIVE, default_filename, file_plan, pivot_plan, describe_delivery, destination, suggest_name, validate_filename
from mam.storages.spec import SpecError, validate_subdir

log = logging.getLogger(__name__)
router = APIRouter(tags=["send"])


class TargetOut(BaseModel):
    id: uuid.UUID
    name: str
    protocol: str
    state: str = Field(description="unmounted | mounted | error")
    free_bytes: int | None
    total_bytes: int | None


class SourceOut(BaseModel):
    """Profil de livraison appliqué ; la conformité réelle du média est analysée pendant l'envoi."""
    profile: str
    label: str
    text: str
    size_bytes: int | None = Field(description="taille de l'original copié vers le stockage")
    extension: str


class SendOptionsOut(BaseModel):
    targets: list[TargetOut]
    source: SourceOut
    default_filename: str


class SendIn(BaseModel):
    storage_id: uuid.UUID
    storage_subdir: str | None = Field(None, max_length=200, description="sous-dossier du stockage (créé si besoin)")
    filename: str | None = Field(None, max_length=200, description="nom du fichier ; défaut : titre du média + extension")
    overwrite: bool = Field(False, description="true : remplacer un fichier existant de même nom (confirmation explicite)")
    subclip_id: uuid.UUID | None = Field(None, description="subclip du média à livrer (segment IN/OUT) ; absent : média entier")


class SendListOut(BaseModel):
    items: list["SendOut"]
    total: int
    counts: dict[str, int] = Field(description="envois visibles par état : pending, processing, done, failed")


class RetryIn(BaseModel):
    filename: str | None = Field(None, max_length=200, description="nouveau nom (par exemple après un conflit de nom)")
    overwrite: bool | None = None


class SendOut(BaseModel):
    id: uuid.UUID
    asset_id: uuid.UUID
    asset_title: str | None = None
    storage_id: uuid.UUID
    storage_name: str | None
    storage_subdir: str | None
    filename: str
    path: str = Field(description="emplacement sur le stockage (sous-dossier/nom)")
    overwrite: bool
    status: str = Field(description="pending | processing | done | failed")
    status_label: str
    detail: str | None
    source: str | None
    source_label: str | None
    bytes_total: int | None
    bytes_done: int
    progress: int | None = Field(description="avancement global 0-100 (copie, analyse, transcodage, contrôle)")
    mode: str | None = Field(None, description="copy (média déjà conforme, aucun transcodage) | transcode")
    qc: dict | None = Field(None, description="rapport de conformité PAD (contrôles, corrections, notes, limites)")
    error: str | None
    priority: Priority | None = Field(None, description="priorité : urgent | high | medium | null (aucune)")
    can_prioritize: bool = Field(False, description="priorité modifiable : envoi non terminé et droits de relance")
    attempts: int
    node: str | None = Field(None, description="worker du dernier essai ; null : en attente, un seul serveur, ou envoi antérieur")
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    can_retry: bool
    can_delete: bool = Field(False, description="« Supprimer l'envoi » possible : envoi pas en cours d'exécution, droit delete "
                                                "sur le dossier du média et droit « jobs.remove »")
    kind: str = Field("pad", description="pad (livraison au profil PAD, contrôlée) | pivot (« Envoyer quand même » : format "
                                         "pivot tel quel, sans transcodage ni contrôle PAD)")
    forced_from: uuid.UUID | None = Field(None, description="envoi en échec à l'origine de cet envoi « pivot »")
    can_force_pivot: bool = Field(False, description="« Envoyer quand même (format pivot) » possible (envoi PAD en échec)")
    force_pivot_info: str | None = Field(None, description="ce que livrera « Envoyer quand même » (pivot prêt, produit pendant "
                                                            "l'envoi, ou original)")
    subclip_id: uuid.UUID | None = Field(None, description="subclip à l'origine de l'envoi (NULL si supprimé depuis)")
    clip_in: float | None = Field(None, description="début du segment livré (s) ; absent : média entier")
    clip_out: float | None = Field(None, description="fin du segment livré (s)")
    clip_title: str | None = None


STATUS_LABELS = {"pending": "En attente", "processing": "En cours", "done": "Terminé", "failed": "En échec"}


def _out(db: Session, job: SendJob, rights=None) -> SendOut:
    """`rights` : fonction dossier → droits (job_routes._rights_lookup) ; sans elle, can_delete reste faux."""
    storage = db.get(Storage, job.storage_id)
    progress = 100 if job.status == "done" else job.progress
    asset = db.get(Asset, job.asset_id)
    can_force, force_info = False, None
    if job.status == "failed" and (job.kind or "pad") == "pad" and asset is not None:
        plan = file_plan(job.source_file) if job.source_file else pivot_plan(db, asset, clip=job.clip_in is not None)
        # subclip sans format pivot configuré : rien à livrer « quand même » (jamais l'original entier)
        can_force = storage is not None and storage.is_playout and not (job.clip_in is not None and plan["mode"] == "original")
        force_info = plan["label"]
    return SendOut(subclip_id=job.subclip_id, clip_in=job.clip_in, clip_out=job.clip_out, clip_title=job.clip_title,
                   kind=job.kind or "pad", forced_from=job.forced_from, can_force_pivot=can_force, force_pivot_info=force_info,
                   id=job.id, asset_id=job.asset_id, asset_title=asset.title if asset else None, storage_id=job.storage_id,
                   storage_name=storage.name if storage else None,
                   storage_subdir=job.storage_subdir, filename=job.filename,
                   path=f"{job.storage_subdir}/{job.filename}" if job.storage_subdir else job.filename,
                   overwrite=job.overwrite, status=job.status, status_label=STATUS_LABELS.get(job.status, job.status),
                   detail=job.detail, source=job.source, source_label=job.source_label, bytes_total=job.bytes_total,
                   bytes_done=job.bytes_done or 0, progress=progress, mode=job.mode, qc=job.qc, error=job.error, attempts=job.attempts,
                   node=None if job.status == "pending" else job.node,
                   created_at=job.created_at, started_at=job.started_at, finished_at=job.finished_at,
                   can_retry=job.status == "failed", priority=name_of(job.priority),
                   can_prioritize=rights is not None and asset is not None and job.status != "done"
                   and Right.EDIT in rights(asset.folder_id),
                   can_delete=(rights is not None and asset is not None and job.status != "processing"
                               and Right.DELETE in rights(asset.folder_id)))


def allowed_send_storages(db: Session, principal: Principal) -> set[uuid.UUID]:
    """Stockages de playout autorisés pour « Send to » (hors droit « Send to » lui-même) : ceux choisis pour la
    personne ou ses groupes (Utilisateurs, Groupes), et ceux dont elle a le droit de dépôt sur le dossier."""
    from mam.permissions import explain_send_targets
    chosen = set(explain_send_targets(db, principal.user))
    return {s.id for s in db.scalars(select(Storage))
            if s.is_playout and (s.id in chosen or Right.UPLOAD in _folder_rights(db, principal, s.folder_id))}


def _targets(db: Session, principal: Principal) -> list[Storage]:
    """Stockages de playout vers lesquels la personne peut envoyer ; aucun sans le droit « Send to »."""
    if not has_capability(db, principal, "assets.send"):
        return []
    allowed = allowed_send_storages(db, principal)
    return [s for s in db.scalars(select(Storage).where(Storage.enabled.is_(True), Storage.read_only.is_(False))
                                  .order_by(Storage.name)) if s.id in allowed]


def _target(db: Session, principal: Principal, storage_id: uuid.UUID) -> Storage:
    s = db.get(Storage, storage_id)
    if s is None or not s.is_playout:
        raise field_error(["storage_id"], "destination inconnue : choisissez un stockage de playout (étiquette ply)")
    if not s.enabled or s.read_only:
        raise field_error(["storage_id"], f"« {s.name} » est désactivé ou en lecture seule")
    if s.id not in allowed_send_storages(db, principal):
        raise _deny(db, principal, "storage", s.id, Right.UPLOAD)
    return s


def _plan_out(asset: Asset) -> SourceOut:
    d = describe_delivery()
    return SourceOut(profile=d["profile"], label=d["label"], text=d["text"], size_bytes=asset.size_bytes, extension=d["extension"])


@router.get("/assets/{asset_id}/send-options", response_model=SendOptionsOut)
def send_options(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                 principal: Annotated[Principal, Depends(require_scope("upload"))],
                 subclip_id: Annotated[uuid.UUID | None, Query(description="subclip à livrer (nom proposé : son titre)")] = None
                 ) -> SendOptionsOut:
    """Destinations de playout possibles, profil de livraison PAD appliqué et nom proposé (média ou subclip)."""
    asset = _sendable(db, principal, asset_id)
    clip = _subclip_of(db, asset, subclip_id)
    source = _plan_out(asset)
    return SendOptionsOut(targets=[TargetOut(id=s.id, name=s.name, protocol=s.protocol, state=s.state, free_bytes=s.free_bytes,
                                             total_bytes=s.total_bytes) for s in _targets(db, principal)],
                          source=source, default_filename=default_filename(clip.title if clip else asset.title, source.extension))


def _sendable(db: Session, principal: Principal, asset_id: uuid.UUID) -> Asset:
    """Média lisible, à livrer ; 422 pour un projet de montage."""
    asset = _asset_for(db, principal, asset_id, Right.READ)
    if reason := not_sendable(asset):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, reason)
    return asset


def _subclip_of(db: Session, asset: Asset, subclip_id: uuid.UUID | None) -> Subclip | None:
    """Subclip de CE média (droits déjà vérifiés sur le média), ou None ; 422 s'il n'existe pas ou appartient à un autre."""
    if subclip_id is None:
        return clip_of(db, asset)                    # média enfant d'un subclip : son segment ; sinon média entier
    clip = db.get(Subclip, subclip_id)
    if clip is None or (clip.asset_id != asset.id and clip.id != asset.subclip_id):
        raise field_error(["subclip_id"], "subclip introuvable pour ce média")
    return clip


def _check_name(db: Session, storage: Storage, subdir: str | None, filename: str, overwrite: bool, must_mount: bool,
                ignore: uuid.UUID | None = None) -> None:
    """Refus (409) si le nom existe déjà sur la destination ou est réservé par un autre envoi actif, sans confirmation."""
    root = get_settings().storage_mount_root
    query = select(SendJob).where(SendJob.storage_id == storage.id, SendJob.filename == filename, SendJob.status.in_(ACTIVE),
                                  SendJob.storage_subdir.is_(None) if subdir is None else SendJob.storage_subdir == subdir)
    if ignore is not None:
        query = query.where(SendJob.id != ignore)
    other = db.scalar(query.limit(1))
    if other is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "duplicate", "message":
                            f"un envoi vers « {filename} » est déjà en attente ou en cours sur ce stockage", "send_id": str(other.id)})
    try:
        path = destination(root, storage.id, subdir, filename, must_mount)
    except FileNotFoundError:
        return                                   # stockage non monté : vérifié par le service avant d'écrire
    except ValueError as exc:
        raise field_error(["filename"], str(exc)) from None
    if os.path.lexists(path) and not overwrite:
        raise HTTPException(status.HTTP_409_CONFLICT, {
            "code": "exists", "message": f"« {filename} » existe déjà sur « {storage.name} »",
            "suggestion": suggest_name(os.path.dirname(path), filename)})


@router.post("/assets/{asset_id}/sends", response_model=SendOut, status_code=status.HTTP_201_CREATED,
             responses={409: {"description": "nom déjà présent (code exists, nom libre proposé) ou envoi identique en cours (duplicate)"}})
def create_send(asset_id: uuid.UUID, body: SendIn, db: Annotated[Session, Depends(get_db)],
                queue: Annotated[TaskQueue, Depends(get_queue)],
                principal: Annotated[Principal, Depends(require_scope("upload"))],
                must_mount: Annotated[bool, Depends(require_mount)]) -> SendOut:
    """Livre le média à un stockage de playout au profil PAD CST-RT-040 : copie s'il est déjà conforme, sinon
    transcodage direct vers le stockage ; publié seulement après contrôle complet de conformité."""
    check_capability(db, principal, "assets.send")
    asset = _sendable(db, principal, asset_id)
    from mam.storage_refs import archived_reason
    if reason := archived_reason(asset):
        raise HTTPException(status.HTTP_409_CONFLICT, reason)
    clip = _subclip_of(db, asset, body.subclip_id)
    storage = _target(db, principal, body.storage_id)
    try:
        subdir = validate_subdir(body.storage_subdir, "storage_subdir")
    except SpecError as exc:
        raise field_error(["storage_subdir"], str(exc)) from None
    try:
        filename = validate_filename(body.filename or default_filename(clip.title if clip else asset.title,
                                                                        describe_delivery()["extension"]))
    except ValueError as exc:
        raise field_error(["filename"], str(exc)) from None
    _check_name(db, storage, subdir, filename, body.overwrite, must_mount)
    job = SendJob(asset_id=asset.id, storage_id=storage.id, storage_subdir=subdir, filename=filename,
                  overwrite=body.overwrite, status="pending", created_by=principal.user.id, detail="en attente",
                  **(dict(subclip_id=clip.id, clip_in=clip.tc_in, clip_out=clip.tc_out, clip_title=clip.title) if clip else {}))
    db.add(job)
    db.commit()
    audit_event(db, "asset_send_requested", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                send_id=str(job.id), storage_id=str(storage.id), overwrite=body.overwrite,
                subclip_id=str(clip.id) if clip else None,
                token_id=str(principal.token.id) if principal.token else None)
    return _out(db, job)


@router.get("/assets/{asset_id}/sends", response_model=list[SendOut])
def list_sends(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
               principal: Annotated[Principal, Depends(require_scope("read"))]) -> list[SendOut]:
    """Envois du média (les 50 plus récents) : état, progression, erreur."""
    asset = _asset_for(db, principal, asset_id, Right.READ)
    _, rights = _rights_lookup(db, principal)
    return [_out(db, j, rights) for j in db.scalars(select(SendJob).where(SendJob.asset_id == asset.id)
                                              .order_by(SendJob.created_at.desc()).limit(50))]


@router.get("/sends", response_model=SendListOut)
def list_all_sends(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(require_scope("read"))],
                   status_filter: Annotated[str | None, Query(alias="status", description="pending | processing | done | failed")] = None,
                   asset_id: uuid.UUID | None = None,
                   limit: Annotated[int, Query(ge=1, le=200)] = 50, offset: Annotated[int, Query(ge=0)] = 0) -> SendListOut:
    """Envois « Send to » des médias que vous pouvez consulter (page Jobs) : étape, avancement, conformité, erreur."""
    admin = principal.user.is_admin and not principal.is_token
    base = select(SendJob).join(Asset, Asset.id == SendJob.asset_id)
    if not admin:                                    # droits par dossier : jamais un envoi d'un média non lisible
        base = base.where(in_folders(db, Asset.folder_id, readable_folder_ids(db, principal)))
    if asset_id is not None:
        base = base.where(SendJob.asset_id == asset_id)
    counts = {k: 0 for k in ("pending", "processing", "done", "failed")}
    for st, n in db.execute(base.with_only_columns(SendJob.status, func.count()).group_by(SendJob.status)).all():
        counts[st] = n
    if status_filter:
        base = base.where(SendJob.status == status_filter)
    total = db.scalar(base.with_only_columns(func.count()))
    # Échecs et envois actifs d'abord (ce qui demande une action), puis les plus récents.
    order = case((SendJob.status == "failed", 0), (SendJob.status == "processing", 1), (SendJob.status == "pending", 2), else_=3)
    jobs = db.scalars(base.order_by(order, SendJob.created_at.desc()).limit(limit).offset(offset))
    _, rights = _rights_lookup(db, principal)
    return SendListOut(items=[_out(db, j, rights) for j in jobs], total=total or 0, counts=counts)


@router.patch("/sends/{send_id}", response_model=SendOut, responses={409: {"description": "envoi terminé"}})
def set_send_priority(send_id: uuid.UUID, body: PriorityIn, db: Annotated[Session, Depends(get_db)],
                      principal: Annotated[Principal, Depends(require_scope("edit"))]) -> SendOut:
    """Priorité d'un envoi : pris avant les envois en attente moins prioritaires. Un envoi en cours n'est pas interrompu."""
    check_capability(db, principal, "jobs.retry")
    job = db.get(SendJob, send_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "envoi introuvable")
    asset = _asset_for(db, principal, job.asset_id, Right.EDIT)
    if job.status == "done":
        raise HTTPException(status.HTTP_409_CONFLICT, "job terminé : sa priorité ne change plus")
    before, job.priority = name_of(job.priority), LEVELS[body.priority]
    db.commit()
    audit_event(db, "job_priority_changed", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                send_id=str(job.id), previous=before, priority=body.priority,
                token_id=str(principal.token.id) if principal.token else None)
    return _out(db, job, _rights_lookup(db, principal)[1])


@router.delete("/sends/{send_id}", status_code=status.HTTP_204_NO_CONTENT,
               responses={409: {"description": "envoi en cours d'exécution : attendre sa fin"}})
def delete_send(send_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                principal: Annotated[Principal, Depends(require_scope("delete"))]) -> Response:
    """« Supprimer l'envoi » (page Jobs, clic droit) : retire l'envoi de l'historique (page Jobs et fiche du média).
    Mêmes droits que « Supprimer le job » : droit `delete` sur le dossier du média et droit « jobs.remove ».

    Le fichier déjà livré sur le stockage de playout n'est jamais supprimé. Envoi en attente : annulé (il ne démarre
    pas). Envoi en cours d'exécution : refusé (409), pour ne pas laisser un fichier partiel sur le stockage.
    La suppression reste tracée dans le journal d'audit."""
    check_capability(db, principal, "jobs.remove")
    job = db.get(SendJob, send_id, with_for_update=True)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "envoi introuvable")
    asset = _asset_for(db, principal, job.asset_id, Right.DELETE)   # 404 si illisible, 403 (audité) sans droit
    if job.status == "processing":
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "envoi en cours d'exécution : attendre sa fin (ou son échec) pour le supprimer")
    previous = job.status
    # Suppression conditionnelle : un transcoder qui vient de réclamer l'envoi (processing) l'emporte.
    won = db.execute(delete(SendJob).where(SendJob.id == job.id, SendJob.status == previous)
                     .execution_options(synchronize_session=False)).rowcount
    if won != 1:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "l'envoi vient de changer d'état : actualiser la liste")
    db.commit()
    audit_event(db, "send_deleted", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                send_id=str(job.id), storage_id=str(job.storage_id), send_filename=job.filename, previous_status=previous,
                token_id=str(principal.token.id) if principal.token else None)
    log.info("envoi retiré de la page Jobs%s", " (annulé avant démarrage)" if previous == "pending" else "",
             extra={"event": "send_deleted", "asset_id": str(asset.id), "send_id": str(job.id), "previous_status": previous})
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def report_text(db: Session, job: SendJob) -> str:
    """Rapport de conformité lisible (texte UTF-8) : média, destination, profil, contrôles, corrections, notes, limites."""
    asset = db.get(Asset, job.asset_id)
    storage = db.get(Storage, job.storage_id)
    qc = job.qc or {}
    path = f"{job.storage_subdir}/{job.filename}" if job.storage_subdir else job.filename
    verdict = "CONFORME" if qc.get("conform") else "NON CONFORME"
    lines = ["Theia — rapport de conformité « Send to »", "=" * 44, "",
             f"Média          : {asset.title if asset else '(supprimé)'}",
             f"Fichier source : {asset.filename if asset else '—'}",
             *([f"Subclip        : {job.clip_title or '—'} ({job.clip_in:.3f} s → {job.clip_out:.3f} s)"] if job.clip_in is not None else []),
             f"Destination    : {storage.name if storage else '(stockage supprimé)'} › {path}",
             f"Profil         : {qc.get('profile_label', '—')}",
             f"Mode           : {qc.get('mode', job.mode or '—')}",
             f"État de l'envoi: {STATUS_LABELS.get(job.status, job.status)}" + (f" ({job.detail})" if job.status == "done" and job.detail else ""),
             f"Envoi          : {job.id}",
             f"Terminé le     : {job.finished_at:%Y-%m-%d %H:%M:%S} UTC" if job.finished_at else "Terminé le     : —",
             "", f"Résultat : {verdict} ({sum(1 for c in qc.get('checks', []) if c.get('ok'))}/{len(qc.get('checks', []))} contrôles réussis)", ""]
    for c in qc.get("checks", []):
        lines += [f"[{'OK' if c.get('ok') else 'NON CONFORME'}] {c.get('label')}",
                  f"    attendu   : {c.get('expected')}", f"    mesuré    : {c.get('actual')}", f"    référence : {c.get('ref')}"]
    for title, key in (("Corrections appliquées", "corrections"), ("Notes", "notes"), ("Non vérifié automatiquement", "limits")):
        if qc.get(key):
            lines += ["", f"{title} :", *[f"  - {x}" for x in qc[key]]]
    if job.error:
        lines += ["", f"Erreur : {job.error}"]
    return "\n".join(lines) + "\n"


@router.get("/sends/{send_id}/report", responses={200: {"content": {"text/plain": {}, "application/json": {}},
                                                        "description": "rapport de conformité (téléchargement)"},
                                                   404: {"description": "envoi introuvable, ou sans rapport de conformité"}})
def download_report(send_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                    principal: Annotated[Principal, Depends(require_scope("read"))],
                    fmt: Annotated[str, Query(alias="format", pattern="^(txt|json)$")] = "txt") -> Response:
    """Télécharge le rapport de conformité PAD d'un envoi (texte lisible, ou JSON). Droit de lecture sur le média."""
    job = db.get(SendJob, send_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "envoi introuvable")
    _asset_for(db, principal, job.asset_id, Right.READ)                 # média non lisible : 404
    if not job.qc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "aucun rapport de conformité pour cet envoi")
    stem = re.sub(r"[^\w.() -]", "_", (job.filename.rsplit(".", 1)[0] if "." in job.filename else job.filename))[:120]
    if fmt == "json":
        body = json.dumps({"send_id": str(job.id), "asset_id": str(job.asset_id), "storage_id": str(job.storage_id),
                           "path": f"{job.storage_subdir}/{job.filename}" if job.storage_subdir else job.filename,
                           "status": job.status, "finished_at": job.finished_at.isoformat() if job.finished_at else None,
                           **job.qc}, ensure_ascii=False, indent=2)
        media, ext = "application/json", "json"
    else:
        body, media, ext = report_text(db, job), "text/plain", "txt"
    name = f"rapport-conformite-{stem}.{ext}"
    audit_event(db, "send_report_downloaded", user_id=str(principal.user.id), target_type="asset", target_id=str(job.asset_id),
                send_id=str(job.id))
    return Response(body.encode("utf-8"), media_type=f"{media}; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


class ForcePivotIn(BaseModel):
    filename: str | None = Field(None, max_length=200, description="nom du fichier ; défaut : celui de l'envoi en échec, "
                                                                     "extension du format pivot")
    overwrite: bool = Field(False, description="true : remplacer un fichier existant de même nom (confirmation explicite)")


@router.post("/sends/{send_id}/force-pivot", response_model=SendOut, status_code=status.HTTP_201_CREATED,
             responses={409: {"description": "envoi non en échec, nom déjà présent (exists) ou envoi identique actif (duplicate)"}})
def force_pivot(send_id: uuid.UUID, body: ForcePivotIn, db: Annotated[Session, Depends(get_db)],
                principal: Annotated[Principal, Depends(require_scope("upload"))],
                must_mount: Annotated[bool, Depends(require_mount)]) -> SendOut:
    """« Envoyer quand même (format pivot) » : nouvel envoi qui livre le média au format pivot des Paramètres vers la même
    destination — pivot déjà prêt copié, sinon produit pendant l'envoi (original conforme : livré tel quel) — sans le
    blocage du profil PAD. L'envoi en échec est conservé ; « Relancer » reste distinct."""
    check_capability(db, principal, "assets.send")
    job = db.get(SendJob, send_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "envoi introuvable")
    asset = _sendable(db, principal, job.asset_id)
    storage = _target(db, principal, job.storage_id)
    if job.status != "failed" or (job.kind or "pad") != "pad":
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "not_failed",
                            "message": "« Envoyer quand même » s'applique à un envoi PAD en échec"})
    pivot = file_plan(job.source_file) if job.source_file else pivot_plan(db, asset, clip=job.clip_in is not None)
    if job.clip_in is not None and pivot["mode"] == "original":
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "no_pivot", "message": "aucun format pivot configuré : un "
                            "subclip ne peut être livré qu'au profil PAD (jamais l'original entier)"})
    stem = job.filename.rsplit(".", 1)[0] if "." in job.filename else job.filename
    try:
        filename = validate_filename(body.filename or f"{stem}.{pivot['extension']}")
    except ValueError as exc:
        raise field_error(["filename"], str(exc)) from None
    _check_name(db, storage, job.storage_subdir, filename, body.overwrite, must_mount)
    forced = SendJob(asset_id=asset.id, storage_id=storage.id, storage_subdir=job.storage_subdir, filename=filename,
                     overwrite=body.overwrite, status="pending", kind="pivot", forced_from=job.id, created_by=principal.user.id,
                     detail=f"en attente : {pivot['label']}", subclip_id=job.subclip_id, clip_in=job.clip_in,
                     clip_out=job.clip_out, clip_title=job.clip_title, source_file=job.source_file)
    db.add(forced)
    db.commit()
    audit_event(db, "asset_send_forced_pivot", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                send_id=str(forced.id), forced_from=str(job.id), storage_id=str(storage.id), overwrite=body.overwrite,
                token_id=str(principal.token.id) if principal.token else None)
    return _out(db, forced)


@router.post("/sends/{send_id}/retry", response_model=SendOut, status_code=status.HTTP_202_ACCEPTED,
             responses={409: {"description": "envoi non en échec, ou nom déjà présent sans confirmation"}})
def retry_send(send_id: uuid.UUID, body: RetryIn, db: Annotated[Session, Depends(get_db)],
               queue: Annotated[TaskQueue, Depends(get_queue)],
               principal: Annotated[Principal, Depends(require_scope("upload"))],
               must_mount: Annotated[bool, Depends(require_mount)]) -> SendOut:
    """Relance un envoi en échec (éventuellement sous un autre nom, ou en confirmant le remplacement)."""
    check_capability(db, principal, "assets.send")
    job = db.get(SendJob, send_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "envoi introuvable")
    asset = _sendable(db, principal, job.asset_id)
    storage = _target(db, principal, job.storage_id)
    if job.status != "failed":
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "not_failed", "message": "seul un envoi en échec peut être relancé"})
    filename, overwrite = job.filename, job.overwrite if body.overwrite is None else body.overwrite
    if body.filename is not None:
        try:
            filename = validate_filename(body.filename)
        except ValueError as exc:
            raise field_error(["filename"], str(exc)) from None
    _check_name(db, storage, job.storage_subdir, filename, overwrite, must_mount, ignore=job.id)
    won = db.execute(update(SendJob).where(SendJob.id == job.id, SendJob.status == "failed").values(
        status="pending", filename=filename, overwrite=overwrite, error=None, attempts=0, bytes_done=0, finished_at=None,
        progress=None, qc=None, mode=None, detail="relancé").execution_options(synchronize_session=False)).rowcount
    db.commit()
    if not won:                                    # double clic, ou relance simultanée : une seule passe
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "not_failed", "message": "envoi déjà relancé"})
    db.refresh(job)
    audit_event(db, "asset_send_retried", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                send_id=str(job.id), overwrite=overwrite)
    return _out(db, job)
