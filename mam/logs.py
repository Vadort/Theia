"""Logs structurés : une ligne JSON par événement sur stdout (collectée ensuite par l'infrastructure).

Champs : ts, level, service, environment (MAM_ENV, défaut development), logger, message, plus le contexte courant (request_id côté API ;
task et asset_id côté workers), trace_id et span_id quand une trace OpenTelemetry est active, et tout champ
passé via `extra=`.

Conventions (lisibilité dans Grafana / Loki, recherches et alertes) :
- `message` : phrase en français qui dit ce qui s'est passé, sur quoi, et la conséquence ; les identifiants vont
  dans des champs (asset_id, storage_id, recording_id, job_id, queue, dependency…), pas seulement dans le texte ;
- `level` : debug, info (fonctionnement normal), warning (anomalie gérée automatiquement : nouvel essai, repli),
  error (échec à examiner), critical (service inutilisable) ;
- `event` : code stable en snake_case (ex. storage_mount_failed), pour les recherches et les alertes ;
- `action` : ce qu'une personne doit faire, quand il faut agir ; `action_required` (ajouté ici) vaut vrai si une
  action est indiquée ou si le niveau est error ou critical ;
- `error` (ajouté ici) : résumé d'une ligne de l'exception ; `exception` : pile complète.
Ne jamais journaliser de secrets (mots de passe, jetons, clés, cookies), d'URL signées ni le contenu des fichiers.
"""
import contextvars
import json
import logging
import os
import sys
from contextlib import contextmanager
from datetime import UTC, datetime

_context: contextvars.ContextVar[dict] = contextvars.ContextVar("log_context", default={})
_STANDARD = set(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {"message", "asctime", "taskName", "color_message"}


@contextmanager
def log_context(**fields):
    """Ajoute des champs à tous les logs émis dans ce bloc (même fil / même requête)."""
    token = _context.set({**_context.get(), **fields})
    try:
        yield
    finally:
        _context.reset(token)


def _trace_ids() -> dict:
    """trace_id / span_id du span OpenTelemetry courant (lien log → trace dans Grafana/Jaeger)."""
    try:
        from mam.tracing import current_ids
        return current_ids()
    except Exception:
        return {}


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str, environment: str | None = None):
        super().__init__()
        self.service = service
        self.environment = environment or os.environ.get("MAM_ENV", "development")

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "service": self.service,
            "environment": self.environment,
            "logger": record.name,
            "message": record.getMessage(),
            **_context.get(),
            **_trace_ids(),
        }
        entry.update({k: v for k, v in vars(record).items() if k not in _STANDARD and not k.startswith("_")})
        if record.exc_info:
            exc = record.exc_info[1]
            if exc is not None and "error" not in entry:
                entry["error"] = f"{type(exc).__name__}: {' '.join(str(exc).split())}"[:500]
            entry["exception"] = self.formatException(record.exc_info)
        entry["action_required"] = bool(entry.get("action")) or record.levelno >= logging.ERROR
        return json.dumps(entry, ensure_ascii=False, default=str)


class _TextContext(logging.Filter):
    def filter(self, record):
        ctx = " ".join(f"{k}={v}" for k, v in _context.get().items())
        record.ctx = f" [{ctx}]" if ctx else ""
        return True


def configure_logging(service: str) -> None:
    """LOG_FORMAT=json (défaut) ou text ; LOG_LEVEL=INFO (défaut)."""
    handler = logging.StreamHandler(sys.stdout)
    if os.environ.get("LOG_FORMAT", "json").lower() == "text":
        handler.addFilter(_TextContext())
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s%(ctx)s %(message)s"))
    else:
        handler.setFormatter(JsonFormatter(service))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
    # Les logs d'uvicorn passent par le même format ; l'accès HTTP est journalisé par l'API.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers, lg.propagate = [], True
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    # Bibliothèques bavardes : une ligne par requête Elasticsearch ou HTTP sortante, en double des logs de Theia
    # (accès HTTP de l'API, tâches des workers). Leurs avertissements et erreurs restent journalisés.
    for name in ("elastic_transport", "elasticsearch", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)
