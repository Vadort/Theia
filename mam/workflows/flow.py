"""Socle commun à toutes les briques : variables, sorties personnalisées, sortie « Échec » et nouvelles tentatives.

Réglages d'une brique du graphe (à côté de ses paramètres) :
- `alias` : nom court ; les sorties de la brique deviennent des variables `{var.<alias>.<clé>}` pour les briques
  suivantes (nommage, textes, décisions). La brique « Variable » crée `{var.<nom>}`.
- `routes` : sorties personnalisées, essayées dans l'ordre après la brique ; la première condition vraie choisit la
  sortie, sinon la sortie prévue par la brique.
- `retry` : nouvelles tentatives espacées d'une erreur passagère (stockage non monté, réseau, service indisponible).
- sortie « Échec » (`on_error`) : sur toute brique d'action ; reliée, un échec définitif y envoie le job au lieu
  d'arrêter l'exécution ; `{error.message}`, `{error.brick}` y sont disponibles.

Les variables ne sont pas stockées à part : elles se relisent dans les sorties des étapes faites de l'exécution.
"""
from __future__ import annotations

import re
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

ERROR_PORT = "on_error"
ERROR_LABEL = "échec"
ALIAS_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
KEY_RE = re.compile(r"[^a-z0-9_]+")
RESERVED = {"error", "asset", "workflow", "run", "date", "time", "var", "hook", "const"}
MAX_ROUTES = 8
MAX_VARS_PER_STEP = 100
MAX_VAR_TEXT = 2000
HIDDEN_KEYS = {"media_job", "progress", "detail", "message", "log", "excerpt", "json", "report", "vars", "file", "deferred", "grouped"}
ROUTE_CONDITIONS = {"equals": "est égal à", "not_equals": "est différent de", "contains": "contient",
                    "not_empty": "est renseigné", "empty": "est vide", "gt": "est supérieur à", "gte": "est supérieur ou égal à",
                    "lt": "est inférieur à", "lte": "est inférieur ou égal à"}
RETRY_MAX_ATTEMPTS = 10
RETRY_MIN_DELAY, RETRY_MAX_DELAY = 5, 86400


def has_error_port(brick) -> bool:
    """Brique d'action qui a une suite (pas « Fin ») : sortie « Échec » possible."""
    return brick is not None and brick.kind == "action" and bool(brick.outputs)


def node_outputs(brick, node: dict) -> list[tuple[str, str]]:
    """Sorties d'une brique du graphe : celles de la brique, les sorties personnalisées, puis « Échec »."""
    if brick is None:
        return []
    outs = list(brick.outputs)
    if brick.kind == "action" and brick.outputs:
        outs += [(r["key"], r["label"]) for r in node.get("routes") or [] if r.get("key")]
        outs.append((ERROR_PORT, ERROR_LABEL))
    return outs


def _number(text) -> float | None:
    try:
        return float(str(text).strip().replace(",", ".").replace("\u202f", "").replace(" ", ""))
    except (TypeError, ValueError):
        return None


def route_holds(value: str, condition: str, expected: str) -> bool:
    """Condition d'une sortie personnalisée sur un texte rendu (variables remplacées)."""
    from mam.workflows.bricks import condition_holds
    if condition in ("gt", "gte", "lt", "lte"):
        a, b = _number(value), _number(expected)
        if a is None or b is None:
            return False
        return {"gt": a > b, "gte": a >= b, "lt": a < b, "lte": a <= b}[condition]
    if condition == "not_equals":
        return not condition_holds(value, "equals", expected)
    return condition_holds(value, condition, expected)


def clean_node_options(node: dict, brick, errors: dict, prefix: str) -> dict:
    """Réglages communs d'une brique (alias, sorties personnalisées, nouvelles tentatives), nettoyés."""
    out: dict = {}
    from mam.workflows.bricks import template_errors
    alias = str(node.get("alias") or "").strip()
    if alias:
        if not ALIAS_RE.match(alias) or alias in RESERVED:
            errors[f"{prefix}.alias"] = "nom invalide : minuscules, chiffres et _ (ex. analyse), 32 caractères au plus"
        out["alias"] = alias
    if brick is None or brick.kind != "action" or not brick.outputs:
        return out
    routes, seen = [], {k for k, _ in brick.outputs} | {ERROR_PORT}
    raw = node.get("routes") or []
    if not isinstance(raw, list):
        raw = []
    if len(raw) > MAX_ROUTES:
        errors[f"{prefix}.routes"] = f"{MAX_ROUTES} sorties personnalisées au plus"
    for i, r in enumerate(raw[:MAX_ROUTES]):
        r = r if isinstance(r, dict) else {}
        key = str(r.get("key") or f"r{i + 1}")
        if not re.match(r"^r[0-9]{1,3}$", key) or key in seen:
            key = next(f"r{n}" for n in range(1, 1000) if f"r{n}" not in seen)
        seen.add(key)
        label = " ".join(str(r.get("label") or "").split())[:40]
        subject = str(r.get("subject") or "")[:500]
        condition = r.get("condition") or "equals"
        value = str(r.get("value") or "")[:500]
        where = f"{prefix}.routes.{i}"
        if not label:
            errors[where] = "donnez un nom à la sortie (ex. trop fort)"
        elif not subject.strip():
            errors[where] = "indiquez la valeur testée (ex. {var.analyse.loudness})"
        elif condition not in ROUTE_CONDITIONS:
            errors[where] = "condition inconnue"
        elif condition in ("gt", "gte", "lt", "lte") and _number(value) is None:
            errors[where] = "un nombre est attendu pour cette comparaison"
        elif bad := template_errors(subject) + template_errors(value):
            errors[where] = "variable inconnue : " + ", ".join(bad)
        routes.append({"key": key, "label": label, "subject": subject, "condition": condition, "value": value})
    if routes:
        out["routes"] = routes
    retry = node.get("retry")
    if isinstance(retry, dict) and retry:
        try:
            attempts = int(retry.get("attempts", 3))
            delay = int(retry.get("delay", 30))
            factor = float(retry.get("factor", 2))
        except (TypeError, ValueError):
            errors[f"{prefix}.retry"] = "nombres attendus"
        else:
            if not 1 <= attempts <= RETRY_MAX_ATTEMPTS:
                errors[f"{prefix}.retry"] = f"de 1 à {RETRY_MAX_ATTEMPTS} essais"
            elif not RETRY_MIN_DELAY <= delay <= RETRY_MAX_DELAY:
                errors[f"{prefix}.retry"] = f"délai de {RETRY_MIN_DELAY} s à {RETRY_MAX_DELAY // 3600} h"
            elif not 1 <= factor <= 4:
                errors[f"{prefix}.retry"] = "multiplicateur de 1 à 4"
            out["retry"] = {"attempts": attempts, "delay": delay, "factor": factor}
    return out


def retry_delay(retry: dict | None, attempts: int, default_seconds: int) -> int:
    """Délai avant l'essai suivant (`attempts` essais déjà faits)."""
    if not retry:
        return default_seconds * 2 ** (attempts - 1)
    return int(min(RETRY_MAX_DELAY, retry["delay"] * retry["factor"] ** (attempts - 1)))


def var_key(name) -> str:
    return KEY_RE.sub("_", str(name).lower()).strip("_")[:40] or "x"


def _scalar(v):
    if isinstance(v, str):
        return v[:MAX_VAR_TEXT]
    return v if isinstance(v, (bool, int, float)) or v is None else None


def step_vars(output: dict | None) -> dict:
    """Variables d'une étape faite : `vars` donnés par la brique, puis ses autres sorties simples (texte, nombre,
    oui / non), dictionnaires aplatis d'un niveau (`file_name`, `report_passed`)."""
    out: dict = {}
    output = output or {}
    for k, v in output.items():
        if k.startswith("_") or k in HIDDEN_KEYS or k == "vars":
            continue
        if isinstance(v, dict):
            for k2, v2 in v.items():
                if not isinstance(v2, (dict, list)):
                    out[f"{var_key(k)}_{var_key(k2)}"] = _scalar(v2)
        elif isinstance(v, list):
            if all(isinstance(x, (str, int, float)) for x in v):
                out[var_key(k)] = ", ".join(map(str, v))[:MAX_VAR_TEXT]
        else:
            out[var_key(k)] = _scalar(v)
    f = output.get("file")
    if isinstance(f, dict):
        out.update({f"file_{var_key(k)}": _scalar(v) for k, v in f.items() if not isinstance(v, (dict, list))})
    for k, v in (output.get("vars") or {}).items():
        if not isinstance(v, (dict, list)):
            out[var_key(k)] = _scalar(v)
        elif isinstance(v, list) and all(isinstance(x, (str, int, float, bool)) for x in v):
            out[var_key(k)] = v[:500]
    return dict(list(out.items())[:MAX_VARS_PER_STEP])


def run_variables(db: Session, run, before_step: uuid.UUID | None = None) -> dict:
    """Variables de l'exécution, dans l'ordre où les étapes se sont terminées (la plus récente l'emporte)."""
    from mam.models import WorkflowStep
    steps = db.scalars(select(WorkflowStep).where(WorkflowStep.run_id == run.id,
                                                  WorkflowStep.status.in_(("succeeded", "failed")))
                       .order_by(WorkflowStep.finished_at, WorkflowStep.position))
    out: dict = {}
    for step in steps:
        if step.id == before_step:
            continue
        add_step_vars(out, run.graph, step.node_id, step.brick, step.status, step.output, step.error)
    from mam.workflows.events import hook_vars
    if hooks := hook_vars(run.graph, str(run.id)):
        out["hook"] = hooks
    from mam.workflows.constants import constant_values
    if consts := constant_values(db):                # Paramètres → Variables : lues à chaque étape (valeur du moment)
        out["const"] = consts
    return out


def add_step_vars(out: dict, graph: dict, node_id: str, brick: str, status: str, output: dict | None,
                  error: str | None = None) -> None:
    from mam.workflows.bricks import brick_of, node_of
    if status == "failed":
        if (output or {}).get("error_handled"):
            b = brick_of(brick)
            out["error"] = {"message": (error or "")[:MAX_VAR_TEXT], "brick": b.label if b else brick, "node": node_id}
        return
    if brick in ("var.set", "var.regex"):
        out.update({k: v for k, v in (output or {}).get("vars", {}).items() if k not in RESERVED})
        return
    alias = (node_of(graph, node_id) or {}).get("alias")
    if alias:
        out[alias] = step_vars(output)


def lookup(variables: dict, name: str):
    """`var.analyse.loudness` → valeur ; None : absente."""
    parts = name.split(".")[1:]
    cur = variables
    for p in parts:
        if not isinstance(cur, dict) or p not in cur:
            return None
        cur = cur[p]
    return None if isinstance(cur, dict) else cur


def choose_port(node: dict, ctx, default: str) -> tuple[str, str | None]:
    """Sortie choisie après la brique : première sortie personnalisée dont la condition est vraie."""
    from mam.workflows.bricks import render_template
    for r in node.get("routes") or []:
        if route_holds(render_template(r["subject"], ctx), r["condition"], render_template(r["value"], ctx)):
            return r["key"], r["label"]
    return default, None
