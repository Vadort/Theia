"""Robinet d'enregistrement d'un flux MPEG-TS (REC / STOP des sources SRT).

L'écouteur FFmpeg reçoit le flux en continu (copie sans réencodage) et l'écrit sur un tube ; ce robinet n'écrit dans
un fichier que pendant un enregistrement. Le flux est découpé sur une frontière de paquet MPEG-TS (188 octets) :

- au démarrage, l'écriture commence sur le prochain paquet PAT (table des programmes, répétée plusieurs fois par
  seconde par les encodeurs) pour que le fichier soit lisible dès son début ; sans PAT dans `PAT_WAIT_SECONDS`,
  elle commence sur la prochaine frontière de paquet (le lecteur se resynchronise de lui-même) ;
- à l'arrêt, le fichier se termine sur une frontière de paquet (jamais un paquet coupé).

Le flux sortant de FFmpeg est aligné sur 188 octets dès son premier octet (multiplexeur MPEG-TS) : la position dans
le paquet se déduit du nombre d'octets reçus.

Le contrôle ne regarde REC que toutes les demi-secondes. À la connexion d'un émetteur et à la fin d'un fichier, ce qui arrive
est donc gardé en mémoire (au plus HOLD_SECONDS et HOLD_BYTES) : si REC est déjà armé, l'enregistrement commence par là et
rien ne manque ; sinon `release` l'oublie. Rien d'autre n'est gardé hors enregistrement.
"""
import os
import threading
import time

TS_PACKET = 188
TS_SYNC = 0x47
PAT_WAIT_SECONDS = 2.0
HOLD_SECONDS = 5.0
HOLD_BYTES = 32 * 1024 ** 2             # 5 s à 50 Mbit/s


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
        self._written_at = 0.0
        self._tail = b""                 # derniers octets écrits (paquet coupé par l'arrêt : repris par le fichier suivant)
        self._hold: bytearray | None = bytearray()   # reçu depuis la connexion ou la fin du dernier fichier ; None : rien gardé
        self._hold_since: float | None = None

    @property
    def recording(self) -> bool:
        return self._fh is not None

    def release(self) -> None:
        """REC non armé : ce qui était gardé est oublié."""
        with self._lock:
            self._hold = None

    def start(self, path: str) -> None:
        """Ouvre le fichier ; l'écriture commence par ce qui a été gardé, sinon au prochain PAT (ou à la prochaine frontière
        de paquet)."""
        with self._lock:
            if self._fh is not None:
                raise RuntimeError("enregistrement déjà en cours")
            self._fh = open(path, "wb")
            self._waiting_since = self.clock()
            self._bytes, self._started_at = 0, None
            held, self._hold = self._hold, None
            if held:
                self._write(bytes(held), self._offset - len(held), self._hold_since)

    def stop(self) -> tuple[int, float | None]:
        """Ferme le fichier. Retour : (octets écrits, secondes entre le premier et le dernier octet reçus : l'attente
        d'un émetteur resté connecté sans rien envoyer ne compte pas)."""
        with self._lock:
            fh, self._fh = self._fh, None
            extra = self._bytes % TS_PACKET            # paquet coupé par l'arrêt : retiré (fin sur une frontière)
            size = self._bytes - extra
            duration = None if self._started_at is None else max(0.0, self._written_at - self._started_at)
            self._waiting_since, self._started_at = None, None
            self._hold, self._hold_since = bytearray(self._tail[-extra:] if extra else b""), self.clock()
            self._tail = b""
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
            if not data:
                return
            if self._fh is not None:
                self._write(data, offset, now)
            elif self._hold is not None:
                if not self._hold and self._hold_since is None:
                    self._hold_since = now
                if len(self._hold) + len(data) > HOLD_BYTES or now - self._hold_since > HOLD_SECONDS:
                    self._hold = None                 # le contrôle n'a rien demandé à temps : jamais plus en mémoire
                else:
                    self._hold += data

    def _write(self, data: bytes, offset: int, now: float) -> None:
        """Écrit un bloc reçu à la position `offset`. Appelé sous verrou, fichier ouvert."""
        first = (-offset) % TS_PACKET                # début du premier paquet complet de ce bloc
        if self._started_at is None:                  # REC demandé : chercher le point d'entrée
            start = None
            for i in range(first, len(data) - 3, TS_PACKET):
                if is_pat(memoryview(data)[i:i + 4]):
                    start = i
                    break
            if start is None and now - self._waiting_since >= PAT_WAIT_SECONDS and first < len(data):
                start = first                         # pas de PAT : frontière de paquet
            if start is None:
                return
            self._started_at = now
            data = data[start:]
        self._fh.write(data)
        self._fh.flush()                              # fichier suivi en direct (proxy en cours de création)
        self._bytes += len(data)
        self._written_at = now
        self._tail = (self._tail + data)[-TS_PACKET:] if len(data) < TS_PACKET else data[-TS_PACKET:]
