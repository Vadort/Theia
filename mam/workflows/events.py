"""Briques d'attente et de cadence :
- « Attendre un événement » : un fichier qui apparaît sur un stockage, ou un appel externe (adresse de rappel signée
  {hook.<nom>}, propre à l'exécution et à la brique) ; sortie « délai dépassé » ;
- « Créneau et cadence » : ne continuer que dans une plage horaire, et au plus N jobs par heure pour ce workflow."""
from __future__ import annotations

import hashlib
import hmac
import uuid
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.models import Folder, Storage, WorkflowStep
from mam.permissions import Right, effective_rights
from mam.workflows.bricks import (ACTIONS, MAX_HOLD_HOURS, TEMPLATE_HELP, Brick, BrickError, BrickInvalid, Param, Postpone,
                                  StepContext, render_template, template_errors)

EVENT_MODES = {"file": "Un fichier apparaît sur un stockage", "webhook": "Un appel externe (adresse de rappel)"}
HOOK_MAX_BYTES = 64 * 1024
WEEKDAYS = {"0": "lundi", "1": "mardi", "2": "mercredi", "3": "jeudi", "4": "vendredi", "5": "samedi", "6": "dimanche"}
DAY_SETS = {"all": ("Tous les jours", "0123456"), "weekdays": ("Du lundi au vendredi", "01234"),
            "weekend": ("Samedi et dimanche", "56")}


def _secret() -> bytes:
    from mam.config import get_settings
    key = get_settings().secret_key or ""
    if len(key) < 16:
        raise BrickError("MAM_SECRET_KEY absente ou trop courte : adresses de rappel impossibles")
    return hashlib.sha256(b"theia-workflow-hook:" + key.encode()).digest()


def hook_signature(run_id: str, node_id: str) -> str:
    return hmac.new(_secret(), f"{run_id}:{node_id}".encode(), hashlib.sha256).hexdigest()


def hook_url(run_id: str, node_id: str) -> str:
    from mam.config import get_settings
    return f"{get_settings().public_url}/workflow-hooks/{run_id}/{node_id}?sig={hook_signature(run_id, node_id)}"


def check_hook(run_id: str, node_id: str, sig: str) -> bool:
    try:
        return hmac.compare_digest(hook_signature(run_id, node_id).encode(), (sig or "").encode("utf-8", "replace"))
    except BrickError:
        return False


def hook_vars(graph: dict, run_id: str) -> dict:
    """{hook.<nom>} : adresse de rappel de chaque brique « Attendre un événement » nommée (mode appel externe)."""
    return {n["alias"]: hook_url(run_id, n["id"]) for n in (graph or {}).get("nodes") or []
            if n.get("brick") == "event.wait" and n.get("alias") and (n.get("params") or {}).get("mode") == "webhook"}


def watch_storages(db: Session, principal: Principal) -> list[Storage]:
    """Stockages surveillables : activés, et droit de lecture sur leur dossier."""
    out = []
    for s in db.scalars(select(Storage).where(Storage.enabled.is_(True)).order_by(Storage.name)):
        folder = db.get(Folder, s.folder_id) if s.folder_id else None
        if folder is not None and Right.READ in effective_rights(db, principal, folder):
            out.append(s)
    return out


def _hours(params: dict, errors: dict) -> int:
    try:
        hours = int(params.get("timeout_hours") or 0)
    except (TypeError, ValueError):
        hours = -1
    if not 0 <= hours <= MAX_HOLD_HOURS:
        errors["timeout_hours"] = f"entre 0 (sans limite) et {MAX_HOLD_HOURS} heures"
    return hours


def _validate_event(db: Session, principal: Principal, params: dict) -> dict:
    errors: dict = {}
    mode = params.get("mode") or "file"
    out = {"mode": mode, "timeout_hours": _hours(params, errors)}
    if mode not in EVENT_MODES:
        errors["mode"] = "choix inconnu"
    elif mode == "file":
        if str(params.get("storage_id") or "") not in {str(s.id) for s in watch_storages(db, principal)}:
            errors["storage_id"] = "choisissez un stockage que vous pouvez lire"
        path = str(params.get("path") or "").strip().strip("/")
        if not path:
            errors["path"] = "chemin du fichier attendu requis (variables permises)"
        elif ".." in path.split("/") or len(path) > 500:
            errors["path"] = "chemin relatif au stockage, sans « .. » (500 caractères au plus)"
        elif bad := template_errors(path):
            errors["path"] = "variable inconnue : " + ", ".join(bad)
        try:
            stable = int(params.get("stable_seconds") if params.get("stable_seconds") is not None else 30)
        except (TypeError, ValueError):
            stable = -1
        if not 0 <= stable <= 3600:
            errors["stable_seconds"] = "entre 0 et 3600 secondes"
        out.update(storage_id=str(params.get("storage_id") or ""), path=path, stable_seconds=stable)
    if errors:
        raise BrickInvalid(errors)
    return out


def _poll_delay(ctx: StepContext, since: datetime) -> timedelta:
    waited = (ctx.now - since).total_seconds()
    return timedelta(seconds=30 if waited < 600 else 120 if waited < 3600 else 300)


def _run_event(ctx: StepContext) -> dict:
    from mam.workflows.media_bricks import await_job
    out = dict(ctx.output or {})
    since = datetime.fromisoformat(out["since"]) if out.get("since") else ctx.now
    hours = int(ctx.params.get("timeout_hours") or 0)
    expired = bool(hours) and ctx.now >= since + timedelta(hours=hours)
    if ctx.params.get("mode") == "webhook":
        if out.get("received") is not None:
            return {"_port": "out", "payload": out["received"], "received_at": out.get("received_at"),
                    "vars": out["received"] if isinstance(out["received"], dict) else {"payload": out["received"]},
                    "message": "appel reçu"}
        if expired:
            return {"_port": "timeout", "message": f"aucun appel en {hours} h"}
        node = next((n for n in (ctx.graph or {}).get("nodes") or [] if n.get("id") == ctx.node_id), {})
        until = since + timedelta(hours=hours) if hours else ctx.now + timedelta(days=1)
        raise Postpone(until, {"since": since.isoformat(), "awaiting": "hook", "hook": hook_url(ctx.run_id, ctx.node_id),
                               "message": f"attend un appel{' sur {hook.' + node['alias'] + '}' if node.get('alias') else ''}"})
    rel = render_template(ctx.params.get("path") or "", ctx).strip().strip("/")
    if not rel or ".." in rel.split("/"):
        raise BrickError(f"chemin attendu invalide après remplacement des variables : « {rel} »")
    if out.get("media_job"):
        job = await_job(ctx, "stat", {})
        r = job.result or {}
        prev = out.get("seen")
        if r.get("exists") and (not ctx.params.get("stable_seconds") or (prev and prev.get("size") == r.get("size")
                                                                        and prev.get("mtime") == r.get("mtime")
                                                                        and ctx.now.timestamp() - (r.get("mtime") or 0) >= ctx.params["stable_seconds"])):
            return {"_port": "out", "path": rel, "size": r.get("size"), "storage": r.get("storage"),
                    "vars": {"path": rel, "size": r.get("size"), "name": rel.rsplit("/", 1)[-1]},
                    "message": f"« {rel} » présent ({r.get('size')} octets)"}
        out = {"since": since.isoformat(), "seen": {"size": r.get("size"), "mtime": r.get("mtime")} if r.get("exists") else None}
        if expired:
            return {"_port": "timeout", "path": rel, "message": f"« {rel} » absent après {hours} h"}
        raise Postpone(ctx.now + _poll_delay(ctx, since),
                       {**out, "message": f"attend « {rel} »" + (" (copie en cours ?)" if out["seen"] else "")})
    if expired:
        return {"_port": "timeout", "path": rel, "message": f"« {rel} » absent après {hours} h"}
    directory, _, name = rel.rpartition("/")
    await_job(ctx, "stat", {"storage_id": ctx.params["storage_id"], "subdir": directory, "filename": name},
              {"since": since.isoformat(), "seen": out.get("seen"), "message": f"attend « {rel} »"})


# --- Créneau et cadence ---------------------------------------------------------------------------------------------

def _clock(v, key: str, errors: dict) -> str | None:
    v = str(v or "").strip()
    if not v:
        return None
    try:
        dtime.fromisoformat(v)
    except ValueError:
        errors[key] = "heure attendue (HH:MM)"
    return v[:5]


def _validate_schedule(db: Session, principal: Principal, params: dict) -> dict:
    errors: dict = {}
    out = {"start": _clock(params.get("start"), "start", errors), "end": _clock(params.get("end"), "end", errors),
           "days": params.get("days") or "all",
           "timezone": str(params.get("timezone") or "Europe/Paris")}
    try:
        ZoneInfo(out["timezone"])
    except (ZoneInfoNotFoundError, ValueError):
        errors["timezone"] = "fuseau horaire inconnu (ex. Europe/Paris)"
    if out["days"] not in DAY_SETS:
        errors["days"] = "choix inconnu"
    try:
        out["per_hour"] = int(params.get("per_hour") or 0)
    except (TypeError, ValueError):
        out["per_hour"] = -1
    if not 0 <= out["per_hour"] <= 10000:
        errors["per_hour"] = "entre 0 (sans limite) et 10 000"
    if errors:
        raise BrickInvalid(errors)
    return out


def next_window(now: datetime, params: dict) -> datetime | None:
    """None : maintenant est dans le créneau ; sinon le prochain début de créneau (UTC)."""
    tz = ZoneInfo(params.get("timezone") or "Europe/Paris")
    local = now.astimezone(tz)
    days = set(DAY_SETS.get(params.get("days") or "all", DAY_SETS["all"])[1])
    start = dtime.fromisoformat(params["start"]) if params.get("start") else dtime(0, 0)
    end = dtime.fromisoformat(params["end"]) if params.get("end") else None

    def inside(t: datetime) -> bool:
        day = t.weekday()
        tt = t.time().replace(tzinfo=None)
        if end is None or start <= end:
            return str(day) in days and tt >= start and (end is None or tt < end)
        # créneau de nuit (22:00 → 06:00) : le jour est celui du début
        return (str(day) in days and tt >= start) or (str((day - 1) % 7) in days and tt < end)
    if inside(local):
        return None
    for d in range(0, 8):
        candidate = datetime.combine((local + timedelta(days=d)).date(), start, tz)
        if candidate > local and inside(candidate):
            return candidate.astimezone(now.tzinfo)
    return None


def _run_schedule(ctx: StepContext) -> dict:
    wait = next_window(ctx.now, ctx.params)
    if wait is not None:
        raise Postpone(wait, {"message": f"hors créneau : reprise {wait.astimezone(ZoneInfo(ctx.params.get('timezone') or 'Europe/Paris')):%d/%m %H:%M}"})
    per_hour = int(ctx.params.get("per_hour") or 0)
    if per_hour:
        from mam.models import WorkflowRun
        run = ctx.db.get(WorkflowRun, uuid.UUID(ctx.run_id))
        passed = ctx.db.scalar(select(func.count()).select_from(WorkflowStep)
                               .join(WorkflowRun, WorkflowRun.id == WorkflowStep.run_id)
                               .where(WorkflowRun.workflow_id == run.workflow_id, WorkflowStep.node_id == ctx.node_id,
                                      WorkflowStep.status == "succeeded",
                                      WorkflowStep.finished_at >= ctx.now - timedelta(hours=1)))
        if passed >= per_hour:
            raise Postpone(ctx.now + timedelta(seconds=max(30, 3600 // per_hour)),
                           {"message": f"cadence atteinte ({per_hour} par heure) : en file"})
    return {"message": "dans le créneau"}


EVENT_ACTIONS = {
    "event.wait": (Brick("event.wait", "action", "Attendre un événement",
                         "Met le job en pause jusqu'à ce qu'un fichier apparaisse sur un stockage (copie terminée), ou "
                         "qu'un système externe appelle l'adresse de rappel {hook.<nom>} de la brique (nommez-la ; les "
                         "données JSON reçues deviennent des variables). Sortie « délai dépassé » sinon.",
                         "clock", "Contrôle",
                         (Param("mode", "choice", "Attendre", default="file", choices=EVENT_MODES),
                          Param("storage_id", "watch_storage", "Stockage surveillé", when=("mode", ("file",))),
                          Param("path", "template", "Fichier attendu (chemin dans le stockage)", when=("mode", ("file",)),
                                help="Ex. retours/{asset.code}.mxf — " + TEMPLATE_HELP),
                          Param("stable_seconds", "number", "Taille stable depuis (secondes)", default=30, when=("mode", ("file",)),
                                help="Évite de prendre un fichier encore en cours de copie."),
                          Param("timeout_hours", "number", "Délai maximal (heures, 0 = sans limite)", default=24)),
                         needs_asset=False, outputs=(("out", "reçu"), ("timeout", "délai dépassé")),
                         produces=(("path", "chemin (fichier)"), ("name", "nom du fichier"), ("size", "taille"),
                                   ("payload", "données reçues (appel)"))),
                   _validate_event, _run_event),
    "flow.schedule": (Brick("flow.schedule", "action", "Créneau et cadence",
                            "Ne laisse passer les jobs que dans une plage horaire (ex. la nuit, en semaine) et au plus N "
                            "par heure pour ce workflow : les autres attendent leur tour, sans échec.",
                            "clock", "Contrôle",
                            (Param("start", "text", "Début (HH:MM)", default="20:00"),
                             Param("end", "text", "Fin (HH:MM, vide : jusqu'à minuit)", default="06:00"),
                             Param("days", "choice", "Jours", choices={k: v[0] for k, v in DAY_SETS.items()}, default="all"),
                             Param("timezone", "text", "Fuseau horaire", default="Europe/Paris"),
                             Param("per_hour", "number", "Au plus par heure (0 = sans limite)", default=0)),
                            needs_asset=False),
                      _validate_schedule, _run_schedule),
}

ACTIONS.update(EVENT_ACTIONS)
