"""Service guardian, sur le worker : prévient quand Theia ne répond plus, et contrôle l'intégrité des médias (mam.fixity).

Le reste des alertes (mam.alerts) part de Theia lui-même : base, files ou manager arrêtés, il ne peut plus rien envoyer. Le guetteur
interroge l'API toutes les 30 s ; après DOWN_PROBES échecs de suite (5 min : une mise à jour n'alerte pas), un message aux
administrateurs, puis un seul au retour. Mêmes réglages que les alertes (Paramètres → Notifications).

Réglages et canal sont recopiés dans GUARDIAN_DIR tant que la base répond (secrets toujours chiffrés) : lisibles sans elle.
Le worker éteint, ou sans accès au serveur de courriel : rien ne part. Un guetteur ne se surveille pas lui-même.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import threading
import time
import urllib.error
import urllib.request

from mam import alerts

log = logging.getLogger("mam.guardian")

INTERVAL = 30
DOWN_PROBES = 10
UP_PROBES = 4
WHAT = {"postgres": "la base de données", "redis": "les files de tâches (Redis)", "storage": "le stockage des médias (MinIO)"}


def probe(url: str) -> str | None:
    """None : Theia fonctionne ; sinon ce qui ne va pas."""
    try:
        with urllib.request.urlopen(url, timeout=15):
            return None
    except urllib.error.HTTPError as exc:
        try:
            checks = json.loads(exc.read()).get("checks") or {}
            down = [WHAT.get(k, k) for k, v in checks.items() if v != "ok"]
        except (ValueError, OSError, AttributeError):
            down = []
        return "Theia ne peut plus joindre : " + ", ".join(down) if down else f"Theia répond en erreur (HTTP {exc.code})"
    except (OSError, ValueError):
        return "Theia ne répond plus : serveur éteint, en veille, coupé du réseau, ou service arrêté"


class Guardian:
    def __init__(self, session, directory: str, url: str, probe=probe, deliver=alerts.deliver, clock=time.time):
        self.session, self.url, self.probe, self.deliver, self.clock = session, url, probe, deliver, clock
        self.path = os.path.join(directory, "guardian.json")
        try:
            with open(self.path) as fh:
                self.state = json.load(fh)
        except (OSError, ValueError):
            self.state = {}
        self.bad = self.good = 0

    def _save(self) -> None:
        tmp = f"{self.path}.tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(self.state, fh)
        os.replace(tmp, self.path)

    def _refresh(self) -> None:
        """Réglages recopiés ; en cas d'échec, les derniers connus servent."""
        try:
            with self.session() as db:
                cfg = alerts.get_config(db)
                channel = next((c for c in alerts.get_channels(db) if c["id"] == cfg["channel"]), None)
                known = {"enabled": cfg["enabled"], "channel": channel, "to": alerts.admin_addresses(db, cfg)}
        except Exception as exc:
            log.info("réglages des alertes non relus (%s) : derniers connus gardés", type(exc).__name__)
            return
        if known != self.state.get("settings"):
            self.state["settings"] = known
            self._save()

    def _tell(self, subject: str, body: str) -> bool:
        s = self.state.get("settings") or {}
        if not s.get("enabled") or not s.get("channel"):
            return False
        try:
            self.deliver(s["channel"], s["to"], subject, body)
            return True
        except alerts.NotSent as exc:
            log.warning("alerte non envoyée : %s", exc, extra={"event": "guardian_not_sent"})
            return False

    def poll(self) -> None:
        problem = self.probe(self.url)
        if problem is None:
            self.bad, self.good = 0, self.good + 1
            if self.good % 4 == 1:
                self._refresh()
            if self.state.get("down_since") and self.good >= UP_PROBES:
                minutes = max(1, round((self.clock() - self.state["down_since"]) / 60))
                if self._tell("Theia fonctionne de nouveau", f"Interruption d'environ {minutes} min.") or self.good >= UP_PROBES * 10:
                    del self.state["down_since"]
                    self._save()
            return
        self.good, self.bad = 0, self.bad + 1
        if self.bad >= DOWN_PROBES and not self.state.get("down_since"):
            begin = self.clock() - self.bad * INTERVAL
            if self.bad == DOWN_PROBES:
                log.error("Theia ne fonctionne plus : %s", problem, extra={"event": "theia_down"})
            if self._tell("Theia ne fonctionne plus", f"{problem}.\n\nConstaté depuis le worker, depuis {round(self.bad * INTERVAL / 60)} min. "
                          "Un message suivra au retour ; aucun rappel d'ici là."):
                self.state["down_since"] = begin
                self._save()


def _loop(name: str, stop, step, busy: float, idle: float) -> None:
    while not stop.is_set():
        wait = idle
        try:
            wait = busy if step() else idle
        except Exception as exc:
            from mam.fixity import Stopped
            if not isinstance(exc, Stopped):
                log.warning("%s : %s: %s (nouvel essai)", name, type(exc).__name__, str(exc)[:200], extra={"event": "guardian_error"})
        stop.wait(wait)


def main() -> None:
    from mam.db import get_session
    from mam.fixity import Checker
    from mam.logs import configure_logging
    from mam.storage import get_storage
    configure_logging("guardian")
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    guardian = Guardian(get_session, os.environ.get("GUARDIAN_DIR", "/data"), os.environ.get("GUARDIAN_URL", "http://api:8000/ready"))
    checker = Checker(get_session, get_storage(), stop)
    threading.Thread(target=_loop, args=("intégrité des médias", stop, checker.poll, 1, 60), name="fixity", daemon=True).start()
    log.info("guetteur démarré", extra={"event": "guardian_started"})
    _loop("guetteur", stop, guardian.poll, INTERVAL, INTERVAL)


if __name__ == "__main__":
    main()
