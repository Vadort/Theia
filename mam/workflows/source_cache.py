"""Sources des travaux média gardées sur le nœud, d'une brique à l'autre.

Chaque brique recopiait la même source depuis le stockage objet (plusieurs minutes par heure de vidéo broadcast). La
première copie est gardée dans le volume de travail, puis donnée aux briques suivantes par un lien physique dans le
dossier de leur job : ni transfert, ni place en plus. Le conteneur du job ne voit que ce lien, jamais les autres sources.

- Clé : fichier et version (ETag) ; un fichier remplacé dans le stockage est donc relu.
- Un fichier produit par une brique est gardé de la même façon après son envoi ; vignettes, proxys et pivots partagent
  aussi ces copies.
- Lecture seule (0444). Les briques qui peuvent modifier leur copie (Script) ne passent pas par ici.
- Mesures de sonie (EBU R 128) gardées en mémoire avec la même clé : relevées une fois, pendant le proxy ou par la première
  brique qui en a besoin, puis reprises par les suivantes. Perdues au redémarrage : elles sont alors refaites.
- Bornée : taille totale, espace libre gardé, fichiers inutilisés supprimés ; tout est effacé au démarrage.
"""
import hashlib
import logging
import os
import shutil
import threading
import time
import uuid
from collections.abc import Callable

log = logging.getLogger("mam.workflows.source_cache")

DIRNAME = ".sources"
IDLE_SECONDS = 900
MIN_BYTES = 1024 ** 2                    # plus petit : le transfert ne coûte rien
MIN_FREE_BYTES = 10 * 1024 ** 3
MAX_MEASURES = 5000


def loudness_name(info: dict, name: str) -> str:
    """Nom de la mesure dans la mémoire. Première piste stéréo à 48 kHz : la mesure de cette piste et celle du mixage
    principal sont le même calcul (« stereo »). Sinon elles diffèrent et gardent chacune leur nom."""
    first = next((s for s in info.get("streams") or [] if s.get("codec_type") == "audio"), {})
    return "stereo" if str(first.get("channels")) == "2" and str(first.get("sample_rate")) == "48000" else name


class SourceCache:
    def __init__(self, work_root: str, max_bytes: int, idle_seconds: float = IDLE_SECONDS, min_bytes: int = MIN_BYTES,
                 min_free_bytes: int = MIN_FREE_BYTES, free_bytes: Callable[[str], int] | None = None):
        self.root = os.path.join(work_root, DIRNAME)
        self.max_bytes, self.idle_seconds, self.min_bytes, self.min_free = max_bytes, idle_seconds, min_bytes, min_free_bytes
        self.free_bytes = free_bytes or (lambda path: shutil.disk_usage(path).free)
        self._lock = threading.Lock()
        self._measures: dict[tuple, dict] = {}   # (fichier, version, mesure) → sonie ; la plus ancienne sort la première
        self._keys: dict[str, list] = {}         # fichier → [verrou, demandeurs] : un seul transfert à la fois par source
        shutil.rmtree(self.root, ignore_errors=True)
        os.makedirs(self.root, mode=0o700, exist_ok=True)

    def fetch(self, key: str, version: str, size: int, dst: str, download: Callable, beat: Callable = lambda: None) -> bool:
        """Écrit la source dans `dst` ; `download(fichier ouvert)` seulement si elle n'est pas déjà là. Renvoie True si le
        transfert a été évité."""
        path = os.path.join(self.root, hashlib.sha256(f"{key}\n{version}".encode()).hexdigest())
        with self._lock:
            entry = self._keys.setdefault(path, [threading.Lock(), 0])
            entry[1] += 1
        try:
            while not entry[0].acquire(timeout=5):
                beat()                                   # une autre brique la copie : ce travail n'est pas figé
            try:
                if self._give(path, dst):
                    return True
                if size < self.min_bytes or not self._make_room(size):
                    with open(dst, "wb") as f:
                        download(f)
                    return False
                part = f"{path}.{uuid.uuid4().hex}.part"
                try:
                    with open(part, "wb") as f:
                        download(f)
                    if os.path.getsize(part) == size:
                        os.chmod(part, 0o444)
                        os.replace(part, path)
                        if self._give(path, dst):
                            return False
                    else:                                # remplacée pendant le transfert : servie, pas gardée
                        os.replace(part, dst)
                        return False
                finally:
                    if os.path.exists(part):
                        os.remove(part)
                with open(dst, "wb") as f:               # lien impossible et source retirée entre-temps
                    download(f)
                return False
            finally:
                entry[0].release()
        finally:
            with self._lock:
                entry[1] -= 1
                if not entry[1]:
                    self._keys.pop(path, None)

    def measure(self, key: str, version: str, name: str) -> dict | None:
        with self._lock:
            found = self._measures.get((key, version, name))
            return dict(found) if found else None

    def remember(self, key: str, version: str, name: str, r128: dict) -> None:
        if not version or r128.get("integrated") is None:        # version inconnue ou mesure incomplète : à refaire
            return
        with self._lock:
            self._measures[(key, version, name)] = dict(r128)
            while len(self._measures) > MAX_MEASURES:
                self._measures.pop(next(iter(self._measures)))

    def keep(self, key: str, version: str, size: int, src: str) -> bool:
        """Garde un fichier qui vient d'être produit et envoyé au stockage : la brique suivante le reprend sans transfert.
        `src` passe en lecture seule. Au mieux : tout échec laisse simplement la brique suivante le télécharger."""
        path = os.path.join(self.root, hashlib.sha256(f"{key}\n{version}".encode()).hexdigest())
        try:
            if size < self.min_bytes or os.path.getsize(src) != size or not self._make_room(0, size):
                return False
            os.chmod(src, 0o444)
            os.utime(src)
            os.link(src, path)
            return True
        except OSError as exc:
            log.info("fichier produit non gardé pour la brique suivante", extra={"error": str(exc)[:200]})
            return False

    def release(self, free: int) -> int:
        """Supprime les sources les plus anciennes jusqu'à `free` octets libres : le cache ne doit jamais empêcher un
        traitement. Renvoie la place libre."""
        with self._lock:
            for _, _, path in self._files():
                if self.free_bytes(self.root) >= free:
                    break
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
            return self.free_bytes(self.root)

    @staticmethod
    def _give(path: str, dst: str) -> bool:
        try:
            os.utime(path)
            os.link(path, dst)
            return True
        except FileNotFoundError:
            return False
        except OSError:                                  # volume sans liens physiques : copie locale
            shutil.copyfile(path, dst)
            return True

    def _files(self) -> list[tuple[float, int, str]]:
        out = []
        for name in os.listdir(self.root):
            if name.endswith(".part"):
                continue
            path = os.path.join(self.root, name)
            try:
                st = os.stat(path)
            except FileNotFoundError:
                continue
            out.append((st.st_mtime, st.st_size, path))
        return sorted(out)

    def purge(self, need: int = 0) -> int:
        """Supprime les sources inutilisées, puis les plus anciennes tant que `need` octets ne tiennent pas. Un job qui
        lit encore un fichier supprimé garde son lien : rien n'est interrompu. Renvoie la taille restante."""
        now = time.time()
        with self._lock:
            files = self._files()
            total = sum(size for _, size, _ in files)
            for used, size, path in files:
                if now - used < self.idle_seconds and total + need <= self.max_bytes:
                    break
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
                total -= size
            return total

    def _make_room(self, size: int, present: int = 0) -> bool:
        """`present` : octets déjà sur le disque (fichier produit, gardé par un lien)."""
        if size + present > self.max_bytes:
            return False
        self.purge(size + present)
        return self.free_bytes(self.root) - size >= self.min_free
