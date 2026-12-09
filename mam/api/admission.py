"""Contrôle d'admission de l'API : au plus API_MAX_CONCURRENCY requêtes en cours de traitement par processus.

Pourquoi (campagne de charge, scripts/loadtest/RESULTS-campagne.md) : les routes synchrones passent d'un fil du pool
de threads à l'autre (dépendances, route, sérialisation). Au-delà d'environ 400 utilisateurs, des requêtes gardaient
une connexion PostgreSQL en attendant un fil, pendant que tous les fils attendaient une connexion : l'API s'arrêtait
net (CPU à 1 %, connexions « idle in transaction »). En limitant les requêtes en cours au nombre de connexions du pool
(une session par requête), chaque requête admise obtient sa connexion : l'interblocage devient impossible. Les
suivantes attendent dans la boucle d'événements (sans fil ni connexion) au plus API_QUEUE_TIMEOUT secondes, puis
reçoivent 503 avec Retry-After.

La place est rendue dès le début de la réponse : un streaming (vignette, proxy, original), qui a déjà rendu sa
connexion, ne l'occupe pas pendant le transfert. Non comptés : /health, /metrics, fichiers de l'interface et de la
documentation, dépôts multipart (un envoi long ne doit pas bloquer l'API ; leur connexion est rendue pendant la
lecture du fichier)."""
import asyncio
import json
import logging

log = logging.getLogger("mam.api.admission")
EXEMPT_PREFIXES = ("/health", "/metrics", "/ui", "/docs", "/openapi.json", "/favicon")
BUSY = json.dumps({"detail": "service momentanément saturé, réessayer dans quelques secondes"}).encode()


class AdmissionControl:
    def __init__(self, app, limit: int, queue_timeout: float):
        self.app, self.limit, self.queue_timeout = app, max(1, limit), queue_timeout
        self._sem: asyncio.Semaphore | None = None       # créé dans la boucle du processus (uvicorn --workers)

    def _exempt(self, scope) -> bool:
        if scope["type"] != "http":
            return True
        path = scope.get("path", "")
        if path == "/" or path.startswith(EXEMPT_PREFIXES):
            return True
        if scope.get("method") == "POST":
            ctype = dict(scope.get("headers") or []).get(b"content-type", b"")
            return ctype.startswith(b"multipart/form-data")
        return False

    async def __call__(self, scope, receive, send):
        if self._exempt(scope):
            await self.app(scope, receive, send)
            return
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.limit)
        try:
            await asyncio.wait_for(self._sem.acquire(), self.queue_timeout)
        except TimeoutError:
            log.warning("API saturée : requête refusée après %.0f s d'attente (503)", self.queue_timeout,
                        extra={"path": scope.get("path"), "limit": self.limit})
            await send({"type": "http.response.start", "status": 503,
                        "headers": [(b"content-type", b"application/json"), (b"retry-after", b"2"),
                                    (b"content-length", str(len(BUSY)).encode())]})
            await send({"type": "http.response.body", "body": BUSY})
            return
        held = True

        def release():
            nonlocal held
            if held:
                held = False
                self._sem.release()

        async def send_and_release(message):
            if message["type"] == "http.response.start":
                release()
            await send(message)

        try:
            await self.app(scope, receive, send_and_release)
        finally:
            release()
