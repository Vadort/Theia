"""Moteur de workflows : création des exécutions (dans la transaction de l'événement) et exécution des étapes.

Un workflow est un graphe de briques (mam.workflows.bricks). Un « job » (une exécution) part du déclencheur ; à
chaque brique terminée, il passe aux briques reliées à la sortie choisie (plusieurs : branches parallèles). Une
étape (WorkflowStep) = le passage du job sur une brique, créée à son arrivée, une seule fois par brique.

Fiabilité (une étape n'est ni perdue ni faite deux fois) :
- Une exécution est créée DANS la transaction de l'événement déclencheur (indexation terminée : mam.indexer), avec
  ses premières étapes ; clé unique par workflow et par événement (`trigger_key`) : pas de doublon si l'indexation
  est rejouée.
- Le service workflow prend une étape prête avec `SELECT … FOR UPDATE SKIP LOCKED` (plusieurs fils ou réplicas
  sans s'attendre ni se marcher dessus), exécute l'action dans la même session, marque l'étape terminée et crée les
  étapes suivantes, puis valide le tout en une transaction. Panne au milieu : rien n'est validé, l'étape est reprise.
- Échec : transaction annulée (l'action ne laisse aucune trace), puis l'échec est noté à part, seulement si l'étape
  n'a pas changé entre-temps. Échec transitoire : nouvel essai avec délai croissant (WORKFLOW_MAX_ATTEMPTS) ; échec
  définitif (droit retiré, média supprimé…) : étape et exécution en échec, les autres branches sont abandonnées
  (relance possible depuis la page : l'étape en échec et les branches abandonnées repartent).

États d'une étape : ready (en attente) · joining (en attente des autres branches) · running (en action) ·
on_hold (en pause) · succeeded · failed · cancelled (abandonnée).

Jonction : une brique où arrivent plusieurs liens attend toutes les branches qui peuvent encore l'atteindre ; une
branche qui n'y arrivera jamais (autre sortie choisie, brique abandonnée) n'est pas attendue.

Déclencheur « Recherche enregistrée » : toutes les WORKFLOW_SEARCH_SECONDS, chaque workflow actif évalue sa recherche
(en SQL, avec les droits de son propriétaire) sur les médias prêts qui n'ont pas encore son mot-clé anti-boucle ; pour
chacun, le mot-clé est posé et le job créé dans la même transaction (verrou sur le workflow : un seul réplica évalue).

Charge : le moteur ne fait que des requêtes courtes ; le travail lourd (Send to) est mis en file pour le worker.
WORKFLOW_CONCURRENCY borne le nombre d'étapes exécutées en même temps.
"""
import logging
import signal
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.models import NO_FOLDER, Asset, User, Workflow, WorkflowRun, WorkflowStep
from mam.workflows import flow
from mam.workflows.bricks import (ACTIONS, BrickError, Postpone, StepContext, incoming, node_of, reachable, run_action,
                                  successors, trigger_matches, trigger_node)

log = logging.getLogger("mam.workflows")

ACTIVE_RUN = ("pending", "running")
FINISHED_RUN = ("succeeded", "failed", "cancelled")
ACTIVE_STEP = ("ready", "joining", "running", "on_hold")
PICKABLE_STEP = ("ready", "running", "on_hold")         # « joining » attend la libération par _release_joins
BACKOFF_SECONDS = 30
STOP_WAIT_SECONDS = 25                                    # sous stop_grace_period (30 s)
ABORTED_BY_FAILURE = "abandonnée : une autre branche a échoué"
ABORTED_BY_END = "abandonnée : fin du workflow atteinte sur une autre branche"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --- Création des exécutions et des étapes --------------------------------------------------------------------------

def _add_step(db: Session, run: WorkflowRun, node_id: str, from_node: str | None) -> WorkflowStep | None:
    """Arrivée du job sur une brique : une étape prête, sauf si le job y est déjà passé (jonction de branches)."""
    node = node_of(run.graph, node_id)
    if node is None:
        return None
    exists = db.scalar(select(WorkflowStep.id).where(WorkflowStep.run_id == run.id, WorkflowStep.node_id == node_id))
    if exists is not None:
        return None
    position = db.scalar(select(func.count()).select_from(WorkflowStep).where(WorkflowStep.run_id == run.id)) or 0
    joining = len({e["from"] for e in incoming(run.graph, node_id)}) > 1
    step = WorkflowStep(run_id=run.id, position=position, node_id=node_id, from_node_id=from_node, brick=node["brick"],
                        params=node.get("params") or {}, status="joining" if joining else "ready", attempts=0)
    try:
        with db.begin_nested():               # deux branches qui arrivent en même temps : une seule étape
            db.add(step)
            db.flush()
    except IntegrityError:
        return None
    return step


def _release_joins(db: Session, run: WorkflowRun) -> None:
    """Jonctions : une étape « joining » devient prête quand aucune de ses branches entrantes encore attendues ne
    peut plus arriver (brique d'origine terminée, ou plus atteignable depuis les briques actives)."""
    steps = list(db.scalars(select(WorkflowStep).where(WorkflowStep.run_id == run.id)))
    by_node = {s.node_id: s for s in steps}
    for step in [s for s in steps if s.status == "joining"]:
        active = [s.node_id for s in steps if s.status in ACTIVE_STEP and s.id != step.id]
        waiting = False
        for edge in incoming(run.graph, step.node_id):
            src = by_node.get(edge["from"])
            if src is not None and src.status in ("succeeded", "failed", "cancelled"):
                continue                                # déjà passé (ou ne passera plus) par cette branche
            if any(reachable(run.graph, a, edge["from"]) for a in active):
                waiting = True
                break
        if not waiting:
            step.status = "ready"


def run_clip(run: WorkflowRun) -> dict | None:
    """Segment d'une exécution sur un subclip : {id, title, tc_in, tc_out} ; None pour le média entier."""
    if run.clip_in is None or run.clip_out is None:
        return None
    return {"id": str(run.subclip_id) if run.subclip_id else None, "title": run.subclip_title or "",
            "tc_in": float(run.clip_in), "tc_out": float(run.clip_out)}


def create_run(db: Session, workflow: Workflow, asset: Asset | None, trigger_key: str, triggered_by: str,
               started_by: uuid.UUID | None = None, clip: dict | None = None, graph: dict | None = None) -> WorkflowRun:
    """Exécution (copie du graphe actuel) et ses premières étapes, dans la transaction de l'appelant. `clip` :
    exécution sur un subclip ({id, title, tc_in, tc_out}), segment copié au lancement. `graph` : à la place de celui du workflow (boutons)."""
    from mam.encode_profiles import expand_graph
    from mam.projects import not_sendable
    from mam.subclips import clip_of
    if reason := not_sendable(asset):
        raise BrickError(reason)
    own = clip_of(db, asset)
    if own is not None:                                  # média enfant : toujours limité à son segment
        clip = {"id": str(own.id), "title": asset.title, "tc_in": own.tc_in, "tc_out": own.tc_out}
    clip = clip or {}
    graph = graph or workflow.graph
    run = WorkflowRun(id=uuid.uuid4(), workflow_id=workflow.id, workflow_version=workflow.version, graph=expand_graph(db, graph),
                      asset_id=asset.id if asset else None,
                      folder_id=(asset.folder_id or NO_FOLDER) if asset else None, trigger_key=trigger_key[:200], triggered_by=triggered_by,
                      started_by=started_by, status="pending", current_step=0,
                      subclip_id=uuid.UUID(str(clip["id"])) if clip.get("id") else None, subclip_title=clip.get("title"),
                      clip_in=clip.get("tc_in"), clip_out=clip.get("tc_out"))
    db.add(run)
    db.flush()
    start = trigger_node(graph)
    for node_id in successors(graph, start["id"]) if start else []:
        _add_step(db, run, node_id, start["id"])
    db.flush()
    _release_joins(db, run)
    return run


def on_asset_ready(db: Session, asset: Asset) -> int:
    """Indexation terminée (appelé par l'indexer AVANT sa validation) : une exécution par workflow actif dont le
    déclencheur « Média prêt » correspond. Une seule par version du fichier : relancer l'indexation ne relance pas
    le workflow ; une nouvelle version du fichier le relance. Ne lève jamais d'exception (l'indexation passe d'abord)."""
    from mam.workflows import loops
    created = 0
    try:
        with db.begin_nested():
            workflows = [w for w in db.scalars(select(Workflow).where(Workflow.enabled.is_(True)))
                         if (w.trigger or {}).get("brick") == "asset.ready"]
            for wf in workflows:
                if not trigger_matches(db, wf.trigger, asset):
                    continue
                key = f"asset.ready:{asset.id}:v{asset.file_version or 1}"
                exists = db.scalar(select(WorkflowRun.id).where(WorkflowRun.workflow_id == wf.id, WorkflowRun.trigger_key == key))
                if exists is None:
                    run = loops.launch(db, wf, asset, key, "asset.ready")
                    created += run is not None and run.status != "failed"
    except Exception:
        log.exception("workflows non déclenchés pour le média %s", asset.id,
                      extra={"event": "workflow_trigger_failed", "asset_id": str(asset.id),
                             "action": "vérifier la base ; relancer le workflow à la main depuis la page Workflows"})
        return 0
    if created:
        log.info("workflows déclenchés : %d", created, extra={"event": "workflow_triggered", "asset_id": str(asset.id), "runs": created})
    return created


def poll_saved_searches(session_factory: Callable[[], Session], batch: int = 100) -> int:
    """Déclencheur « Recherche enregistrée » : un passage sur tous les workflows actifs qui l'utilisent. Renvoie le
    nombre de jobs créés. Chaque workflow est traité dans sa propre transaction, sous verrou (SKIP LOCKED)."""
    from mam.models import SavedSearch
    from mam.permissions import readable_folder_ids
    from mam.search.query import sql_search
    from mam.search.saved import SavedSearchInvalid, to_search_params
    from mam.workflows import loops
    from mam.workflows.bricks import add_tag
    with session_factory() as db:
        ids = [w.id for w in db.scalars(select(Workflow).where(Workflow.enabled.is_(True)))
               if (w.trigger or {}).get("brick") == "search.match"]
    created = 0
    for wf_id in ids:
        with session_factory() as db:
            wf = db.scalar(select(Workflow).where(Workflow.id == wf_id, Workflow.enabled.is_(True))
                           .with_for_update(skip_locked=True))
            if wf is None:
                continue                                 # désactivé entre-temps, ou évalué par un autre réplica
            params = (wf.trigger or {}).get("params") or {}
            try:
                owner = _owner(db, wf)
                saved = db.get(SavedSearch, uuid.UUID(params.get("saved_search_id") or ""))
                if saved is None:
                    raise BrickError("recherche enregistrée supprimée")
                search = to_search_params(db, saved.params, exclude_tag=params.get("tag"), limit=batch, only_ready=True)
            except (BrickError, SavedSearchInvalid, ValueError) as exc:
                log.warning("workflow non évalué : %s", exc, extra={"event": "workflow_search_skipped", "workflow_id": str(wf.id),
                            "action": "corriger le déclencheur du workflow (page Workflows)"})
                continue
            readable = None if owner.user.is_admin else readable_folder_ids(db, owner)
            if readable is not None and not readable:
                continue
            assets, _ = sql_search(db, search, readable)
            for asset in assets:
                add_tag(asset, params["tag"])
                loops.launch(db, wf, asset, f"search.match:{asset.id}:{uuid.uuid4().hex[:12]}", "search.match")
            db.commit()
            if assets:
                created += len(assets)
                log.info("workflow déclenché par sa recherche : %d média(s)", len(assets),
                         extra={"event": "workflow_triggered", "workflow_id": str(wf_id), "runs": len(assets)})
    return created


def poll_schedules(session_factory: Callable[[], Session], now: datetime | None = None) -> int:
    """Déclencheur « Planifié » : une exécution par échéance (sans média) ou par média du dossier. Échéances calées
    sur l'horloge (multiples de l'intervalle depuis l'époque Unix, UTC) ; la clé `schedule:<échéance>` (unique par
    workflow) garantit une seule exécution par échéance, même avec plusieurs réplicas ou après un redémarrage. Une
    échéance antérieure au dernier enregistrement du workflow est ignorée (pas de rattrapage à l'activation)."""
    from sqlalchemy.exc import IntegrityError

    from mam.permissions import readable_folder_ids
    from mam.workflows.bricks import SCHEDULE_MAX_ASSETS, schedule_period, scheduled_assets
    now = now or datetime.now(timezone.utc)
    with session_factory() as db:
        ids = [w.id for w in db.scalars(select(Workflow).where(Workflow.enabled.is_(True)))
               if (w.trigger or {}).get("brick") == "schedule.interval"]
    created = 0
    for wf_id in ids:
        with session_factory() as db:
            wf = db.scalar(select(Workflow).where(Workflow.id == wf_id, Workflow.enabled.is_(True))
                           .with_for_update(skip_locked=True))
            if wf is None:
                continue
            params = (wf.trigger or {}).get("params") or {}
            period = schedule_period(params)
            slot = int(now.timestamp()) // period
            due = datetime.fromtimestamp(slot * period, timezone.utc)
            changed = wf.updated_at if wf.updated_at.tzinfo else wf.updated_at.replace(tzinfo=timezone.utc)
            if due < changed:
                continue                                 # première échéance : celle qui suit l'enregistrement
            key = f"schedule:{slot}"
            if db.scalar(select(WorkflowRun.id).where(WorkflowRun.workflow_id == wf.id,
                                                      (WorkflowRun.trigger_key == key)
                                                      | WorkflowRun.trigger_key.startswith(key + ":")).limit(1)):
                continue                                 # échéance déjà traitée
            try:
                if params.get("target") == "folder":
                    owner = _owner(db, wf)
                    readable = None if owner.user.is_admin else readable_folder_ids(db, owner)
                    assets = scheduled_assets(db, params, readable)
                    for asset in assets:
                        create_run(db, wf, asset, f"{key}:{asset.id}", "schedule.interval")
                    n = len(assets)
                    if not n:
                        continue                         # aucun média : réévalué au passage suivant de l'échéance
                    if n >= SCHEDULE_MAX_ASSETS:
                        log.warning("workflow planifié : %d médias au plus par échéance, les plus anciens d'abord", n,
                                    extra={"event": "workflow_schedule_capped", "workflow_id": str(wf_id),
                                           "action": "restreindre le dossier ou le type de média du déclencheur"})
                else:
                    create_run(db, wf, None, key, "schedule.interval")
                    n = 1
                db.commit()
            except IntegrityError:
                db.rollback()                            # un autre réplica a pris cette échéance
                continue
            except BrickError as exc:
                db.rollback()
                log.warning("workflow planifié non lancé : %s", exc, extra={"event": "workflow_schedule_skipped",
                            "workflow_id": str(wf_id), "action": "corriger le workflow (page Workflows)"})
                continue
            created += n
            log.info("workflow planifié lancé : %d exécution(s)", n,
                     extra={"event": "workflow_triggered", "workflow_id": str(wf_id), "runs": n, "trigger": "schedule.interval"})
    return created


def run_search_trigger(session_factory: Callable[[], Session], stop: threading.Event, interval: float) -> None:
    last_sweep = 0.0
    while not stop.is_set():
        try:
            poll_saved_searches(session_factory)
        except Exception:
            log.exception("déclencheur « recherche enregistrée » : erreur (nouvel essai)", extra={"event": "workflow_search_error"})
        try:
            poll_schedules(session_factory)
        except Exception:
            log.exception("déclencheur « Planifié » : erreur (nouvel essai)", extra={"event": "workflow_schedule_error"})
        if time.monotonic() - last_sweep > 600:
            last_sweep = time.monotonic()
            try:
                from mam.retention import get_config
                with session_factory() as db:
                    files_days = get_config(db)["files_days"]
                sweep_work_files(session_factory, files_days)
                if files_days:                           # 0 : fichiers des workflows gardés
                    sweep_intermediates(session_factory)
            except Exception:
                log.exception("nettoyage des fichiers de travail des workflows : erreur (nouvel essai)",
                              extra={"event": "workflow_files_sweep_error"})
            try:
                from mam.tams import sweep_live
                sweep_live(session_factory)
            except Exception:
                log.exception("nettoyage des segments de direct gardés pour TAMS : erreur (nouvel essai)", extra={"event": "tams_live_sweep_error"})
        stop.wait(interval)


def work_keys(job) -> set[str]:
    """Fichiers de travail (« workflow/… ») d'un travail média : sortie (Transcoder, rewrap, timecode, slate…),
    fichiers d'une transcription (srt, vtt, txt), sidecars déposés par Send to ou « Écrire un fichier compagnon »."""
    p, r = job.params or {}, job.result or {}
    keys = {p.get("output_key"), p.get("source_key") if job.kind == "deposit" else None,
            (r.get("file") or {}).get("key")}
    if isinstance(r.get("files"), dict):
        keys.update(f.get("key") for f in r["files"].values() if isinstance(f, dict))
    if job.kind == "deposit":
        keys.update(f.get("source_key") for f in p.get("files") or [] if isinstance(f, dict))
    keys.update(p.get("cleanup") or [])
    return {k for k in keys if isinstance(k, str) and k.startswith("workflow/")}


def sweep_work_files(session_factory: Callable[[], Session], days: int, now: datetime | None = None,
                     storage=None, batch: int = 200, max_batches: int = 50) -> int:
    """Fichiers produits par les briques (stockage objet, « workflow/… ») : supprimés quand l'exécution est terminée
    depuis `days` jours — la conservation des jobs de workflow (mam.retention) — ou a été supprimée, sauf s'ils sont devenus
    l'original, une version ou un dérivé d'un asset. `days` = 0 : seulement ceux des exécutions supprimées.
    Lots de `batch` travaux, enchaînés jusqu'à épuisement (au plus `max_batches` par passage) : un seul lot toutes les
    10 min laissait des milliers de fichiers en place pendant des heures après la suppression de jobs."""
    removed = 0
    for _ in range(max_batches):
        jobs, n = _sweep_batch(session_factory, days, now or utcnow(), storage, batch)
        removed += n
        if jobs < batch:
            break
    if removed:
        log.info("fichiers de travail des workflows supprimés : %d", removed, extra={"event": "workflow_files_swept",
                                                                                  "count": removed})
    return removed


INTERMEDIATE_AFTER = timedelta(hours=24)
INTERMEDIATE_WINDOW = timedelta(days=3)              # au-delà : déjà vu par un passage précédent


def _produced(job) -> str | None:
    """Vidéo ou son de travail produit par ce travail (ni sous-titres, ni rapport)."""
    from mam.workflows.media_bricks import NON_MEDIA_EXTS
    f = (job.result or {}).get("file")
    key = f.get("key") if isinstance(f, dict) else None
    if not isinstance(key, str) or not key.startswith("workflow/"):
        return None
    ext = str(f.get("ext") or key.rsplit(".", 1)[-1]).lower()
    return None if ext in NON_MEDIA_EXTS else key


def sweep_intermediates(session_factory: Callable[[], Session], now: datetime | None = None, storage=None) -> int:
    """Fichiers intermédiaires d'une exécution réussie depuis 24 h : une vidéo reprise par une brique suivante, qui en a fait
    une autre. Le dernier fichier de chaque branche, les sous-titres, les rapports et tout ce qu'un média désigne restent
    jusqu'à la durée de conservation ; une exécution en échec garde tout (relance depuis la brique en échec)."""
    from mam.models import WorkflowMediaJob
    from mam.storage_refs import still_used
    now = now or utcnow()
    removed = 0
    with session_factory() as db:
        runs = select(WorkflowRun.id).where(WorkflowRun.status == "succeeded", WorkflowRun.finished_at < now - INTERMEDIATE_AFTER,
                                            WorkflowRun.finished_at > now - INTERMEDIATE_WINDOW)
        jobs = list(db.scalars(select(WorkflowMediaJob).where(WorkflowMediaJob.run_id.in_(runs), WorkflowMediaJob.status == "done",
                                                              WorkflowMediaJob.cleaned.is_(False))))
        reused = {(j.run_id, (j.params or {}).get("source_key")) for j in jobs if _produced(j)}
        todo = [(j, key) for j in jobs if (key := _produced(j)) and (j.run_id, key) in reused and work_keys(j) == {key}]
        used = still_used(db, [key for _, key in todo])
        for job, key in todo:
            if key in used:
                continue
            if storage is None:
                from mam.storage import get_storage
                storage = get_storage()
            try:
                storage.delete(key)
            except Exception:
                log.warning("fichier intermédiaire d'un workflow non supprimé (nouvel essai plus tard)",
                            extra={"event": "workflow_file_orphan", "key": key})
                continue
            job.cleaned = True
            removed += 1
        db.commit()
    if removed:
        log.info("fichiers intermédiaires des workflows supprimés : %d", removed, extra={"event": "workflow_intermediates_swept", "count": removed})
    return removed


def _sweep_batch(session_factory: Callable[[], Session], days: int, now: datetime, storage, batch: int) -> tuple[int, int]:
    """Un lot : (travaux examinés, fichiers supprimés). Un travail dont un fichier n'a pas pu être supprimé reste à
    nettoyer (nouvel essai au passage suivant, pas dans ce passage)."""
    from mam.models import WorkflowMediaJob
    from mam.storage_refs import still_used
    gone = WorkflowRun.id.is_(None)                    # exécution supprimée (run_id vidé ou ligne absente)
    removed = 0
    # Média supprimé (fiche ou brique « Supprimer ») : fichiers inutiles dès la fin du job, sauf si celui-ci a continué
    # sur un autre média.
    dropped = and_(WorkflowMediaJob.discard.is_(True), WorkflowRun.finished_at.is_not(None),
                   ~select(Asset.id).where(Asset.id == WorkflowRun.asset_id).exists())
    with session_factory() as db:
        jobs = list(db.scalars(select(WorkflowMediaJob).outerjoin(WorkflowRun, WorkflowRun.id == WorkflowMediaJob.run_id)
                               .where(WorkflowMediaJob.cleaned.is_(False),
                                      WorkflowMediaJob.status.in_(("done", "failed", "cancelled")),
                                      or_(gone, dropped, WorkflowRun.finished_at < now - timedelta(days=days)) if days > 0
                                      else or_(gone, dropped))
                               .order_by(WorkflowMediaJob.created_at, WorkflowMediaJob.id)
                               .limit(batch)))
        if not jobs:
            return 0, 0
        keys = {j.id: work_keys(j) for j in jobs}
        used = still_used(db, [k for ks in keys.values() for k in ks])
        if storage is None:
            from mam.storage import get_storage
            storage = get_storage()
        stuck = 0
        for job in jobs:
            failed = False
            for key in keys[job.id] - used:
                try:
                    storage.delete(key)
                    removed += 1
                except Exception:
                    failed = True
                    log.warning("fichier de travail d'un workflow non supprimé (nouvel essai plus tard)",
                                extra={"event": "workflow_file_orphan", "key": key})
            if not failed:
                job.cleaned = True
            else:
                stuck += 1
        db.commit()
    # Lot dont des fichiers résistent : ne pas boucler dessus dans ce passage (ils seraient repris au lot suivant).
    return (len(jobs) if not stuck else 0), removed


# --- Exécution d'une étape ------------------------------------------------------------------------------------------

def _label(brick: str) -> str:
    return ACTIONS[brick][0].label if brick in ACTIONS else brick


def _owner(db: Session, wf: Workflow, run: WorkflowRun | None = None) -> Principal:
    owner = run.started_by if wf.builtin and run is not None else wf.owner_id
    user = db.get(User, owner) if owner else None
    if wf.builtin and (user is None or not user.is_active):
        raise BrickError("le compte qui a lancé ce job est supprimé ou désactivé")
    if user is None or not user.is_active:
        raise BrickError("le compte propriétaire du workflow est supprimé ou désactivé : réenregistrez le workflow "
                         "avec un compte actif")
    return Principal(user=user)


def _ready_query(now: datetime):
    # Priorité, puis exécutions les plus anciennes d'abord (premier arrivé, premier servi) ; verrou sur l'étape seulement.
    return (select(WorkflowStep).join(WorkflowRun, WorkflowRun.id == WorkflowStep.run_id)
            .where(WorkflowStep.status.in_(PICKABLE_STEP),
                   or_(WorkflowStep.next_attempt_at.is_(None), WorkflowStep.next_attempt_at <= now))
            .order_by(WorkflowRun.priority.desc(), WorkflowRun.created_at, WorkflowStep.position, WorkflowStep.id)
            .limit(1).with_for_update(skip_locked=True, of=WorkflowStep))


def set_priority(db: Session, run: WorkflowRun, level: int) -> None:
    """Priorité d'une exécution et de ses sous-workflows encore actifs (sinon elle attendrait un enfant moins prioritaire)."""
    todo, seen = [run], set()
    while todo:
        current = todo.pop()
        if current.id in seen:
            continue
        seen.add(current.id)
        current.priority = level
        todo += db.scalars(select(WorkflowRun).where(WorkflowRun.triggered_by == "workflow.call", WorkflowRun.status.in_(ACTIVE_RUN),
                                                     WorkflowRun.trigger_key.contains(f":{current.id}:")))


def _abort_others(db: Session, run: WorkflowRun, keep: uuid.UUID | None, reason: str, now: datetime) -> None:
    q = update(WorkflowStep).where(WorkflowStep.run_id == run.id, WorkflowStep.status.in_(ACTIVE_STEP))
    if keep is not None:
        q = q.where(WorkflowStep.id != keep)
    db.execute(q.values(status="cancelled", error=reason, finished_at=now).execution_options(synchronize_session=False))
    from mam.models import WorkflowMediaJob
    # Travaux média pas encore commencés : annulés avec leur étape. Ceux en cours : arrêtés par le transcoder (Abandoned).
    dropped = select(WorkflowStep.id).where(WorkflowStep.run_id == run.id, WorkflowStep.status == "cancelled")
    db.execute(update(WorkflowMediaJob).where(WorkflowMediaJob.run_id == run.id, WorkflowMediaJob.status == "pending",
                                              WorkflowMediaJob.step_id.in_(dropped))
               .values(status="cancelled", detail="étape annulée", finished_at=now).execution_options(synchronize_session=False))


def process_one(session_factory: Callable[[], Session], max_attempts: int = 3, now: datetime | None = None) -> bool:
    """Exécute une étape prête, s'il y en a une. Renvoie True si une étape a été traitée."""
    now = now or utcnow()
    audit = None
    with session_factory() as db:
        step = db.scalar(_ready_query(now))
        if step is None:
            return False
        run = db.get(WorkflowRun, step.run_id)
        wf = db.get(Workflow, run.workflow_id) if run else None
        if run is None or wf is None or run.status not in ACTIVE_RUN:
            step.status, step.finished_at = "cancelled", now
            step.error = step.error or "abandonnée : exécution terminée"
            db.commit()
            return True
        step_id, attempts, brick, node_id = step.id, step.attempts, step.brick, step.node_id
        node = node_of(run.graph, node_id) or {}
        tries = (node.get("retry") or {}).get("attempts", max_attempts)
        started = time.monotonic()
        label = brick if brick in ACTIONS else "other"         # étiquette bornée (briques connues)
        try:
            principal = _owner(db, wf, run)
            asset = db.get(Asset, run.asset_id) if run.asset_id else None
            if run.status == "pending":
                run.status, run.started_at = "running", now
            step.started_at = step.started_at or now
            ctx = StepContext(db=db, principal=principal, asset=asset, params=step.params or {}, output=step.output, now=now,
                              workflow_name=wf.name, run_id=str(run.id), step_id=str(step.id),
                              linked_ports=frozenset(e.get("port") or "out" for e in (run.graph or {}).get("edges") or []
                                                     if e.get("from") == node_id),
                              vars=flow.run_variables(db, run, before_step=step.id), node_id=node_id, graph=run.graph or {},
                              clip=run_clip(run))
            output = run_action(brick, ctx)
        except Postpone as p:
            _count(label, "postponed", started)
            step.output, step.next_attempt_at, step.status = p.output, p.until, p.status
            if run.status == "pending":
                run.status, run.started_at = "running", now
            db.commit()
            return True
        except BrickError as exc:
            db.rollback()
            if _wait_for_service(session_factory, step_id, attempts, exc, now):
                return True
            _count(label, "failed" if exc.permanent or attempts + 1 >= tries else "retry", started)
            _record_failure(session_factory, step_id, attempts, str(exc), exc.permanent, max_attempts, now)
            return True
        except Exception as exc:                      # base, réseau… : nouvel essai
            db.rollback()
            if _wait_for_service(session_factory, step_id, attempts, exc, now):
                return True
            _count(label, "failed" if attempts + 1 >= tries else "retry", started)
            log.warning("étape de workflow en échec transitoire : %s", exc, extra={"event": "workflow_step_error", "step_id": str(step_id)})
            _record_failure(session_factory, step_id, attempts, f"{type(exc).__name__}: {exc}"[:500], False, max_attempts, now)
            return True
        _count(label, "succeeded", started)
        port = output.get("_port", "out")
        ports = output.pop("_ports", None)             # « Diviser en branches » : plusieurs sorties à la fois
        if node.get("routes"):                        # sorties personnalisées : sur les variables, celles de l'étape comprises
            flow.add_step_vars(ctx.vars, run.graph, node_id, brick, "succeeded", output)
            port, route = flow.choose_port(node, ctx, port)
            if route:
                output["_port"], output["route"] = port, route
                output["message"] = f"{output.get('message') or ''} → {route}".strip(" →")[:500] if output.get("message") else f"→ {route}"
        end = output.pop("_end", None)
        switch = output.pop("_asset", None)
        if switch:                                    # « continuer le job sur le nouvel asset »
            run.asset_id = uuid.UUID(switch)
            asset = db.get(Asset, run.asset_id)
            run.folder_id = (asset.folder_id if asset else None) or NO_FOLDER
        step.status, step.output, step.error, step.finished_at, step.next_attempt_at = "succeeded", output, None, now, None
        step.attempts = attempts + 1
        run.current_step = (run.current_step or 0) + 1
        if end is not None:                           # brique « Fin » : l'exécution s'arrête ici
            _abort_others(db, run, step_id, ABORTED_BY_END, now)
            run.status, run.finished_at = ("succeeded" if end == "success" else "failed"), now
            run.error = None if end == "success" else (output.get("message") or "terminé en échec par la brique Fin")[:2000]
        else:
            for nxt in [n for p in (ports or [port]) for n in successors(run.graph, node_id, p)]:
                _add_step(db, run, nxt, node_id)
            db.flush()
            _release_joins(db, run)
            db.flush()
            active = db.scalar(select(func.count()).select_from(WorkflowStep).where(
                WorkflowStep.run_id == run.id, WorkflowStep.status.in_(ACTIVE_STEP)))
            if not active:
                run.status, run.finished_at, run.error = "succeeded", now, None
        finished = run.status in FINISHED_RUN
        if finished:
            _count_run(run.status)
        asset_id = asset.id if asset is not None else run.asset_id
        db.commit()
        for callback in ctx.after_commit:              # irréversible (file de tâches, fichiers) : après validation
            try:
                callback()
            except Exception:
                log.exception("suite d'une étape de workflow non faite", extra={"event": "workflow_after_commit_failed",
                                                                                "run_id": str(run.id), "brick": brick})
        audit = (wf.id, run.id, asset_id, brick, output, principal.user.id)
        log.info("étape de workflow terminée : %s", _label(brick),
                 extra={"event": "workflow_step_succeeded", "workflow_id": str(wf.id), "run_id": str(run.id),
                        "brick": brick, "node": node_id, "port": port, "run_finished": finished})
    if audit:
        _audit(session_factory, *audit)
    return True


def _count(brick: str, outcome: str, started: float) -> None:
    from mam import metrics
    metrics.WORKFLOW_STEPS.labels(brick, outcome).inc()
    metrics.WORKFLOW_STEP_DURATION.labels(brick).observe(time.monotonic() - started)


def _count_run(outcome: str) -> None:
    from mam import metrics
    metrics.WORKFLOW_RUNS.labels(outcome if outcome in ("succeeded", "failed") else "other").inc()


HEARTBEAT_KEY = "mam:workflow:heartbeat"
HEARTBEAT_SECONDS = 15


def heartbeat(stop: threading.Event, threads: int) -> None:
    """Battement de cœur dans Redis (page Activité : service « Workflows » en ligne) ; sans Redis, rien n'est bloqué."""
    from mam.queue import get_queue
    while not stop.is_set():
        try:
            get_queue().r.set(HEARTBEAT_KEY, str(time.time()), ex=HEARTBEAT_SECONDS * 8)
        except Exception:
            log.warning("workflow : battement de cœur non écrit (Redis injoignable)", extra={"event": "workflow_heartbeat_failed"})
        stop.wait(HEARTBEAT_SECONDS)


def _wait_for_service(session_factory, step_id, attempts: int, exc: Exception, now: datetime) -> bool:
    """Redis ou le stockage des médias est arrêté : l'étape attend son retour, sans user un essai (sinon une panne de plus de
    90 s faisait échouer le job). Vrai si l'étape a été remise à plus tard."""
    from mam import outage
    from mam.queue import get_queue
    from mam.storage import get_storage
    if not outage.is_outage(exc) or outage.services_up(getattr(get_queue(), "r", None), get_storage()):
        return False
    with session_factory() as db:
        step = db.get(WorkflowStep, step_id)
        if step is not None and step.status in ACTIVE_STEP and step.attempts == attempts:
            step.next_attempt_at, step.error = now + outage.RECHECK, outage.WAITING
            db.commit()
    log.warning("étape de workflow en attente : service injoignable", extra={"event": "workflow_step_waiting_service", "step_id": str(step_id), "error": str(exc)[:200]})
    return True


def _record_failure(session_factory, step_id, attempts: int, message: str, permanent: bool, max_attempts: int,
                    now: datetime) -> None:
    """Échec noté seulement si l'étape est toujours celle qu'on a tentée (même nombre d'essais, toujours active)."""
    with session_factory() as db:
        step = db.get(WorkflowStep, step_id)
        if step is None or step.status not in ACTIVE_STEP or step.attempts != attempts:
            return
        run = db.get(WorkflowRun, step.run_id)
        node = node_of(run.graph, step.node_id) or {}
        retry = node.get("retry")
        max_attempts = retry["attempts"] if retry else max_attempts
        step.attempts, step.error = attempts + 1, message[:2000]
        handlers = successors(run.graph, step.node_id, flow.ERROR_PORT)
        if (permanent or step.attempts >= max_attempts) and handlers:
            # Sortie « Échec » reliée : l'étape est en échec, le job continue par cette sortie.
            step.status, step.finished_at, step.next_attempt_at = "failed", now, None
            step.started_at = step.started_at or now          # perdu avec l'annulation de l'essai : l'historique l'exige
            step.output = {"error_handled": True, "_port": flow.ERROR_PORT, "message": f"échec : {message}"[:500]}
            if run.status == "pending":
                run.status, run.started_at = "running", now
            for nxt in handlers:
                _add_step(db, run, nxt, step.node_id)
            db.flush()
            _release_joins(db, run)
            db.flush()
            active = db.scalar(select(func.count()).select_from(WorkflowStep).where(
                WorkflowStep.run_id == run.id, WorkflowStep.status.in_(ACTIVE_STEP)))
            if not active:
                run.status, run.finished_at, run.error = "succeeded", now, None
                _count_run("succeeded")
            log.info("étape de workflow en échec, suite par la sortie « échec » : %s", message,
                     extra={"event": "workflow_step_error_handled", "run_id": str(run.id), "brick": step.brick})
            db.commit()
            return
        if permanent or step.attempts >= max_attempts:
            step.status, step.finished_at = "failed", now
            step.started_at = step.started_at or now
            _abort_others(db, run, step.id, ABORTED_BY_FAILURE, now)
            run.status, run.finished_at = "failed", now
            run.error = f"brique « {_label(step.brick)} » : {message}"[:2000]
            _count_run("failed")
            log.warning("exécution de workflow en échec : %s", run.error,
                        extra={"event": "workflow_run_failed", "run_id": str(run.id), "brick": step.brick,
                               "action": "corriger la cause puis « Relancer » sur la page Workflows"})
        else:
            step.status = "ready"
            step.next_attempt_at = now + timedelta(seconds=flow.retry_delay(retry, step.attempts, BACKOFF_SECONDS))
            step.error = f"{message[:1800]} — nouvelle tentative {step.attempts + 1}/{max_attempts}"
            if run.status == "pending":
                run.status, run.started_at = "running", now
        db.commit()


def _audit(session_factory, workflow_id, run_id, asset_id, brick, output, user_id) -> None:
    """Journal d'audit des actions qui changent un média (mêmes événements que l'interface, avec le workflow)."""
    from mam.api.deps import audit_event
    common = dict(user_id=str(user_id), target_type="asset", target_id=str(asset_id) if asset_id else None,
                  workflow_id=str(workflow_id), workflow_run_id=str(run_id))
    try:
        with session_factory() as db:
            if brick == "asset.move" and output.get("moved"):
                audit_event(db, "asset_moved", from_folder=output.get("from_folder"), to_folder=output.get("to_folder"), **common)
            elif brick == "metadata.set" and output.get("changed"):
                audit_event(db, "asset_fields_updated", keys=output["changed"], **common)
            elif brick == "send.to":
                audit_event(db, "asset_send_requested", send_id=output.get("send_id"), **common)
            elif brick == "asset.rename" and output.get("renamed"):
                audit_event(db, "asset_renamed", old_title=output.get("old_title"), new_title=output.get("new_title"), **common)
            elif brick == "asset.delete" and output.get("deleted"):
                audit_event(db, "asset_deleted", folder_id=output.get("folder_id"), mode=output.get("mode"),
                            source_removed=output.get("source_path") if output.get("source_removed") else None, **common)
            elif brick == "derivatives.regenerate":
                for kind in output.get("launched") or []:
                    audit_event(db, "derivative_regenerated", kind=kind, **common)
            elif brick in ("asset.create", "asset.copy", "asset.link") and output.get("created"):
                audit_event(db, "asset_created", **{**common, "target_id": output.get("new_asset_id")},
                            source_asset_id=common["target_id"], how=brick, folder_id=output.get("folder_id"))
            elif brick in ("media.deposit", "metadata.write") and output.get("deposited"):
                audit_event(db, "asset_deposited", storage=output.get("storage"), path=output.get("path"),
                            paths=output.get("paths"), **common)
            elif brick == "folder.move" and output.get("moved"):
                audit_event(db, "folder_moved", **{**common, "target_type": "folder", "target_id": output.get("folder_id")},
                            from_parent=output.get("from_parent"), to_parent=output.get("to_parent"))
    except Exception:
        log.exception("audit d'une étape de workflow non écrit", extra={"event": "workflow_audit_failed"})


# --- Relance et annulation (API) ------------------------------------------------------------------------------------

def retry_run(db: Session, run: WorkflowRun, now: datetime | None = None) -> None:
    """Exécution en échec : l'étape en échec repart (essais remis à zéro), avec les branches abandonnées à cause
    d'elle ; les étapes réussies ne sont pas refaites."""
    failed = list(db.scalars(select(WorkflowStep).where(WorkflowStep.run_id == run.id, WorkflowStep.status == "failed")))
    if not failed:
        raise ValueError("aucune étape en échec à relancer")
    now = now or utcnow()
    for step in failed:
        step.created_at = now                         # temps passé dans la brique : compté depuis la relance
        step.status, step.attempts, step.error, step.next_attempt_at, step.finished_at = "ready", 0, None, None, None
        step.output = None                            # travail média en échec : un nouveau sera créé
    for step in db.scalars(select(WorkflowStep).where(WorkflowStep.run_id == run.id, WorkflowStep.status == "cancelled",
                                                      WorkflowStep.error == ABORTED_BY_FAILURE)):
        resume = step.next_attempt_at
        paused = resume is not None and (resume if resume.tzinfo else resume.replace(tzinfo=timezone.utc)) > now
        joins = len({e["from"] for e in incoming(run.graph, step.node_id)}) > 1 and step.started_at is None
        step.status = "joining" if joins else "on_hold" if paused else "ready"
        step.error, step.finished_at = None, None
        if step.status == "ready":
            step.created_at = now
    run.status, run.error, run.finished_at = "running", None, None
    db.flush()
    _release_joins(db, run)


def cancel_run(db: Session, run: WorkflowRun, now: datetime | None = None) -> None:
    """Annule l'exécution, et avec elle les sous-workflows qu'elle attend (« Sous-workflow », « Pour chaque »). Un
    sous-workflow lancé sans attendre est indépendant : il continue."""
    now = now or utcnow()
    todo, seen = [run], set()
    while todo:
        current = todo.pop()
        if current.id in seen:
            continue
        seen.add(current.id)
        for node_id in db.scalars(select(WorkflowStep.node_id).where(WorkflowStep.run_id == current.id,
                                                                     WorkflowStep.status.in_(ACTIVE_STEP))).all():
            todo += db.scalars(select(WorkflowRun).where(
                WorkflowRun.triggered_by == "workflow.call", WorkflowRun.status.in_(ACTIVE_RUN),
                WorkflowRun.trigger_key.contains(f":{current.id}:{node_id}:", autoescape=True)))
        _abort_others(db, current, None, "abandonnée : exécution annulée", now)
        current.status, current.finished_at = "cancelled", now


# --- Service --------------------------------------------------------------------------------------------------------

def run_forever(session_factory: Callable[[], Session], stop: threading.Event, poll: float = 1.0, max_attempts: int = 3) -> None:
    """Boucle d'un fil d'exécution : étape suivante dès qu'il y en a une, sinon attente de `poll` secondes."""
    while not stop.is_set():
        try:
            worked = process_one(session_factory, max_attempts)
        except Exception:
            log.exception("moteur de workflows : erreur inattendue (nouvel essai)", extra={"event": "workflow_engine_error",
                          "action": "si le message se répète : vérifier PostgreSQL"})
            worked = False
            stop.wait(5)
        if not worked:
            stop.wait(poll)


def main() -> None:
    from mam import metrics
    from mam.config import get_settings
    from mam.db import get_session
    from mam.logs import configure_logging
    configure_logging("workflow")
    metrics.start_metrics_server("workflow")
    settings = get_settings()
    stop = threading.Event()
    threads = [threading.Thread(target=run_forever, args=(get_session, stop, settings.workflow_poll_seconds,
                                                          settings.workflow_max_attempts),
                                name=f"workflow-{i}", daemon=True) for i in range(settings.workflow_concurrency)]
    threads.append(threading.Thread(target=run_search_trigger, args=(get_session, stop, settings.workflow_search_seconds),
                                    name="workflow-search", daemon=True))
    threads.append(threading.Thread(target=heartbeat, args=(stop, settings.workflow_concurrency), name="workflow-heartbeat", daemon=True))
    from mam import alerts
    from mam.queue import get_queue
    threads.append(threading.Thread(target=alerts.run_forever, args=(get_session, get_queue().r, stop), name="alerts", daemon=True))
    from mam import activity_stats
    threads.append(threading.Thread(target=activity_stats.run_forever, args=(get_session, get_queue().r, stop), name="activity-stats", daemon=True))
    # Arrêt demandé (mise à jour, redémarrage) : plus de nouvelle étape, celle en cours a STOP_WAIT_SECONDS pour finir ;
    # au-delà elle est reprise au redémarrage. Sans ce gestionnaire, le processus n° 1 du conteneur ignore SIGTERM.
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    for t in threads:
        t.start()
    log.info("moteur de workflows démarré (%d fils)", settings.workflow_concurrency,
             extra={"event": "workflow_engine_started", "concurrency": settings.workflow_concurrency})
    while not stop.wait(1):
        pass
    deadline = time.monotonic() + STOP_WAIT_SECONDS
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    busy = sum(t.is_alive() for t in threads)
    log.info("moteur de workflows arrêté (%d fil(s) encore occupé(s), repris au redémarrage)", busy,
             extra={"event": "workflow_engine_stopped", "interrupted": busy})


if __name__ == "__main__":
    main()
