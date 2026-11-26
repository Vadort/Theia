"""Logs structurés : une ligne JSON par événement sur stdout (collectée ensuite par l'infrastructure).

Champs : ts, level, service, environment (MAM_ENV, défaut development), logger, message, plus le contexte courant (request_id côté API ;
task et asset_id côté workers), trace_id et span_id quand une trace OpenTelemetry est active, et tout champ
passé via `extra=`.
Ne jamais journaliser de secrets ni d'URL signées.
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
            entry["exception"] = self.formatException(record.exc_info)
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
