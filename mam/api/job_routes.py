"""Jobs de traitement des médias : génération de vignettes et transcodage des proxys.

Un job est un dérivé (table `derivatives`, un par asset et par type) avec son état, son avancement,
ses tentatives et sa dernière erreur. La liste est limitée aux assets que le principal peut lire ;
la relance exige le droit `edit` sur le dossier de l'asset (contrôlé ici, pas seulement dans l'interface).
"""
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, load_only

from mam.api.asset_routes import DERIVE_QUEUE, _asset_for
from mam.api.deps import audit_event, check_capability, get_db, has_capability, not_archived, require_scope
from mam.auth import Principal, utcnow
from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, SendJob, WorkflowRun
from mam.permissions import ALL_RIGHTS, Right, folder_rights_map, in_folders
from mam.pivot import NONE as PIVOT_NONE, get_pivot_settings
from mam.priority import LEVELS, Priority, PriorityIn, name_of
from mam.queue import TaskQueue, get_queue

log = logging.getLogger("mam.api.jobs")
router = APIRouter(tags=["jobs"])


class JobAsset(BaseModel):
    id: uuid.UUID
    code: str = Field(description="ID court de l'asset : 6 caractères A-Z et 0-9")
    title: str
    mime_type: str
    folder_id: uuid.UUID | None


class JobOut(BaseModel):
    id: uuid.UUID
    kind: DerivativeKind
    status: DerivativeStatus
    progress: int | None = Field(description="0-100 pendant le traitement d'un proxy ; null si inconnu")
    priority: Priority | None = Field(None, description="priorité : urgent | high | medium | null (aucune)")
    waiting: bool = Field(False, description="« processing » mais en attente d'une place FFmpeg")
    attempts: int
    error: str | None
    format: str
    created_at: datetime
    updated_at: datetime
    asset: JobAsset
    decision: dict | None = Field(None, description="format pivot : « conforme — transcodage ignoré » ou « conversion "
                                                       "nécessaire », avec les critères (attendu, constaté)")
    encoder: dict | None = Field(None, description="mode d'encodage utilisé : « NVENC (NVIDIA) » ou « mode actuel (sans "
                                                      "NVIDIA) », raison, bascule éventuelle après un échec de NVENC")
    node: str | None = Field(None, description="worker du dernier essai ; null : en attente, un seul serveur, ou job antérieur")
    can_retry: bool = Field(description="job en échec et droit edit sur le dossier de l'asset")
    can_prioritize: bool = Field(False, description="priorité modifiable : job non terminé, droit edit sur le dossier et « jobs.retry »")
    can_delete: bool = Field(False, description="job qui n'est pas en cours d'exécution et droit delete sur le dossier de l'asset")


class JobListOut(BaseModel):
    items: list[JobOut]
    total: int
    limit: int
    offset: int
    counts: dict[str, int] = Field(description="nombre de jobs visibles par état (sans les filtres)")


def _rights_lookup(db: Session, principal: Principal):
    """Fonction dossier → droits utiles aux actions sur les jobs ; None si tout est visible (administrateur connecté
    par session). Relancer exige aussi le droit « jobs.retry », retirer « jobs.remove » (mam.capabilities) : sans
    eux, edit / delete sont retirés des droits renvoyés (can_retry / can_delete à false)."""
    if principal.user.is_admin and not principal.is_token:
        return None, lambda folder_id: ALL_RIGHTS
    rights = folder_rights_map(db, principal)
    hidden = frozenset(r for cap, r in (("jobs.retry", Right.EDIT), ("jobs.remove", Right.DELETE))
                       if not has_capability(db, principal, cap))
    return ({fid for fid, r in rights.items() if Right.READ in r},
            lambda folder_id: (rights.get(folder_id, frozenset()) - hidden) if folder_id else frozenset())


def _job_out(d: Derivative, a: Asset, rights, pivot_on: bool = True) -> JobOut:
    """pivot_on : un format pivot est configuré (sinon un pivot en échec ne se relance pas : rien à produire)."""
    return JobOut(id=d.id, kind=d.kind, status=d.status, progress=d.progress, attempts=d.attempts,
                  waiting=d.status is DerivativeStatus.PROCESSING and bool(d.waiting), error=d.error,
                  priority=name_of(d.priority), can_prioritize=d.status is not DerivativeStatus.READY and Right.EDIT in rights(a.folder_id),
                  format=d.format, created_at=d.created_at, updated_at=d.updated_at, decision=d.decision, encoder=d.encoder,
                  node=None if d.status is DerivativeStatus.PENDING else d.node,
                  asset=JobAsset(id=a.id, code=a.code, title=a.title, mime_type=a.mime_type, folder_id=a.folder_id),
                  can_retry=d.status is DerivativeStatus.FAILED and Right.EDIT in rights(a.folder_id)
                  and (pivot_on or d.kind is not DerivativeKind.PIVOT),
                  can_delete=d.status is not DerivativeStatus.PROCESSING and Right.DELETE in rights(a.folder_id))


class FailureOut(BaseModel):
    kind: str = Field(description="workflow | proxy")
    name: str | None = Field(description="nom du workflow")
    title: str | None = Field(description="titre du média")
    code: str | None = Field(description="ID court du média")
    workflow_id: uuid.UUID | None


class FailuresOut(BaseModel):
    items: list[FailureOut]
    until: datetime = Field(description="à renvoyer dans `since` à l'appel suivant")


@router.get("/jobs/failures", response_model=FailuresOut)
def list_failures(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(require_scope("read"))],
                  since: Annotated[datetime | None, Query(description="début de la période, une heure en arrière au plus")] = None):
    """Workflows et proxys en échec lancés par l'utilisateur depuis `since` (pop-up de l'interface). Un administrateur reçoit
    aussi ceux qui n'ont pas d'auteur (déclenchement automatique). Sans `since` : liste vide et point de départ."""
    from mam.alerts import failures_for
    until = utcnow() - timedelta(seconds=3)              # une fin datée juste avant son enregistrement n'est pas manquée
    if since is None:
        return FailuresOut(items=[], until=until)
    since = max(since if since.tzinfo else since.replace(tzinfo=timezone.utc), until - timedelta(hours=1))
    return FailuresOut(items=failures_for(db, principal.user, since, until) if since < until else [], until=max(since, until))


class ActiveCounts(BaseModel):
    failed: int = 0
    processing: int = 0
    pending: int = 0


class ActiveJobsOut(ActiveCounts):
    workflows: ActiveCounts | None = Field(None, description="jobs des workflows ; absent sans le droit « Workflows : voir »")


@router.get("/jobs/active", response_model=ActiveJobsOut, response_model_exclude_none=True)
def active_jobs(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(require_scope("read"))]) -> ActiveJobsOut:
    """Jobs visibles en échec, en cours et en attente, envois « Send to » compris, et à part ceux des workflows (pastilles de
    la navigation, demandées toutes les 30 s par chaque session). Les jobs terminés, presque tous, ne sont pas comptés : le coût ne suit pas la médiathèque."""
    readable, _ = _rights_lookup(db, principal)
    states = (DerivativeStatus.FAILED, DerivativeStatus.PROCESSING, DerivativeStatus.PENDING)
    out = {s.value: 0 for s in states}
    for query in (select(Derivative.status, func.count()).join(Asset, Asset.id == Derivative.asset_id)
                  .where(Derivative.status.in_(states), Derivative.removed_at.is_(None)).group_by(Derivative.status),
                  select(SendJob.status, func.count()).join(Asset, Asset.id == SendJob.asset_id)
                  .where(SendJob.status.in_(list(out))).group_by(SendJob.status)):
        if readable is not None:
            query = query.where(in_folders(db, Asset.folder_id, readable))
        for state, n in db.execute(query):
            out[getattr(state, "value", state)] += n
    workflows = None
    if has_capability(db, principal, "workflows.view"):
        from mam.api.workflow_routes import _visible_runs
        runs = _visible_runs(db, principal).where(WorkflowRun.status.in_(("pending", "running", "failed")))
        n = dict(db.execute(runs.with_only_columns(WorkflowRun.status, func.count()).group_by(WorkflowRun.status)).tuples().all())
        workflows = ActiveCounts(failed=n.get("failed", 0), processing=n.get("running", 0), pending=n.get("pending", 0))
    return ActiveJobsOut(**out, workflows=workflows)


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
    visible = [Derivative.removed_at.is_(None)] + ([] if readable is None else [in_folders(db, Asset.folder_id, readable)])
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
                      .options(load_only(Asset.id, Asset.code, Asset.title, Asset.mime_type, Asset.folder_id))).all() if page_ids else []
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
    pivot_on = get_pivot_settings(db)["profile"] != PIVOT_NONE
    return JobListOut(items=[_job_out(d, a, rights, pivot_on) for d, a in rows], total=total, limit=limit, offset=offset,
                      counts=counts)


@router.patch("/jobs/{job_id}", response_model=JobOut, responses={409: {"description": "job terminé"}})
def set_job_priority(job_id: uuid.UUID, body: PriorityIn, db: Annotated[Session, Depends(get_db)],
                     queue: Annotated[TaskQueue, Depends(get_queue)],
                     principal: Annotated[Principal, Depends(require_scope("edit"))]) -> JobOut:
    """Priorité d'un job (vignette, proxy, format pivot) : pris avant les jobs en attente moins prioritaires. Un job en
    cours n'est pas interrompu ; sur un job en échec, elle sert à sa relance."""
    check_capability(db, principal, "jobs.retry")
    deriv = db.get(Derivative, job_id)
    if deriv is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job introuvable")
    asset = _asset_for(db, principal, deriv.asset_id, Right.EDIT)
    if deriv.status is DerivativeStatus.READY:
        raise HTTPException(status.HTTP_409_CONFLICT, "job terminé : sa priorité ne change plus")
    before, deriv.priority = name_of(deriv.priority), LEVELS[body.priority]
    db.commit()
    try:
        queue.prioritize(DERIVE_QUEUE, deriv.kind.value, str(asset.id), deriv.priority)
    except Exception as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "file de tâches indisponible ; réessayez dans un instant") from exc
    audit_event(db, "job_priority_changed", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                job_id=str(deriv.id), kind=deriv.kind.value, previous=before, priority=body.priority,
                token_id=str(principal.token.id) if principal.token else None)
    _, rights = _rights_lookup(db, principal)
    return _job_out(deriv, asset, rights)


@router.post("/jobs/{job_id}/retry", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
def retry_job(job_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
              queue: Annotated[TaskQueue, Depends(get_queue)],
              principal: Annotated[Principal, Depends(require_scope("edit"))]) -> JobOut:
    """Relance un job en échec. Ligne verrouillée : deux relances simultanées n'en produisent qu'une
    (la seconde reçoit 409) ; la file refuse aussi une tâche déjà en attente."""
    check_capability(db, principal, "jobs.retry")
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
    if deriv.kind is not DerivativeKind.WAVEFORM:             # forme d'onde : calculée sur le proxy
        not_archived(asset)
    if deriv.kind is DerivativeKind.PIVOT and get_pivot_settings(db)["profile"] == PIVOT_NONE:
        # Le transcoder ignorerait la tâche : le job resterait « en attente » sans fin.
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "aucun format pivot configuré dans Paramètres : rien à relancer")
    deriv.status, deriv.error, deriv.progress, deriv.removed_at = DerivativeStatus.PENDING, None, None, None
    db.commit()  # état `pending` d'abord : si la file est indisponible, le rattrapage relancera
    try:
        queue.enqueue(DERIVE_QUEUE, deriv.kind.value, str(asset.id))
        if deriv.priority:
            queue.prioritize(DERIVE_QUEUE, deriv.kind.value, str(asset.id), deriv.priority)
    except Exception as exc:
        log.exception("relance du job refusée : file Redis indisponible (réponse 503 à l'utilisateur)", extra={"event": "job_retry_queue_unavailable", "action": "si le message se répète : vérifier le service Redis", "asset_id": str(asset.id)})
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "file de tâches indisponible ; la relance sera reprise automatiquement") from exc
    audit_event(db, "job_retried", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                job_id=str(deriv.id), kind=deriv.kind.value,
                token_id=str(principal.token.id) if principal.token else None)
    _, rights = _rights_lookup(db, principal)
    return _job_out(deriv, asset, rights)


@router.delete("/jobs/{job_id}", status_code=status.HTTP_204_NO_CONTENT,
               responses={409: {"description": "job en cours d'exécution : attendre sa fin"}})
def delete_job(job_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
               principal: Annotated[Principal, Depends(require_scope("delete"))]) -> Response:
    """« Supprimer le job » (page Jobs) : le retire de la liste. Droit `delete` sur le dossier de l'asset.

    Rien n'est détruit : une vignette, un proxy ou un format pivot déjà produits restent sur la fiche du média.
    Job en attente : annulé (marqué en échec « annulé », la tâche encore en file est ignorée par le worker).
    Job en cours d'exécution : refusé (409), pour ne pas laisser un conteneur FFmpeg produire un résultat orphelin.
    Une nouvelle demande (relance, régénération, réindexation) fait réapparaître le job."""
    check_capability(db, principal, "jobs.remove")
    deriv = db.get(Derivative, job_id, with_for_update=True)
    if deriv is None or deriv.removed_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job introuvable")
    asset = _asset_for(db, principal, deriv.asset_id, Right.DELETE)  # 404 si illisible, 403 (audité) sans droit
    if deriv.status is DerivativeStatus.PROCESSING:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "job en cours d'exécution : attendre sa fin (ou son échec) pour le supprimer")
    cancelled = deriv.status is DerivativeStatus.PENDING
    # Passage conditionnel : un worker qui vient de démarrer le job (processing) l'emporte, quelle que soit la base.
    values = {"removed_at": utcnow()}
    if cancelled:
        values.update(status=DerivativeStatus.FAILED, progress=None, error="annulé : job supprimé de la page Jobs avant son démarrage")
    won = db.execute(update(Derivative).where(Derivative.id == deriv.id, Derivative.status == deriv.status,
                                              Derivative.removed_at.is_(None))
                     .values(**values).execution_options(synchronize_session=False)).rowcount
    if won != 1:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "le job vient de changer d'état : actualiser la liste")
    db.commit()
    audit_event(db, "job_deleted", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                job_id=str(deriv.id), kind=deriv.kind.value, previous_status=deriv.status.value, cancelled=cancelled,
                token_id=str(principal.token.id) if principal.token else None)
    log.info("job retiré de la page Jobs%s", " (annulé avant démarrage)" if cancelled else "",
             extra={"event": "job_deleted", "asset_id": str(asset.id), "kind": deriv.kind.value, "cancelled": cancelled})
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# Dérivés régénérables à la demande, avec les types de média détectés qui les acceptent (comme le worker,
# mam.transcoder.worker.SPECS : format, extension de la clé de stockage fixe, types acceptés).
REGENERABLE = {
    DerivativeKind.THUMBNAIL: ("jpeg", "jpg", ("video", "image")),
    DerivativeKind.PROXY: ("mp4", "mp4", ("video",)),
}
KIND_LABEL = {DerivativeKind.THUMBNAIL: "la vignette", DerivativeKind.PROXY: "le proxy"}


class RegenerateIn(BaseModel):
    replace: bool = Field(False, description="confirmer le remplacement d'un dérivé déjà prêt")


@router.post("/assets/{asset_id}/derivatives/{kind}/regenerate", response_model=JobOut,
             status_code=status.HTTP_202_ACCEPTED,
             responses={409: {"description": "déjà en cours, confirmation de remplacement requise, ou média non pris en charge"}})
def regenerate_derivative(asset_id: uuid.UUID, kind: DerivativeKind, db: Annotated[Session, Depends(get_db)],
                          queue: Annotated[TaskQueue, Depends(get_queue)],
                          principal: Annotated[Principal, Depends(require_scope("edit"))],
                          body: RegenerateIn | None = None) -> JobOut:
    """Relance la création de la vignette ou du proxy d'un asset (menu contextuel de l'interface).

    Droit `edit` sur le dossier de l'asset. Anti-doublon : ligne du dérivé verrouillée, refus (409) si un job
    équivalent est déjà en attente ou en cours, et la file refuse une tâche identique déjà présente. Un dérivé
    déjà prêt n'est remplacé qu'avec `replace: true` (409 sinon). Le job passe par la file `derive` : la limite
    globale de conteneurs FFmpeg est appliquée par les workers, l'excédent attend en file."""
    check_capability(db, principal, "jobs.retry")
    if kind not in REGENERABLE:
        raise HTTPException(422, "seuls la vignette et le proxy se relancent ici")
    fmt, ext, accepted = REGENERABLE[kind]
    asset = _asset_for(db, principal, asset_id, Right.EDIT)  # 404 si illisible, 403 (audité) sans droit edit
    if asset.status is not AssetStatus.INDEXED:
        raise HTTPException(status.HTTP_409_CONFLICT, "l'indexation du média doit d'abord réussir (relancer depuis sa fiche)")
    if (asset.media_metadata or {}).get("detected_kind") not in accepted:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{KIND_LABEL[kind]} n'est pas disponible pour ce type de média")
    not_archived(asset)                              # l'original n'est plus là : le proxy en place serait perdu
    deriv = db.scalar(select(Derivative).where(Derivative.asset_id == asset.id, Derivative.kind == kind).with_for_update())
    if deriv is None:
        deriv = Derivative(asset_id=asset.id, kind=kind, format=fmt, attempts=0,
                           storage_key=f"derivatives/{asset.id}/{kind.value}.{ext}")
        db.add(deriv)
    elif deriv.status in (DerivativeStatus.PENDING, DerivativeStatus.PROCESSING):
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"un job équivalent est déjà {'en cours' if deriv.status is DerivativeStatus.PROCESSING else 'en attente'}")
    elif deriv.status is DerivativeStatus.READY and not (body and body.replace):
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"{KIND_LABEL[kind]} existe déjà : confirmer son remplacement")
    replaced = deriv.status is DerivativeStatus.READY
    if deriv.id is not None:
        # Passage conditionnel à `pending` (en plus du verrou) : deux demandes simultanées, une seule l'emporte,
        # quelle que soit la base.
        won = db.execute(update(Derivative).where(Derivative.id == deriv.id, Derivative.status == deriv.status)
                         .values(status=DerivativeStatus.PENDING, error=None, progress=None, removed_at=None)
                         .execution_options(synchronize_session=False)).rowcount
        if won != 1:
            db.rollback()
            raise HTTPException(status.HTTP_409_CONFLICT, "un job équivalent vient d'être lancé")
    else:
        deriv.status, deriv.error, deriv.progress = DerivativeStatus.PENDING, None, None
    try:
        db.commit()  # état `pending` d'abord : si la file est indisponible, le rattrapage relancera
    except IntegrityError as exc:  # création simultanée du même dérivé : une seule demande l'emporte
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "un job équivalent vient d'être lancé") from exc
    db.refresh(deriv)
    try:
        queue.enqueue(DERIVE_QUEUE, kind.value, str(asset.id))
    except Exception as exc:
        log.exception("régénération refusée : file Redis indisponible (réponse 503 à l'utilisateur)", extra={"event": "regenerate_queue_unavailable", "action": "si le message se répète : vérifier le service Redis", "asset_id": str(asset.id)})
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "file de tâches indisponible ; la relance sera reprise automatiquement") from exc
    audit_event(db, "derivative_regenerated", user_id=str(principal.user.id), target_type="asset",
                target_id=str(asset.id), job_id=str(deriv.id), kind=kind.value, replaced=replaced,
                token_id=str(principal.token.id) if principal.token else None)
    _, rights = _rights_lookup(db, principal)
    return _job_out(deriv, asset, rights)
