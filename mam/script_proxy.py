"""Proxy des scripts de workflow : seul passage vers l'extérieur des conteneurs de scripts « avec accès réseau ».

Les conteneurs de scripts sont rattachés à un réseau interne sans sortie (SCRIPT_EGRESS_NETWORK) ; ce service est
aussi sur le réseau de Theia. Chaque connexion (HTTP ou tunnel CONNECT pour HTTPS) :
- s'identifie par « <job>.<mode>:<signature> » (HMAC de MAM_SECRET_KEY, calculé par le service transcoder pour CE
  travail) : un script ne peut ni changer de mode, ni se faire passer pour un autre travail ;
- mode « hosts » : seulement les hôtes de Paramètres → Hôtes d'API (hôte et port de leur adresse de base) ;
- mode « free » : Internet, jamais une adresse privée, locale ou réservée (base, stockage, Valkey… restent hors
  d'atteinte) ;
- est journalisée (événement script_proxy_connection : travail, mode, hôte, port, décision, octets) et notée dans
  Valkey pour le journal de l'étape (job_calls).

Lancement : python -m mam.script_proxy (port SCRIPT_PROXY_PORT, 3128).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import signal
import socket
import time
from urllib.parse import urlparse

log = logging.getLogger("mam.script_proxy")

CALLS_KEY = "mam:script:calls:{job}"
CALLS_TTL = 86400
MAX_CALLS = 200
ALLOWLIST_TTL = 30.0
IDLE_SECONDS = 300
MAX_HEADER = 64 * 1024


def _key() -> bytes:
    from mam.config import get_settings
    secret = get_settings().secret_key
    if not secret or len(secret) < 16:
        raise RuntimeError("MAM_SECRET_KEY absente ou trop courte : accès réseau des scripts impossible")
    return hashlib.sha256(b"theia-script-proxy:" + secret.encode()).digest()


def job_credentials(job_id: str, mode: str) -> str:
    """Identifiant du proxy pour un travail : « <job>.<mode>:<signature> »."""
    if mode not in ("hosts", "free"):
        raise ValueError("mode inconnu")
    user = f"{job_id}.{mode}"
    return f"{user}:{hmac.new(_key(), user.encode(), hashlib.sha256).hexdigest()}"


def check_credentials(header: str | None) -> tuple[str, str] | None:
    """(job, mode) d'un en-tête Proxy-Authorization valide ; None sinon."""
    if not header or not header.lower().startswith("basic "):
        return None
    try:
        user, _, sig = base64.b64decode(header[6:].strip()).decode().partition(":")
    except Exception:
        return None
    job, _, mode = user.rpartition(".")
    if mode not in ("hosts", "free") or not job:
        return None
    good = hmac.new(_key(), user.encode(), hashlib.sha256).hexdigest()
    return (job, mode) if hmac.compare_digest(good, sig) else None


def public_address(ip: str) -> bool:
    a = ipaddress.ip_address(ip)
    # is_global : écarte aussi 100.64.0.0/10 (réseaux d'opérateur, Tailscale), qui n'est pas « privé » pour Python.
    return a.is_global and not (a.is_private or a.is_loopback or a.is_link_local or a.is_multicast or a.is_reserved or a.is_unspecified
                or (a.version == 6 and a.ipv4_mapped and not public_address(str(a.ipv4_mapped))))


def declared_hosts(endpoints: list[dict]) -> set[tuple[str, int]]:
    out = set()
    for e in endpoints:
        u = urlparse(e.get("base_url") or "")
        if u.hostname:
            out.add((u.hostname.lower(), u.port or (443 if u.scheme == "https" else 80)))
    return out


def decide(mode: str, host: str, port: int, allowed: set[tuple[str, int]], resolved: list[str]) -> str | None:
    """None si la connexion est permise, sinon la raison du refus."""
    if mode == "hosts":
        return None if (host.lower(), port) in allowed else "hôte non déclaré (Paramètres → Hôtes d'API)"
    if not resolved:
        return "nom introuvable"
    bad = [ip for ip in resolved if not public_address(ip)]
    return f"adresse interne interdite ({bad[0]})" if bad else None


def job_calls(job_id: str) -> list[dict]:
    """Connexions d'un travail (journal de l'étape) ; [] si Valkey est injoignable."""
    try:
        from mam.queue import get_queue
        r = get_queue().r
        rows = r.lrange(CALLS_KEY.format(job=job_id), 0, MAX_CALLS - 1)
        return [json.loads(x) for x in rows]
    except Exception:
        return []


class Proxy:
    def __init__(self, endpoints_loader=None, redis=None):
        self.endpoints_loader = endpoints_loader or _load_endpoints
        self.redis = redis
        self._allowed: set[tuple[str, int]] = set()
        self._loaded = 0.0

    def allowed(self) -> set[tuple[str, int]]:
        if time.monotonic() - self._loaded > ALLOWLIST_TTL:
            try:
                self._allowed = declared_hosts(self.endpoints_loader())
                self._loaded = time.monotonic()
            except Exception:
                log.warning("hôtes d'API non relus : liste précédente gardée", exc_info=True,
                            extra={"event": "script_proxy_allowlist_failed"})
        return self._allowed

    def record(self, job: str, mode: str, host: str, port: int, method: str, refused: str | None, sent: int, received: int):
        row = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "method": method, "host": host, "port": port,
               "allowed": refused is None, "reason": refused, "sent": sent, "received": received}
        log.info("connexion d'un script de workflow : %s %s:%s %s", method, host, port, "refusée" if refused else "permise",
                 extra={"event": "script_proxy_connection", "media_job_id": job, "mode": mode, "host": host, "port": port,
                        "allowed": refused is None, "reason": refused, "bytes_sent": sent, "bytes_received": received})
        try:
            r = self.redis
            if r is None:
                from mam.queue import get_queue
                r = get_queue().r
            key = CALLS_KEY.format(job=job)
            r.rpush(key, json.dumps(row))
            r.ltrim(key, 0, MAX_CALLS - 1)
            r.expire(key, CALLS_TTL)
        except Exception:
            pass

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
        except Exception:
            writer.close()
            return
        if len(head) > MAX_HEADER:
            return await self._reply(writer, 431, "en-têtes trop longs")
        lines = head.decode("latin-1").split("\r\n")
        try:
            method, target, version = lines[0].split(" ", 2)
        except ValueError:
            return await self._reply(writer, 400, "requête invalide")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        who = check_credentials(headers.get("proxy-authorization"))
        if who is None:
            return await self._reply(writer, 407, "identifiant du proxy des scripts absent ou invalide",
                                     extra=b"Proxy-Authenticate: Basic realm=\"theia-scripts\"\r\n")
        job, mode = who
        if method == "CONNECT":
            host, _, port_s = target.rpartition(":")
            host = host.strip("[]")
        else:
            u = urlparse(target)
            if u.scheme != "http" or not u.hostname:
                return await self._reply(writer, 400, "adresse absolue http:// attendue (https : tunnel CONNECT)")
            host, port_s = u.hostname, str(u.port or 80)
        try:
            port = int(port_s)
        except ValueError:
            return await self._reply(writer, 400, "port invalide")
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
            resolved = sorted({i[4][0] for i in infos})
        except OSError:
            resolved = []
        refused = decide(mode, host, port, self.allowed(), resolved)
        if refused:
            self.record(job, mode, host, port, method, refused, 0, 0)
            return await self._reply(writer, 403, f"connexion refusée : {refused}")
        target_ip = resolved[0] if resolved else host
        try:
            up_r, up_w = await asyncio.wait_for(asyncio.open_connection(target_ip, port), 15)
        except Exception as exc:
            self.record(job, mode, host, port, method, f"injoignable : {type(exc).__name__}", 0, 0)
            return await self._reply(writer, 502, "hôte injoignable")
        counts = [0, 0]
        if method == "CONNECT":
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
        else:
            u = urlparse(target)
            path = (u.path or "/") + (f"?{u.query}" if u.query else "")
            kept = [line for line in lines[1:] if line and not line.lower().startswith(("proxy-", "connection:"))]
            first = f"{method} {path} {version}\r\n" + "\r\n".join(kept) + "\r\nConnection: close\r\n\r\n"
            up_w.write(first.encode("latin-1"))
            counts[0] += len(first)
        await asyncio.gather(self._pipe(reader, up_w, counts, 0), self._pipe(up_r, writer, counts, 1))
        self.record(job, mode, host, port, method, None, counts[0], counts[1])

    @staticmethod
    async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter, counts: list[int], i: int) -> None:
        try:
            while True:
                data = await asyncio.wait_for(src.read(65536), IDLE_SECONDS)
                if not data:
                    break
                counts[i] += len(data)
                dst.write(data)
                await dst.drain()
        except Exception:
            pass
        finally:
            try:
                dst.close()
            except Exception:
                pass

    @staticmethod
    async def _reply(writer: asyncio.StreamWriter, code: int, message: str, extra: bytes = b"") -> None:
        body = message.encode()
        reason = {400: "Bad Request", 403: "Forbidden", 407: "Proxy Authentication Required", 431: "Too Large",
                  502: "Bad Gateway"}.get(code, "Error")
        writer.write(f"HTTP/1.1 {code} {reason}\r\nContent-Type: text/plain; charset=utf-8\r\n".encode() + extra +
                     f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        try:
            await writer.drain()
        finally:
            writer.close()


def _load_endpoints() -> list[dict]:
    from mam.api.settings_routes import get_api_endpoints
    from mam.db import get_session
    with get_session() as db:
        return get_api_endpoints(db)


def main() -> None:
    from mam.logs import configure_logging
    configure_logging("script-proxy")
    _key()                                                    # refus explicite au démarrage sans MAM_SECRET_KEY
    port = int(os.environ.get("SCRIPT_PROXY_PORT", "3128"))
    proxy = Proxy()

    async def serve():
        server = await asyncio.start_server(proxy.handle, "0.0.0.0", port)
        log.info("proxy des scripts prêt", extra={"event": "script_proxy_ready", "port": port})
        stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):        # sinon le processus n° 1 du conteneur ignore SIGTERM
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        await stop.wait()
        server.close()                                     # plus de nouvelle connexion ; celles en cours ont 5 s
        try:
            await asyncio.wait_for(server.wait_closed(), 5)
        except TimeoutError:
            pass
    asyncio.run(serve())


if __name__ == "__main__":
    main()
