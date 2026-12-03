"""Traces OpenTelemetry : SQLAlchemy non prise en charge par l'instrumentation → simple information (rien à faire),
jamais une anomalie qui demande une action (action_required) à chaque démarrage."""
import json
import logging

from sqlalchemy import create_engine

from mam import tracing
from mam.logs import JsonFormatter


def test_unsupported_sqlalchemy_is_info_without_action(monkeypatch, caplog):
    import opentelemetry.instrumentation.dependencies as deps
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:9")       # aucun envoi sans span
    monkeypatch.setattr(tracing, "_enabled", False)
    import opentelemetry.exporter.otlp.proto.http.trace_exporter as otlp
    from opentelemetry.sdk.trace.export import SpanExporter
    monkeypatch.setattr(deps, "get_dependency_conflicts", lambda req: "sqlalchemy 2.1.9 hors de « >= 1.0.0, < 2.1.0 »")
    monkeypatch.setattr(otlp, "OTLPSpanExporter", type("Nul", (SpanExporter,), {"export": lambda self, spans: None}))
    monkeypatch.setattr(tracing.trace, "set_tracer_provider", lambda provider: None)   # rien de global modifié
    import opentelemetry.sdk.trace.export as export
    monkeypatch.setattr(export, "BatchSpanProcessor", export.SimpleSpanProcessor)      # aucun fil en arrière-plan
    with caplog.at_level(logging.INFO, logger="mam.tracing"):
        assert tracing.setup_tracing("test", engine=create_engine("sqlite://"))
    rec = next(r for r in caplog.records if getattr(r, "event", None) == "tracing_sql_disabled")
    assert rec.levelno == logging.INFO and not hasattr(rec, "action")
    entry = json.loads(JsonFormatter("api").format(rec))
    assert entry["action_required"] is False and entry["level"] == "info" and "2.1.9" in entry["detail"]

