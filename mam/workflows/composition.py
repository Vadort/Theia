"""Composition de workflows :
- « Diviser en branches » : le job continue en parallèle sur chaque sortie reliée ;
- « Rejoindre les branches » : attend que toutes les branches entrantes soient arrivées (ou ne puissent plus arriver) ;
- « Sous-workflow » : lance un workflow « Appelé par un autre workflow » sur le même média, avec des variables, et
  attend (ou non) sa fin ;
- « Pour chaque » : lance un sous-workflow pour chaque média d'une recherche enregistrée ou d'un dossier, ou pour
  chaque valeur d'une liste, N à la fois, puis continue.
Pas de boucle infinie : un workflow ne peut pas s'appeler lui-même (directement ou par un autre), vérifié à
l'enregistrement, et la profondeur d'appel est bornée à l'exécution."""
from __future__ import annotations

import re
import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.models import Asset, Workflow, WorkflowRun, WorkflowStep
from mam.permissions import Right, effective_rights
from mam.workflows.bricks import (ACTIONS, TEMPLATE_HELP, TRIGGERS, Brick, BrickError, BrickInvalid, Param, Postpone,
                                  StepContext, render_template, template_errors, trigger_node)
from mam.workflows.flow import ALIAS_RE, RESERVED, step_vars

SPLIT_PORTS = tuple((f"b{i}", f"branche {i}") for i in range(1, 5))
MAX_DEPTH = 5
MAX_INPUTS = 10
MAX_ITEMS = 500
CHILD_RECHECK = 15
CALL_KEY = re.compile(r"^(?:call|each):[0-9a-f-]{36}:[^:]+:d(\d+)")
EACH_SOURCES = {"search": "Médias d'une recherche enregistrée", "folder": "Médias d'un dossier", "list": "Valeurs d'une liste"}
CHILD_FINISHED = ("succeeded", "failed", "cancelled")


# --- Diviser / rejoindre --------------------------------------------------------------------------------------------

def _run_split(ctx: StepContext) -> dict:
    ports = [p for p, _ in SPLIT_PORTS if p in ctx.linked_ports]
    return {"_ports": ports, "message": f"{len(ports)} branche(s) en parallèle"}


def _run_join(ctx: StepContext) -> dict:
    return {"message": "branches rejointes"}


# --- Sous-workflow --------------------------------------------------------------------------------------------------

def callable_workflows(db: Session) -> dict[str, Workflow]:
    return {str(w.id): w for w in db.scalars(select(Workflow).where(Workflow.builtin.is_(None)))
            if (trigger_node(w.graph) or {}).get("brick") == "workflow.call"}


def called_ids(graph: dict) -> set[str]:
    return {str((n.get("params") or {}).get("workflow_id")) for n in (graph or {}).get("nodes") or []
            if n.get("brick") in ("flow.call", "flow.foreach") and (n.get("params") or {}).get("workflow_id")}


def call_cycle(db: Session, workflow_id: uuid.UUID | None, graph: dict) -> list[str] | None:
    """Chaîne d'appels qui revient au workflow enregistré (noms), ou None. Le graphe proposé remplace celui en base."""
    graphs = {str(w.id): (w.name, w.graph) for w in db.scalars(select(Workflow))}
    me = str(workflow_id) if workflow_id else "__new__"
    graphs[me] = (graphs.get(me, ("ce workflow", None))[0], graph)

    def walk(wid: str, path: list[str], seen: set[str]) -> list[str] | None:
        for target in called_ids(graphs.get(wid, ("", {}))[1]):
            if target == me:
                return path + [graphs[me][0]]
            if target in seen or target not in graphs:
                continue
            seen.add(target)
            found = walk(target, path + [graphs[target][0]], seen)
            if found:
                return found
        return None
    return walk(me, [graphs[me][0]], set())


def _inputs(params: dict, errors: dict) -> list[dict]:
    rows = params.get("inputs") or []
    if isinstance(rows, str):                  # « nom=valeur » par ligne
        rows = [{"name": x.split("=", 1)[0], "value": x.split("=", 1)[1].strip() if "=" in x else ""}
                for x in rows.splitlines() if x.strip()]
    out = []
    for i, r in enumerate(rows[:MAX_INPUTS + 1]):
        name, value = str(r.get("name") or "").strip(), str(r.get("value") or "")[:2000]
        if not ALIAS_RE.match(name) or name in RESERVED:
            errors["inputs"] = f"ligne {i + 1} : nom de variable invalide « {name} » (lettres, chiffres, _)"
        elif bad := template_errors(value):
            errors["inputs"] = f"ligne {i + 1} : variable inconnue {', '.join(bad)}"
        out.append({"name": name, "value": value})
    if len(out) > MAX_INPUTS:
        errors["inputs"] = f"{MAX_INPUTS} variables au plus"
    return out


def _child_workflow(db: Session, params: dict, errors: dict) -> str:
    wid = str(params.get("workflow_id") or "")
    if wid not in callable_workflows(db):
        errors["workflow_id"] = "choisissez un workflow dont le déclencheur est « Appelé par un autre workflow »"
    return wid


def _validate_call(db: Session, principal: Principal, params: dict) -> dict:
    errors: dict = {}
    out = {"workflow_id": _child_workflow(db, params, errors), "inputs": _inputs(params, errors),
           "wait": bool(params.get("wait", True))}
    if errors:
        raise BrickInvalid(errors)
    return out


def _depth(run: WorkflowRun) -> int:
    m = CALL_KEY.match(run.trigger_key or "")
    return int(m.group(1)) if m else 0


def start_child(ctx: StepContext, wf: Workflow, asset: Asset | None, prefix: str, values: dict) -> WorkflowRun:
    from mam.workflows.engine import create_run
    parent = ctx.db.get(WorkflowRun, uuid.UUID(ctx.run_id))
    depth = _depth(parent) + 1
    if depth > MAX_DEPTH:
        raise BrickError(f"trop de sous-workflows imbriqués ({MAX_DEPTH} au plus)")
    if not wf.enabled:
        raise BrickError(f"le sous-workflow « {wf.name} » est désactivé")
    same_asset = asset is not None and ctx.asset is not None and asset.id == ctx.asset.id
    child = create_run(ctx.db, wf, asset, f"{prefix}:{ctx.run_id}:{ctx.node_id}:d{depth}:{uuid.uuid4().hex[:8]}", "workflow.call",
                       clip=ctx.clip if same_asset else None)
    child.priority = parent.priority or 0
    if values:                              # variables d'entrée : étape « Variable » déjà faite, lue par le sous-workflow
        ctx.db.add(WorkflowStep(run_id=child.id, position=-1, node_id="_input", from_node_id=None, brick="var.set",
                                params={}, status="succeeded", attempts=1, output={"vars": values, "message": "variables reçues"},
                                started_at=ctx.now, finished_at=ctx.now - timedelta(microseconds=1)))
    ctx.db.flush()
    return child


def child_vars(db: Session, run: WorkflowRun) -> dict:
    from mam.workflows.flow import run_variables
    return {k: v for k, v in step_vars({"vars": run_variables(db, run)}).items() if not isinstance(v, (dict, list))}


def _run_call(ctx: StepContext) -> dict:
    out = dict(ctx.output or {})
    if not out.get("child"):
        wf = ctx.db.get(Workflow, uuid.UUID(ctx.params["workflow_id"]))
        if wf is None:
            raise BrickError("sous-workflow supprimé : corrigez la brique")
        values = {r["name"]: render_template(r["value"], ctx) for r in ctx.params.get("inputs") or []}
        child = start_child(ctx, wf, ctx.asset, "call", values)
        if not ctx.params.get("wait", True):
            return {"child": str(child.id), "workflow": wf.name, "message": f"« {wf.name} » lancé"}
        raise Postpone(ctx.now + timedelta(seconds=CHILD_RECHECK),
                       {"child": str(child.id), "workflow": wf.name, "message": f"attend « {wf.name} »"}, status="running")
    child = ctx.db.get(WorkflowRun, uuid.UUID(out["child"]))
    if child is None:
        raise BrickError("exécution du sous-workflow supprimée")
    if child.status not in CHILD_FINISHED:
        raise Postpone(ctx.now + timedelta(seconds=CHILD_RECHECK), out, status="running")
    if child.status != "succeeded":
        raise BrickError(f"sous-workflow « {out.get('workflow')} » {'annulé' if child.status == 'cancelled' else 'en échec'}"
                         + (f" : {child.error}" if child.error else ""))
    return {"child": out["child"], "workflow": out.get("workflow"), "vars": child_vars(ctx.db, child),
            "message": f"« {out.get('workflow')} » terminé"}


# --- Pour chaque ----------------------------------------------------------------------------------------------------

def _validate_foreach(db: Session, principal: Principal, params: dict) -> dict:
    from mam.models import SavedSearch
    from mam.workflows.bricks import _folder
    errors: dict = {}
    out = {"workflow_id": _child_workflow(db, params, errors), "source": params.get("source") or "search",
           "inputs": _inputs(params, errors)}
    if out["source"] not in EACH_SOURCES:
        errors["source"] = "choix inconnu"
    elif out["source"] == "search":
        saved = None
        try:
            saved = db.get(SavedSearch, uuid.UUID(str(params.get("saved_search_id") or "")))
        except ValueError:
            pass
        if saved is None or not (saved.shared or saved.owner_id == principal.user.id or principal.user.is_admin):
            errors["saved_search_id"] = "choisissez une recherche enregistrée (la vôtre ou une recherche partagée)"
        else:
            out["saved_search_id"] = str(saved.id)
    elif out["source"] == "folder":
        try:
            out["folder_id"] = str(_folder(db, principal, params.get("folder_id")).id)
        except ValueError as exc:
            errors["folder_id"] = str(exc)
    else:
        items = str(params.get("items") or "")
        if not items.strip():
            errors["items"] = "une valeur par ligne (variables permises)"
        elif bad := template_errors(items):
            errors["items"] = "variable inconnue : " + ", ".join(bad)
        out["items"] = items[:20000]
    for key, lo, hi, default in (("parallel", 1, 10, 2), ("limit", 1, MAX_ITEMS, 100)):
        try:
            out[key] = int(params.get(key) or default)
        except (TypeError, ValueError):
            out[key] = -1
        if not lo <= out[key] <= hi:
            errors[key] = f"entre {lo} et {hi}"
    if errors:
        raise BrickInvalid(errors)
    return out


def _items(ctx: StepContext) -> list[dict]:
    from mam.models import SavedSearch
    from mam.permissions import readable_folder_ids
    limit = int(ctx.params.get("limit") or 100)
    source = ctx.params.get("source")
    if source == "list":
        values = [x.strip() for x in render_template(ctx.params.get("items") or "", ctx).splitlines() if x.strip()]
        return [{"value": v} for v in values[:limit]]
    readable = None if ctx.principal.user.is_admin else readable_folder_ids(ctx.db, ctx.principal)
    if source == "folder":
        from mam.models import Folder
        folder = ctx.db.get(Folder, uuid.UUID(ctx.params["folder_id"]))
        if folder is None or Right.READ not in effective_rights(ctx.db, ctx.principal, folder):
            raise BrickError("dossier supprimé ou plus lisible par le propriétaire du workflow")
        from mam.projects import media_only
        ids = ctx.db.scalars(select(Asset.id).where(Asset.folder_id == folder.id, media_only()).order_by(Asset.created_at).limit(limit))
        return [{"asset": str(i)} for i in ids]
    from mam.search.query import sql_search
    from mam.search.saved import SavedSearchInvalid, to_search_params
    saved = ctx.db.get(SavedSearch, uuid.UUID(ctx.params["saved_search_id"]))
    if saved is None:
        raise BrickError("recherche enregistrée supprimée")
    try:
        search = to_search_params(ctx.db, saved.params, limit=limit, only_ready=True)
    except (SavedSearchInvalid, ValueError) as exc:
        raise BrickError(f"recherche enregistrée inutilisable : {exc}") from None
    if readable is not None and not readable:
        return []
    assets, _ = sql_search(ctx.db, search, readable)
    return [{"asset": str(a.id)} for a in assets[:limit]]


def _run_foreach(ctx: StepContext) -> dict:
    out = dict(ctx.output or {})
    wf = ctx.db.get(Workflow, uuid.UUID(ctx.params["workflow_id"]))
    if wf is None:
        raise BrickError("sous-workflow supprimé : corrigez la brique")
    if "items" not in out:
        out = {"items": _items(ctx), "children": [], "workflow": wf.name}
    children = [ctx.db.get(WorkflowRun, uuid.UUID(c)) for c in out["children"]]
    active = sum(1 for c in children if c is not None and c.status not in CHILD_FINISHED)
    started = len(out["children"])
    base = {r["name"]: render_template(r["value"], ctx) for r in ctx.params.get("inputs") or []}
    while started < len(out["items"]) and active < int(ctx.params.get("parallel") or 2):
        item = out["items"][started]
        asset = ctx.db.get(Asset, uuid.UUID(item["asset"])) if item.get("asset") else ctx.asset
        values = {**base, "item": item.get("value") if "value" in item else (asset.code if asset else ""),
                  "index": str(started + 1), "total": str(len(out["items"]))}
        child = start_child(ctx, wf, asset, "each", values)
        out["children"].append(str(child.id))
        started += 1
        active += 1
    done = [c for c in children if c is not None and c.status in CHILD_FINISHED]
    if started < len(out["items"]) or active:
        out["message"] = f"{len(done)}/{len(out['items'])} terminé(s), {active} en cours"
        raise Postpone(ctx.now + timedelta(seconds=CHILD_RECHECK), out, status="running")
    failed = sum(1 for c in children if c is None or c.status != "succeeded")
    total = len(out["items"])
    return {"_port": "failed" if failed else "out", "workflow": wf.name, "total": total, "failed": failed,
            "vars": {"total": total, "succeeded": total - failed, "failed": failed},
            "message": f"{total - failed}/{total} réussi(s)" + (f", {failed} en échec" if failed else "")}


TRIGGERS["workflow.call"] = (Brick("workflow.call", "trigger", "Appelé par un autre workflow",
                                   "Ce workflow est lancé par la brique « Sous-workflow » ou « Pour chaque » d'un autre "
                                   "workflow, sur le même média ; il reçoit ses variables ({var.<nom>}, et {var.item}, "
                                   "{var.index}, {var.total} dans une boucle).", "link", "Déclencheurs"),
                             lambda db, principal, params: {})

COMPOSITION_ACTIONS = {
    "flow.split": (Brick("flow.split", "action", "Diviser en branches",
                         "Le job continue en même temps sur chaque sortie reliée (ex. transcodage et transcription en "
                         "parallèle). Pour attendre toutes les branches, reliez-les à « Rejoindre les branches ».",
                         "list", "Contrôle", needs_asset=False, outputs=SPLIT_PORTS),
                   lambda db, principal, params: {}, _run_split),
    "flow.join": (Brick("flow.join", "action", "Rejoindre les branches",
                        "Attend que toutes les branches reliées ici soient arrivées (ou ne puissent plus arriver), puis "
                        "continue une seule fois.", "list", "Contrôle", needs_asset=False),
                  lambda db, principal, params: {}, _run_join),
    "flow.call": (Brick("flow.call", "action", "Sous-workflow",
                        "Lance un autre workflow (déclencheur « Appelé par un autre workflow ») sur le même média, avec "
                        "des variables ; attend sa fin et reprend ses variables, ou continue tout de suite. Un échec du "
                        "sous-workflow passe par la sortie « échec » si elle est reliée.", "play", "Contrôle",
                        (Param("workflow_id", "workflow", "Workflow appelé", required=True),
                         Param("inputs", "inputs", "Variables transmises", help="nom = valeur ; " + TEMPLATE_HELP),
                         Param("wait", "bool", "Attendre sa fin", default=True)),
                        needs_asset=False, produces=(("child", "exécution lancée"),)),
                  _validate_call, _run_call),
    "flow.foreach": (Brick("flow.foreach", "action", "Pour chaque",
                           "Lance un sous-workflow pour chaque média d'une recherche enregistrée ou d'un dossier, ou pour "
                           "chaque ligne d'une liste ({var.item} dans le sous-workflow), quelques-uns à la fois, puis "
                           "continue quand tous sont finis.", "list", "Contrôle",
                           (Param("source", "choice", "Pour chaque", default="search", choices=EACH_SOURCES),
                            Param("saved_search_id", "saved_search", "Recherche enregistrée", when=("source", ("search",))),
                            Param("folder_id", "folder", "Dossier", when=("source", ("folder",))),
                            Param("items", "template", "Valeurs (une par ligne)", when=("source", ("list",))),
                            Param("workflow_id", "workflow", "Workflow lancé pour chacun", required=True),
                            Param("inputs", "inputs", "Variables transmises", help="nom = valeur ; " + TEMPLATE_HELP),
                            Param("parallel", "number", "En même temps", default=2, min=1, max=10),
                            Param("limit", "number", "Au plus", default=100, min=1, max=MAX_ITEMS)),
                           needs_asset=False, outputs=(("out", "tous réussis"), ("failed", "au moins un échec")),
                           produces=(("total", "nombre lancé"), ("succeeded", "réussis"), ("failed", "en échec"))),
                     _validate_foreach, _run_foreach),
}

ACTIONS.update(COMPOSITION_ACTIONS)
