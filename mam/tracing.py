"""Traces distribuées OpenTelemetry, envoyées en OTLP/HTTP (Jaeger : piles Swarm et Compose).

Activé seulement si `OTEL_EXPORTER_OTLP_ENDPOINT` (ou `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`) est défini ;
sinon tout reste sans effet (aucun export, coût négligeable). Variables standard OpenTelemetry :
`OTEL_TRACES_SAMPLER` (défaut parentbased_always_on ; Swarm/Compose : parentbased_traceidratio
avec `OTEL_TRACES_SAMPLER_ARG`), `OTEL_SERVICE_NAME` (défaut mam-<service>).

Ce qui est tracé : requêtes HTTP de l'API (hors /health, /ready, /ui), requêtes SQL, chaque mise en file
(span PRODUCER) et chaque tâche des files Redis (span CONSUMER, enfant du précédent : le contexte voyage dans
la tâche ; requête → indexation → dérivés FFmpeg forment une même trace, et le graphe des services relie
l'API et les workers), chaque job FFmpeg. Envoi à Alloy (OTLP), qui calcule le graphe des services et les
métriques des spans pour Prometheus, puis transmet les traces à Jaeger. Les logs JSON portent `trace_id` et
`span_id` pour passer d'un log à sa trace.
Aucune donnée personnelle ni secret en attribut (identifiants internes, types, issues seulement).
"""
import logging
import os
from contextlib import contextmanager

from opentelemetry import context, propagate, trace

log = logging.getLogger("mam.tracing")
_enabled = False
tracer = trace.get_tracer("mam")


def enabled() -> bool:
    return _enabled


def setup_tracing(service: str, app=None, engine=None) -> bool:
    """Configure l'export si un collecteur est indiqué ; instrumente l'application FastAPI et SQLAlchemy."""
    global _enabled
    if not (os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")):
        return False
    if _enabled:
        return True
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create({"service.name": os.environ.get("OTEL_SERVICE_NAME", f"mam-{service}"),
                                "deployment.environment": os.environ.get("MAM_ENV", "development")})
    provider = TracerProvider(resource=resource)        # échantillonnage : variables OTEL_TRACES_SAMPLER*
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    if app is not None:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        FastAPIInstrumentor.instrument_app(app, excluded_urls="health,ready,metrics,ui",
                                           exclude_spans=["receive", "send"])
    if engine is not None:
        from opentelemetry.instrumentation.dependencies import get_dependency_conflicts
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
        instrumentor = SQLAlchemyInstrumentor()
        conflict = get_dependency_conflicts(instrumentor.instrumentation_dependencies())
        if conflict is None:
            instrumentor.instrument(engine=engine)
        else:
            # Version de SQLAlchemy non prise en charge par l'instrumentation : une information explicite au lieu de
            # l'erreur générique de la bibliothèque. Niveau info et sans « action » : rien à faire en exploitation
            # (sinon action_required vaudrait vrai et le message remonterait comme une anomalie à chaque démarrage).
            # Les traces HTTP et des tâches restent actives ; se règle en mettant à jour la dépendance.
            log.info("traces des requêtes SQL désactivées : version de SQLAlchemy non prise en charge par "
                     "l'instrumentation OpenTelemetry (traces HTTP et des tâches conservées)",
                     extra={"event": "tracing_sql_disabled", "detail": str(conflict)[:200]})
    _enabled = True
    log.info("traces OpenTelemetry activées", extra={"otel_service": resource.attributes.get("service.name")})
    return True


def inject() -> dict | None:
    """Contexte de la trace courante à joindre à une tâche (None hors trace)."""
    if not _enabled:
        return None
    carrier: dict = {}
    propagate.inject(carrier)
    return carrier or None


@contextmanager
def producer_span(queue: str, task_type: str, asset_id: str):
    """Span de mise en file (PRODUCER) : parent du span CONSUMER du worker qui traitera la tâche. Sans lui, le
    consommateur serait rattaché au span HTTP de l'API et le lien API → worker n'apparaîtrait pas dans le graphe des
    services (Alloy, connecteur servicegraph : couples client/serveur et producteur/consommateur)."""
    if not _enabled:
        yield None
        return
    with tracer.start_as_current_span(f"{queue} publish", kind=trace.SpanKind.PRODUCER,
                                      attributes={"messaging.system": "redis", "messaging.destination.name": queue,
                                                  "messaging.operation": "publish", "mam.task.type": task_type,
                                                  "mam.asset_id": asset_id}) as s:
        yield s


@contextmanager
def task_span(queue: str, task_type: str, asset_id: str, attempt: int, carrier: dict | None):
    """Span d'une tâche de file, rattaché à la trace qui l'a créée (s'il y en a une)."""
    if not _enabled:
        yield None
        return
    token = context.attach(propagate.extract(carrier or {}))
    try:
        with tracer.start_as_current_span(f"{queue} {task_type}", kind=trace.SpanKind.CONSUMER,
                                          attributes={"messaging.system": "redis", "messaging.destination.name": queue,
                                                      "mam.task.type": task_type, "mam.asset_id": asset_id,
                                                      "mam.task.attempt": attempt}) as span:
            yield span
    finally:
        context.detach(token)


@contextmanager
def span(name: str, **attributes):
    if not _enabled:
        yield None
        return
    with tracer.start_as_current_span(name, attributes=attributes) as s:
        yield s


def current_ids() -> dict:
    """trace_id / span_id du span courant (hexadécimal), pour les logs ; vide hors trace."""
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return {}
    return {"trace_id": format(ctx.trace_id, "032x"), "span_id": format(ctx.span_id, "016x")}
