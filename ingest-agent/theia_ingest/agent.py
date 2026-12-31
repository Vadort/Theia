"""L'agent : réglages, base et moteur. Sans réglages, il attend ceux de l'interface."""
import logging
import os
import platform
import threading
from pathlib import Path

from theia_ingest import config
from theia_ingest.engine import Engine, Refused
from theia_ingest.presence import Presence
from theia_ingest.store import Store
from theia_ingest.theia import Theia, TheiaError

log = logging.getLogger(__name__)


def client(cfg: config.Config, timeout: float = 60) -> Theia | None:
    return Theia(cfg.theia_url, cfg.theia_token, timeout) if cfg.theia_url else None


class CodeNeeded(Refused):
    """Double authentification : le code manque."""


class Agent:
    def __init__(self, path: Path, cfg: config.Config | None):
        self.path, self.cfg = path, cfg
        self.port = cfg.port if cfg else config.DEFAULT_PORT
        self.data = cfg.data if cfg else config.data_dir()
        self.store: Store | None = None
        self.engine: Engine | None = None
        self.presence: Presence | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        self.store = Store(self.data / "ingest.db")
        if self.cfg:
            self._run(self.cfg)

    def _run(self, cfg: config.Config) -> None:
        if cfg.clear_text:
            log.warning("Theia est en HTTP : le token et les médias passent en clair sur le réseau")
        self.cfg, self.engine = cfg, Engine(self.store, cfg.destinations, client(cfg))
        self.engine.start()
        self.presence = Presence(self.engine, client(cfg, 5), self.data) if cfg.theia_url else None
        if self.presence:
            self.presence.start()

    def _halt(self) -> None:
        if self.presence:
            self.presence.stop()
        if self.engine:
            self.engine.stop()                 # la copie en cours reprendra au même fichier

    def stop(self) -> None:
        with self._lock:
            self._halt()
            if self.store:
                self.store.close()

    def configure(self, body: dict) -> None:
        """Réglages de l'interface : vérifiés, enregistrés, puis appliqués sans relancer l'agent."""
        raw = body.get("destinations")
        url, token, user, password, code = (body.get(k) or "" for k in ("theia_url", "theia_token", "username", "password", "code"))
        if not isinstance(raw, list) or not all(isinstance(v, str) for v in (*raw, url, token, user, password, code)):
            raise Refused("réglages invalides")
        destinations = [Path(d.strip()).expanduser() for d in raw if d.strip()]
        if not destinations:
            raise Refused("indiquez au moins un dossier de copie")
        for d in destinations:
            if not d.is_absolute() or not d.is_dir():
                raise Refused(f"dossier introuvable : {d} (créez-le d'abord, avec son chemin complet)")
            if not os.access(d, os.W_OK):
                raise Refused(f"écriture impossible dans {d}")
        url, token, old = url.strip().rstrip("/"), token.strip(), self.cfg
        same = old is not None and bool(url) and old.theia_url == url
        try:
            if url and user.strip():
                config.build(destinations, self.data, self.port, [], url, "x")      # adresse contrôlée avant d'y envoyer un mot de passe
                token = Theia(url).sign_in(user.strip(), password, code.strip() or None, f"Theia Ingest ({platform.node() or 'poste'})",
                                           old.theia_token if same else None)
            elif url and not token:
                if not same:                   # l'accès connu ne part jamais vers une adresse différente
                    raise Refused("connectez-vous avec votre compte Theia")
                token = old.theia_token
            cfg = config.build(destinations, self.data, self.port, old.sources if old else [], url or None, token or None)
            if url:
                cfg.theia_account = client(cfg).me().get("username")
        except config.ConfigError as exc:
            raise Refused(str(exc)) from exc
        except TheiaError as exc:
            if exc.code == "totp_required":
                raise CodeNeeded("entrez le code de votre double authentification") from exc
            raise Refused(f"connexion à Theia impossible, rien n'est enregistré. {exc}") from exc
        with self._lock:
            config.save(self.path, cfg)
            self._halt()
            self._run(cfg)
