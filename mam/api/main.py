"""Service API."""
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Annotated

from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES, GZipMiddleware
from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from mam.api.backup_routes import router as backup_router
from mam.api.auth_routes import router as auth_router, users_router
from mam.api.admission import AdmissionControl
from mam.api.asset_routes import router as asset_router
from mam.api.deps import get_db
from mam.api.uploads import BODY_MAX
from mam.api.openapi import DESCRIPTION, SWAGGER_DIR, TAGS, setup_openapi, swagger_page
from mam.config import get_settings
from mam.api.encode_profile_routes import router as encode_profile_router
from mam.api.folder_routes import router as folder_router
from mam.api.ingest_routes import router as ingest_router
from mam.api.ingest_agent_routes import router as ingest_agent_router
from mam.api.ingest_schedule_routes import router as ingest_schedule_router
from mam.api.job_routes import router as job_router
from mam.api.media_routes import router as media_router
from mam.api.settings_routes import router as settings_router
from mam.api.metadata_field_routes import router as metadata_field_router
from mam.api.group_routes import router as group_router
from mam.api.home_routes import router as home_router
from mam.api.ldap_routes import router as ldap_router
from mam.api.mxl_routes import router as mxl_router
from mam.api.archive_routes import router as archive_router
from mam.api.chunked_uploads import router as chunked_router
from mam.api.adobe_routes import router as premiere_router
from mam.api.agent_download_routes import router as agent_download_router
from mam.api.mos_routes import router as mos_router
from mam.api.stats_routes import router as stats_router
from mam.api.storage_routes import router as storage_router
from mam.api.system_routes import router as system_router
from mam.api.tams_routes import router as tams_router, settings_router as tams_settings_router
from mam.api.capability_routes import router as capability_router
from mam.api.send_routes import router as send_router
from mam.api.script_test_routes import router as script_test_router
from mam.api.workflow_routes import router as workflow_router
from mam.api.ui_files import UiFiles
from mam.api.saved_search_routes import router as saved_search_router
from mam.api.https_routes import internal_router as https_internal_router, settings_router as https_settings_router
from mam.api.sso_routes import router as sso_router, settings_router as sso_settings_router
from mam.api.subclip_routes import router as subclip_router
from mam.api.annotation_routes import router as annotation_router
from mam.api.link_routes import router as link_router
from mam.api.logo_routes import router as logo_router
from mam.api.token_routes import router as token_router
from mam.api.version_routes import router as version_router
from mam import metrics, tracing
from mam.logs import configure_logging, log_context
from mam.queue import TaskQueue, get_queue
from mam.storage import S3Storage, get_storage

log = logging.getLogger(__name__)
PROBE_PATHS = ("/health", "/ready")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


# Configuré à l'import : uvicorn charge l'application avant ses premiers logs de démarrage.
configure_logging("api")
# Documentation : schéma OpenAPI généré depuis le code (/openapi.json) et Swagger UI servie par l'API (/docs), sans
# CDN ; ReDoc (chargé depuis un CDN par FastAPI) n'est pas proposé. API_DOCS_ENABLED=false retire les deux (404).
DOCS_ENABLED = get_settings().api_docs_enabled
OPENAPI_URL = "/openapi.json"
# max_body_size : corps de requête bornés avant toute lecture (dépôts : limite propre, mam.api.uploads).
app = FastAPI(title="Theia API", version="0.1.0", description=DESCRIPTION, openapi_tags=TAGS,
              openapi_url=OPENAPI_URL if DOCS_ENABLED else None, docs_url=None, redoc_url=None, max_body_size=BODY_MAX)
app.add_middleware(AdmissionControl, limit=get_settings().api_concurrency, queue_timeout=get_settings().api_queue_timeout)
# Compression gzip des réponses de plus de 1 Ko (JSON des listes, arborescence, interface) : ~10 fois moins à
# transférer. Jamais pour les médias : vidéo, audio, images et réponses partielles (206) exclues par Starlette,
# téléchargements (application/octet-stream, originaux de plusieurs Go) exclus ici.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5,
                   exclude_content_types=(*DEFAULT_EXCLUDED_CONTENT_TYPES, "application/octet-stream"))
setup_openapi(app)
app.include_router(auth_router)
app.include_router(users_router)
app.include_router(sso_router)
app.include_router(sso_settings_router)
app.include_router(https_settings_router)
app.include_router(https_internal_router)
app.include_router(token_router)
app.include_router(folder_router)
app.include_router(asset_router)
app.include_router(version_router)
app.include_router(media_router)
app.include_router(job_router)
app.include_router(home_router)
app.include_router(ingest_router)
app.include_router(ingest_schedule_router)
app.include_router(ingest_agent_router)
app.include_router(storage_router)
app.include_router(send_router)
app.include_router(subclip_router)
app.include_router(annotation_router)
app.include_router(link_router)
app.include_router(settings_router)
app.include_router(logo_router)
app.include_router(encode_profile_router)
app.include_router(backup_router)
app.include_router(metadata_field_router)
app.include_router(group_router)
app.include_router(ldap_router)
app.include_router(mxl_router)
app.include_router(system_router)
app.include_router(stats_router)
app.include_router(mos_router)
app.include_router(archive_router)
app.include_router(chunked_router)
app.include_router(premiere_router)
app.include_router(agent_download_router)
app.include_router(capability_router)
app.include_router(workflow_router)
app.include_router(script_test_router)
app.include_router(saved_search_router)
app.include_router(tams_settings_router)
app.include_router(tams_router)

# Interface web : fichiers statiques servis par l'API (même origine, aucun service supplémentaire).
UI_DIR = Path(__file__).resolve().parent.parent / "ui" / "static"
# Aucun script ni style en ligne, aucune ressource externe : limite l'impact d'une injection.
# media-src blob: : seul ajout, pour le lecteur du proxy en direct (Media Source Extensions, URL blob: créée
# par la page elle-même) ; les scripts restent limités à 'self'.
UI_SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                                "media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                                "form-action 'self'; object-src 'none'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}
app.mount("/ui", UiFiles(UI_DIR), name="ui")
# Swagger UI : même politique que l'interface (scripts et ressources de l'API seulement) ; styles en ligne permis car
# Swagger UI en pose sur ses éléments (attributs style), jamais de script en ligne ni d'appel externe.
DOCS_SECURITY_HEADERS = {**UI_SECURITY_HEADERS, "Content-Security-Policy": UI_SECURITY_HEADERS["Content-Security-Policy"]
                         .replace("style-src 'self'", "style-src 'self' 'unsafe-inline'")}
if DOCS_ENABLED:
    app.mount("/docs/static", StaticFiles(directory=SWAGGER_DIR), name="docs-static")

    @app.get("/docs", include_in_schema=False)
    def docs() -> HTMLResponse:
        """Swagger UI : documentation et essai des appels (bouton « Authorize » pour le jeton)."""
        return HTMLResponse(swagger_page(OPENAPI_URL))


def _observability() -> None:
    """Métriques (port METRICS_PORT, hors du port de l'API, jamais publié hors du réseau interne) avec l'état partagé
    (files, retards, statuts), et traces OpenTelemetry si un collecteur est configuré."""
    import os
    from mam.db import get_engine, get_session
    if int(os.environ.get("METRICS_PORT", "0") or 0) > 0:
        from mam.config import get_settings
        metrics.register_state_collector(get_session, get_queue().r, get_settings().task_visibility_timeout)
        metrics.start_metrics_server("api")
    tracing.setup_tracing("api", app=app, engine=get_engine() if tracing_wanted() else None)


def tracing_wanted() -> bool:
    import os
    return bool(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"))


_observability()


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/ui/")


@app.middleware("http")
async def request_context(request: Request, call_next):
    """Identifiant de requête (X-Request-ID repris s'il est valide, sinon généré) et log d'accès."""
    incoming = request.headers.get("x-request-id", "")
    request_id = incoming if REQUEST_ID_RE.match(incoming) else uuid.uuid4().hex
    start = time.perf_counter()
    status_code = 500
    metrics.HTTP_IN_FLIGHT.inc()
    with log_context(request_id=request_id):
        try:
            response = await call_next(request)
            status_code = response.status_code
        finally:
            # Route = modèle de chemin (/assets/{asset_id}), jamais le chemin réel : cardinalité bornée.
            matched = request.scope.get("route")
            route = getattr(matched, "path", None) or "unmatched"
            elapsed = time.perf_counter() - start
            metrics.HTTP_IN_FLIGHT.dec()
            metrics.HTTP_REQUESTS.labels(request.method, route, str(status_code)).inc()
            metrics.HTTP_DURATION.labels(request.method, route).observe(elapsed)
            # Message lisible (« GET /assets/{asset_id} → 404 en 3 ms ») et champs pour les recherches. Niveau : error pour
            # une erreur du serveur (5xx) ; debug pour les sondes (/health, /ready, appelées en boucle) et les fichiers de
            # l'interface et de Swagger qui réussissent (une page en charge une vingtaine) ; info sinon.
            duration_ms = round((time.perf_counter() - start) * 1000, 1)
            path = request.url.path
            static = path.startswith(("/ui/", "/docs/static/")) and status_code < 400
            level = (logging.ERROR if status_code >= 500 else
                     logging.DEBUG if path in PROBE_PATHS or static else logging.INFO)
            shown = route if route != "unmatched" else path
            log.log(level, f"{request.method} {shown} → {status_code} en {duration_ms:g} ms", extra={
                "event": "http_request", "method": request.method, "path": path, "route": route,
                "status": status_code, "duration_ms": duration_ms,
                **({"action": "erreur du serveur : consulter les logs de l'API autour de cette requête (request_id)"}
                   if status_code >= 500 else {}),
            })
    response.headers["X-Request-ID"] = request_id
    if request.url.path.startswith("/ui"):
        cache = response.headers.get("Cache-Control")                 # fichiers à adresse versionnée (mam.api.ui_files)
        response.headers.update(UI_SECURITY_HEADERS)
        if cache:
            response.headers["Cache-Control"] = cache
    elif request.url.path == "/docs" or request.url.path.startswith("/docs/") or request.url.path == OPENAPI_URL:
        response.headers.update(DOCS_SECURITY_HEADERS)
    return response


@app.exception_handler(PoolTimeout)
async def pool_exhausted(request: Request, exc: PoolTimeout) -> JSONResponse:
    """Pool PostgreSQL épuisé (aucune connexion libre après DB_POOL_TIMEOUT) : 503 immédiat et réessai conseillé,
    plutôt qu'une erreur 500 après 30 s d'attente qui bloquait les fils de traitement (effondrement sous charge)."""
    log.warning("pool PostgreSQL épuisé : requête refusée (503)", extra={"path": request.url.path})
    return JSONResponse({"detail": "service momentanément saturé, réessayer dans quelques secondes"}, status_code=503,
                        headers={"Retry-After": "2"})


@app.exception_handler(OperationalError)
async def database_unavailable(request: Request, exc: OperationalError) -> JSONResponse:
    """PostgreSQL injoignable (redémarrage, bascule vers la réplique) : 503 et réessai conseillé. Toute autre erreur de la base
    (verrou, requête annulée…) reste une erreur 500, avec sa trace."""
    code = getattr(exc.orig, "sqlstate", None)
    if code is not None and not code.startswith(("08", "57P")):
        raise exc
    log.warning("PostgreSQL injoignable : requête refusée (503)", extra={"event": "database_unavailable", "path": request.url.path,
                "action": "vérifier le service PostgreSQL si le message se répète"})
    return JSONResponse({"detail": "base de données momentanément injoignable, réessayer dans quelques secondes"}, status_code=503,
                        headers={"Retry-After": "2"})


@app.get("/health", tags=["santé"])
async def health() -> dict:
    """Vivacité : le processus répond. Ne vérifie aucune dépendance. Asynchrone : servie par la boucle d'événements,
    même quand le pool de threads des routes synchrones est saturé (sinon un pic de charge passait pour une panne)."""
    return {"status": "ok"}


@app.get("/ready", tags=["santé"], responses={503: {"description": "une dépendance est indisponible (détail dans `checks`)"}})
def ready(
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[S3Storage, Depends(get_storage)],
    queue: Annotated[TaskQueue, Depends(get_queue)],
) -> JSONResponse:
    """Disponibilité : PostgreSQL, Redis et stockage objet joignables. 503 sinon."""
    checks = {
        "postgres": lambda: db.execute(text("SELECT 1")),
        "redis": queue.ping,
        "storage": storage.ping,
    }
    results = {}
    for name, check in checks.items():
        try:
            check()
            results[name] = "ok"
        except Exception as exc:
            # Détail dans les logs uniquement : la réponse n'expose ni hôte ni identifiants.
            log.warning("contrôle de disponibilité (/ready) : dépendance injoignable, l'API répond 503 et le répartiteur peut l'écarter", extra={"event": "ready_dependency_down", "action": "vérifier le service indiqué dans « dependency »", "dependency": name, "error": repr(exc)[:300]})
            results[name] = "error"
    ok = all(v == "ok" for v in results.values())
    return JSONResponse({"status": "ready" if ok else "not_ready", "checks": results},
                        status_code=200 if ok else 503)
