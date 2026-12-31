"""Présence : dit à Theia quel est ce poste et ce qu'il fait (Paramètres → Échanges → Postes d'ingest)."""
import logging
import platform
import threading
import time
import uuid
from pathlib import Path

from theia_ingest import __version__
from theia_ingest.engine import Engine
from theia_ingest.theia import Theia, TheiaError, TheiaUnavailable

log = logging.getLogger(__name__)
EVERY = 30                                     # secondes entre deux annonces sans changement
LIVE = 5                                       # pendant un déchargement
KEPT = 10


def system() -> str:
    try:
        if platform.system() == "Linux":
            return platform.freedesktop_os_release().get("PRETTY_NAME", "Linux")[:100]
        if platform.system() == "Darwin":
            return f"macOS {platform.mac_ver()[0]}"
    except OSError:
        pass
    return f"{platform.system()} {platform.release()}".strip()[:100]


def offload(row: dict, live: dict | None) -> dict:
    """Résumé d'un déchargement (ligne de Store.summary)."""
    copy, upload = row["copy_state"], row["upload_state"]
    if copy in ("failed", "cancelled"):
        state = copy
    elif copy != "done":
        state = "copying"
    else:
        state = {"none": "copied", "done": "sent", "failed": "failed", "cancelled": "cancelled"}.get(upload, "sending")
    # Un fichier en cours compte pour sa part : lu une fois, puis relu sur chaque disque.
    part = live["bytes"] / live["total"] * live["size"] if live and live["total"] else 0
    done, total = (row["copied"] + part, row["size"]) if copy != "done" else (row["sent"], row["upload_size"])
    return {"id": row["id"], "name": row["name"], "kind": row["kind"], "state": state, "files": row["files"], "size": row["size"], "clips": row["medias"],
            "clips_sent": row["medias_sent"], "percent": min(100, int(done * 100 / total)) if total else 0,
            "error": (row["error"] or "")[:500] or None if state in ("failed", "sending") else None}


class Presence:
    def __init__(self, engine: Engine, theia: Theia, data: Path):
        """`theia` : client à part, au délai court ; celui du moteur reçoit l'identifiant du poste."""
        self._engine, self._theia, self._file = engine, theia, data / "agent-id"
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="présence", daemon=True)
        self._sent: list | None = None
        self._next = 0.0
        self.refused = False                   # accès coupé depuis Theia, ou expiré
        try:
            self.id = str(uuid.UUID(self._file.read_text().strip()))
        except (OSError, ValueError):
            self._renew()

    def _renew(self) -> None:
        self.id = str(uuid.uuid4())
        self._file.parent.mkdir(parents=True, exist_ok=True)
        self._file.write_text(self.id + "\n")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(6)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.step()
            except Exception:                  # ne doit jamais gêner les copies
                log.exception("annonce à Theia")
                self._next = time.monotonic() + EVERY
            self._stop.wait(1)

    def step(self) -> None:
        rows = [offload(r, self._engine.live.get(r["id"])) for r in self._engine.store.summary()]
        rows.sort(key=lambda o: o["state"] not in ("copying", "sending"))      # en cours d'abord, puis du plus récent au plus ancien
        rows = rows[:KEPT]
        states, now = [(o["id"], o["state"]) for o in rows], time.monotonic()
        if now < self._next and self._sent in (None, states):       # un changement est annoncé aussitôt, sauf après un échec
            return
        busy = any(o["state"] in ("copying", "sending") for o in rows)
        self._next = now + (LIVE if busy else EVERY)
        body = {"name": (platform.node() or "poste")[:100], "platform": system(), "version": __version__, "offloads": rows}
        try:
            try:
                self._theia.announce(self.id, body)
            except TheiaError as exc:
                if exc.status != 409:
                    raise
                self._renew()                  # réglages repris par un autre compte Theia
                self._theia.announce(self.id, body)
        except TheiaUnavailable:
            self._sent, self._next = None, now + EVERY
        except TheiaError as exc:
            self._sent, self._next = None, now + EVERY
            if exc.status == 401 and not self.refused:
                log.warning("Theia refuse l'accès de ce poste : connexion coupée par un administrateur, ou expirée")
            elif exc.status not in (401, 404, 405):    # 404, 405 : Theia plus ancien
                log.warning("annonce refusée : %s", exc)
            self.refused = exc.status == 401
        else:
            self.refused, self._sent, self._engine.theia.agent_id = False, states, self.id
