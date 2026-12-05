"""Robinet d'enregistrement d'un flux MPEG-TS (REC / STOP des sources SRT).

L'écouteur FFmpeg reçoit le flux en continu (copie sans réencodage) et l'écrit sur un tube ; ce robinet n'écrit dans
un fichier que pendant un enregistrement. Le flux est découpé sur une frontière de paquet MPEG-TS (188 octets) :

- au démarrage, l'écriture commence sur le prochain paquet PAT (table des programmes, répétée plusieurs fois par
  seconde par les encodeurs) pour que le fichier soit lisible dès son début ; sans PAT dans `PAT_WAIT_SECONDS`,
  elle commence sur la prochaine frontière de paquet (le lecteur se resynchronise de lui-même) ;
- à l'arrêt, le fichier se termine sur une frontière de paquet (jamais un paquet coupé).

Le flux sortant de FFmpeg est aligné sur 188 octets dès son premier octet (multiplexeur MPEG-TS) : la position dans
le paquet se déduit du nombre d'octets reçus. Aucune donnée n'est gardée en mémoire hors enregistrement.
"""
import os
import threading
import time

TS_PACKET = 188
TS_SYNC = 0x47
PAT_WAIT_SECONDS = 2.0


def is_pat(packet: bytes | memoryview) -> bool:
    """Paquet PAT (PID 0) qui commence une section (payload_unit_start_indicator)."""
    return (len(packet) >= 4 and packet[0] == TS_SYNC and (packet[1] & 0x40) != 0
            and ((packet[1] & 0x1F) << 8 | packet[2]) == 0)


class RecordingGate:
    """Écrit les octets reçus dans le fichier de l'enregistrement en cours. Fil de lecture : `feed` ; fil de
    contrôle : `start`, `stop`, `stats`. Sûr entre ces deux fils."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._lock = threading.Lock()
        self._offset = 0                 # octets reçus depuis le début de la connexion (alignement des paquets)
        self._fh = None
        self._waiting_since: float | None = None   # REC demandé, en attente d'un PAT
        self._bytes = 0
        self._started_at: float | None = None
        self.received = 0                # octets reçus depuis la connexion (signal présent, enregistré ou non)
        self.last_data_at: float | None = None

    @property
    def recording(self) -> bool:
        return self._fh is not None

    def start(self, path: str) -> None:
        """Ouvre le fichier ; l'écriture commence au prochain PAT (ou à la prochaine frontière de paquet)."""
        with self._lock:
            if self._fh is not None:
                raise RuntimeError("enregistrement déjà en cours")
            self._fh = open(path, "wb")
            self._waiting_since = self.clock()
            self._bytes, self._started_at = 0, None

    def stop(self) -> tuple[int, float | None]:
        """Ferme le fichier. Retour : (octets écrits, durée en secondes depuis le premier octet écrit)."""
        with self._lock:
            fh, self._fh = self._fh, None
            extra = self._bytes % TS_PACKET            # paquet coupé par l'arrêt : retiré (fin sur une frontière)
            size, duration = self._bytes - extra, self._duration()
            self._waiting_since, self._started_at = None, None
        if fh is not None:
            fh.flush()
            if extra:
                fh.truncate(size)
            os.fsync(fh.fileno())
            fh.close()
        return size, duration

    def stats(self) -> tuple[int, float | None]:
        with self._lock:
            return self._bytes, self._duration()

    def _duration(self) -> float | None:
        return None if self._started_at is None else max(0.0, self.clock() - self._started_at)

    def feed(self, data: bytes) -> None:
        now = self.clock()
        with self._lock:
            offset = self._offset
            self._offset += len(data)
            self.received += len(data)
            self.last_data_at = now
            if self._fh is None or not data:
                return
            first = (-offset) % TS_PACKET            # début du premier paquet complet de ce bloc
            if self._started_at is None:              # REC demandé : chercher le point d'entrée
                start = None
                for i in range(first, len(data) - 3, TS_PACKET):
                    if is_pat(memoryview(data)[i:i + 4]):
                        start = i
                        break
                if start is None and now - self._waiting_since >= PAT_WAIT_SECONDS and first < len(data):
                    start = first                     # pas de PAT : frontière de paquet
                if start is None:
                    return
                self._started_at = now
                data = data[start:]
            self._fh.write(data)
            self._fh.flush()                          # fichier suivi en direct (proxy en cours de création)
            self._bytes += len(data)
