"""Interface web et API locales. Pas de compte : l'agent n'écoute que sur ce poste, et refuse les requêtes venues d'autres sites."""
import json
import logging
import os
import re
import shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from theia_ingest import __version__, cards, volumes
from theia_ingest.agent import Agent, CodeNeeded
from theia_ingest.engine import Duplicate, Refused
from theia_ingest.preview import NATIVE, Previews, byte_range
from theia_ingest.theia import TheiaError

log = logging.getLogger(__name__)
UI = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"), "/style.css": ("style.css", "text/css"),
      "/favicon.svg": ("favicon.svg", "image/svg+xml")}
MAX_BODY = 256 * 1024
HEADER = "X-Theia-Ingest"                      # un autre site ne peut pas l'ajouter sans l'accord du navigateur (CORS)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name == "posix"   # sous Windows, cette option laisserait deux agents prendre le même port

    def __init__(self, port: int, agent: Agent):
        self.agent, self.previews = agent, Previews()
        super().__init__(("127.0.0.1", port), Handler)
        self.hosts = {f"{h}:{self.server_port}" for h in ("127.0.0.1", "localhost")}


class Handler(BaseHTTPRequestHandler):
    server: Server
    server_version, sys_version = "theia-ingest", ""
    timeout = 30

    def log_message(self, fmt: str, *args) -> None:
        log.debug(fmt, *args)

    def _send(self, status: int, body: bytes, mime: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", f"{mime}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: object) -> None:
        self._send(status, json.dumps(data).encode())

    def _handle(self, action) -> None:
        # Nom d'hôte vérifié : un site qui ferait pointer son nom vers 127.0.0.1 est refusé.
        if self.headers.get("Host") not in self.server.hosts:
            return self._json(403, {"error": "hôte refusé"})
        try:
            action()
        except Duplicate as exc:
            self._json(409, {"error": str(exc), "duplicate": True})
        except CodeNeeded as exc:
            self._json(422, {"error": str(exc), "code_needed": True})
        except (Refused, cards.CardError) as exc:
            self._json(422, {"error": str(exc)})
        except TheiaError as exc:
            self._json(502, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log.exception("requête %s", self.path)
            self._json(500, {"error": "erreur interne, voir le journal de l'agent"})

    def do_GET(self) -> None:
        self._handle(self._get)

    def do_POST(self) -> None:
        self._handle(self._post)

    def _get(self) -> None:
        url, agent = urlsplit(self.path), self.server.agent
        if url.path in UI:
            name, mime = UI[url.path]
            return self._send(200, files("theia_ingest").joinpath("ui", name).read_bytes(), mime)
        if url.path == "/api/settings":
            cfg = agent.cfg                    # le token n'est jamais renvoyé
            return self._json(200, {"destinations": [str(d) for d in cfg.destinations] if cfg else [], "theia_url": cfg.theia_url or "" if cfg else "",
                                    "account": cfg.theia_account if cfg else None})
        if url.path == "/api/state" and agent.engine is None:
            return self._json(200, {"version": __version__, "setup": True})
        engine = self._engine()
        if url.path == "/api/state":
            jobs = engine.store.summary()
            for j in jobs:
                j["live"] = engine.live.get(j["id"])
            return self._json(200, {"version": __version__, "theia": engine.theia is not None,
                                    "refused": agent.presence is not None and agent.presence.refused, "destinations": [str(d) for d in engine.destinations],
                                    "volumes": self._volumes(), "jobs": jobs})
        if url.path == "/api/folders":
            return self._json(200, engine.theia.folders() if engine.theia else [])
        if url.path == "/api/scan":
            path = parse_qs(url.query).get("path", [""])[0]
            if not Path(path).is_absolute():
                raise Refused("chemin absolu attendu")
            card = cards.scan(Path(path))
            return self._json(200, {"kind": card.kind, "files": len(card.files), "size": card.size, "skipped": card.skipped[:20],
                                    **self.server.previews.add(card.root, [(f.path, f.size, f.media) for f in card.files])})
        if m := re.fullmatch(r"/api/jobs/(\d{1,15})/clips", url.path):
            root = engine.copy_root(int(m[1]))
            left = [f for f in engine.store.files(int(m[1])) if f["sha256"] and not f["chosen"]]
            return self._json(200, self.server.previews.add(root, [(f["path"], f["size"], bool(f["media"])) for f in left]))
        if m := re.fullmatch(r"/media/([\w-]{32})/(\d{1,6})/(direct|original|convert)", url.path):
            return self._media(m[1], int(m[2]), m[3])
        if m := re.fullmatch(r"/api/jobs/(\d{1,15})", url.path):
            job = engine.store.job(int(m[1]))
            if job:
                return self._json(200, {**job, "files": engine.store.files(job["id"])})
        self._json(404, {"error": "introuvable"})

    def _media(self, key: str, index: int, mode: str) -> None:
        previews = self.server.previews
        path = previews.find(key, index, original=mode != "direct")
        if path is None or mode == "convert" and not previews.ffmpeg:
            return self._json(404, {"error": "clip introuvable"})
        if mode == "convert":
            process = previews.convert(path)
            try:
                self.connection.settimeout(600)    # lecture en pause : le navigateur cesse de lire
                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                shutil.copyfileobj(process.stdout, self.wfile, 64 * 1024)
            except OSError:
                pass                           # lecteur fermé
            finally:
                process.kill()
                process.stdout.close()
                process.wait()
            return
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            asked = byte_range(self.headers.get("Range"), size)
            start, end = asked or (0, size - 1)
            self.send_response(206 if asked else 200)
            self.send_header("Content-Type", NATIVE.get(path.suffix.lower(), "application/octet-stream"))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(end - start + 1))
            if asked:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            f.seek(start)
            left = end - start + 1
            try:
                while left and (data := f.read(min(left, 256 * 1024))):
                    self.wfile.write(data)
                    left -= len(data)
            except OSError:
                pass                           # lecteur fermé, ou carte retirée
            if left:
                self.close_connection = True

    def _engine(self):
        if self.server.agent.engine is None:
            raise Refused("agent pas encore réglé : ouvrez son interface")
        return self.server.agent.engine

    def _volumes(self) -> list[dict]:
        cfg = self.server.agent.cfg
        targets, out = [d.resolve() for d in cfg.destinations], []
        for path, name in [*volumes.plugged(), *((p, p.name or str(p)) for p in cfg.sources)]:
            try:
                real = path.resolve()
                if any(real == t or real in t.parents or t in real.parents for t in targets):
                    continue                   # le disque de destination n'est pas une carte
                if path.is_dir():
                    out.append({"path": str(path), "name": name, "kind": cards.detect(path)})
            except (OSError, cards.CardError):
                continue                       # carte retirée pendant la lecture
        return out

    def _post(self) -> None:
        if self.headers.get(HEADER) != "1" or self.headers.get_content_type() != "application/json":
            return self._json(403, {"error": "requête refusée"})
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            self.close_connection = True
            return self._json(413, {"error": "requête trop longue"})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            raise Refused("JSON invalide") from None
        if not isinstance(body, dict):
            raise Refused("JSON : objet attendu")
        if self.path == "/api/settings":
            self.server.agent.configure(body)
            return self._json(200, {})
        engine = self._engine()
        if self.path == "/api/jobs":
            job = engine.create(body.get("source"), body.get("name"), theia_folder=body.get("theia_folder"), metadata=body.get("metadata"),
                                clips=body.get("clips", []), force=body.get("force") is True)
            return self._json(201, {"id": job})
        if m := re.fullmatch(r"/api/jobs/(\d{1,15})/send", self.path):
            engine.send(int(m[1]), body.get("clips"))
            return self._json(200, {"id": int(m[1])})
        if m := re.fullmatch(r"/api/jobs/(\d{1,15})/(retry|cancel)", self.path):
            (engine.retry if m[2] == "retry" else engine.cancel)(int(m[1]))
            return self._json(200, {"id": int(m[1])})
        self._json(404, {"error": "introuvable"})
