"""Usage de la carte NVIDIA du nœud (Grafana, « Conteneurs et nœuds »).

Le lanceur n'a pas accès à la carte : un seul petit conteneur, muni du GPU et aussi restreint qu'un job (aucun réseau,
aucun montage), exécute `nvidia-smi` toutes les EVERY secondes ; un conteneur par mesure coûterait bien plus cher.
Il n'existe que si un essai a trouvé une carte utilisable et si le transcoder demande les mesures (supervision active).
Il s'arrête seul au bout d'une heure : un lanceur tué ne laisse jamais de conteneur éternel."""
import logging
import threading
import time
import uuid

log = logging.getLogger("mam.launcher")
LABEL = "mam.gpu-watch"
EVERY = 15
LIFETIME = 3600
STALE = 60                   # mesure plus ancienne : ignorée, plutôt qu'une valeur figée dans Grafana
RETRY = 300                  # après un échec, prochain conteneur au plus tôt
FIELDS = {"index": "index", "name": "name", "utilization": "utilization.gpu", "encoder": "utilization.encoder",
          "decoder": "utilization.decoder", "memory_used": "memory.used", "memory_total": "memory.total",
          "temperature": "temperature.gpu", "power": "power.draw"}
COMMAND = [str(LIFETIME), "nvidia-smi", f"--query-gpu={','.join(FIELDS.values())}", "--format=csv,noheader,nounits", "-l", str(EVERY)]
MIB = 1024 ** 2


def parse(line: str) -> dict | None:
    """Une ligne de nvidia-smi ; une valeur que la carte ne donne pas (« [N/A] ») vaut None."""
    values = [v.strip() for v in line.split(",")]
    if len(values) != len(FIELDS) or not values[0].isdigit():
        return None
    row = dict(zip(FIELDS, values, strict=True))
    for key in list(row)[2:]:
        try:
            row[key] = float(row[key])
        except ValueError:
            row[key] = None
    for key in ("memory_used", "memory_total"):
        row[key] = None if row[key] is None else row[key] * MIB
    return row


class GpuWatch:
    def __init__(self, backend, spec):
        self.backend, self.spec = backend, spec      # spec() : conteneur muni du GPU, sans montage
        self.samples: dict[str, tuple[float, dict]] = {}
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._not_before = 0.0

    def read(self) -> list[dict]:
        """Dernières mesures, une par carte ; démarre le conteneur de mesure s'il ne tourne pas."""
        with self._lock:
            if (self._thread is None or not self._thread.is_alive()) and time.monotonic() >= self._not_before:
                self._thread = threading.Thread(target=self._run, name="gpu-watch", daemon=True)
                self._thread.start()
        now = time.monotonic()
        return [row for at, row in list(self.samples.values()) if now - at < STALE]

    def _run(self) -> None:
        cid, seen = None, False
        try:
            self.backend.remove_labelled(LABEL)      # laissé par un lanceur précédent
            cid = self.backend.run(f"mam-gpu-watch-{uuid.uuid4().hex[:6]}", self.spec())
            for line in self.backend.stdout_lines(cid):
                row = parse(line)
                if row:
                    seen = True
                    self.samples[row["index"]] = (time.monotonic(), row)
        except Exception:
            log.warning("usage du GPU non mesuré : nouvel essai dans 5 min", exc_info=True, extra={"event": "gpu_watch_failed"})
        finally:
            if not seen:
                self._not_before = time.monotonic() + RETRY
            if cid:
                try:
                    self.backend.remove(cid)
                except Exception:
                    log.warning("conteneur de mesure du GPU non supprimé : repris au prochain démarrage", exc_info=True,
                                extra={"event": "gpu_watch_not_removed"})
