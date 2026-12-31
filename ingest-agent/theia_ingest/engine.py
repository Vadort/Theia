"""Moteur : une file de copie et une file d'envoi, indépendantes. Une carte est libérée dès que ses copies sont vérifiées."""
import logging
import os
import re
import shutil
import threading
import time
import unicodedata
from datetime import date
from pathlib import Path

from theia_ingest import cards, copier
from theia_ingest.copier import Stopped
from theia_ingest.store import Store
from theia_ingest.theia import Theia, TheiaError, TheiaUnavailable

log = logging.getLogger(__name__)
BACKOFF = (5, 15, 30, 60, 120, 300)            # secondes entre deux essais quand Theia ne répond pas
MARGIN = 64 * 1024 * 1024                      # place gardée libre sur chaque disque
MAX_KEY, MAX_VALUE, MAX_ITEMS = 64, 2000, 50           # limites de Theia


class Refused(Exception):
    """Demande invalide : message à montrer à la personne."""


class Duplicate(Refused):
    """Carte déjà déchargée."""


def slug(name: str) -> str:
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")[:60] or "carte"


def _clean(metadata: object) -> dict[str, str]:
    if metadata is None:
        return {}
    if not isinstance(metadata, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in metadata.items()):
        raise Refused("métadonnées : des paires de textes sont attendues")
    items = {" ".join(k.split()): v.strip() for k, v in metadata.items() if k.strip() and v.strip()}
    if len(items) > MAX_ITEMS or any(len(k) > MAX_KEY or len(v) > MAX_VALUE for k, v in items.items()):
        raise Refused("métadonnées trop longues")
    return items


class Engine:
    def __init__(self, store: Store, destinations: list[Path], theia: Theia | None = None):
        self.store, self.destinations, self.theia = store, destinations, theia
        self._stop, self._cancelled = threading.Event(), set()
        self._copy_wake, self._upload_wake = threading.Event(), threading.Event()
        self._create = threading.Lock()
        self._threads: list[threading.Thread] = []
        self.live: dict[int, dict] = {}        # avancement du fichier en cours, par déchargement

    # --- Cycle de vie ------------------------------------------------------------------------

    def start(self) -> None:
        self.store.recover()
        for name, step, wake in (("copie", self.copy_next, self._copy_wake), ("envoi", self.upload_next, self._upload_wake)):
            thread = threading.Thread(target=self._loop, args=(step, wake), name=name)
            thread.start()
            self._threads.append(thread)

    def stop(self) -> None:
        self._stop.set()
        self._copy_wake.set()
        self._upload_wake.set()
        for thread in self._threads:
            thread.join()

    def _loop(self, step, wake: threading.Event) -> None:
        while not self._stop.is_set():
            wake.clear()
            try:
                busy = step()
            except Exception:                  # la boucle doit survivre à tout : sinon les cartes suivantes attendraient sans fin
                log.exception("erreur inattendue")
                busy = False
            if not busy:
                wake.wait(2)

    # --- Demandes ----------------------------------------------------------------------------

    def create(self, source: str, name: str, *, theia_folder: str | None = None, metadata: object = None, clips: object = (),
               force: bool = False) -> int:
        if not isinstance(name, str) or not name.strip() or len(name) > 120:
            raise Refused("donnez un nom au déchargement (120 caractères au plus)")
        if not isinstance(source, str) or not os.path.isabs(source):
            raise Refused("source : chemin absolu attendu")
        if theia_folder is not None and not isinstance(theia_folder, str):
            raise Refused("dossier Theia invalide")
        items, root = _clean(metadata), Path(source).resolve()
        for d in self.destinations:
            real = d.resolve()
            if real == root or root in real.parents or real in root.parents:
                raise Refused(f"la source et la destination se chevauchent : {d}")
        try:
            card = cards.scan(root)
        except cards.CardError as exc:
            raise Refused(str(exc)) from exc
        if not card.files:
            raise Refused("aucun fichier à copier")
        if card.skipped:
            log.warning("%d lien(s) ou fichier(s) spéciaux non copiés dans %s", len(card.skipped), root)
        chosen = self._choice(clips, {f.path for f in card.files if f.media})
        with self._create:
            before = self.store.one("SELECT id, name FROM jobs WHERE fingerprint = ? AND copy_state != 'cancelled' ORDER BY id DESC", card.fingerprint)
            if before and not force:
                raise Duplicate(f"contenu déjà déchargé : « {before['name']} » (n° {before['id']})")
            stem = f"{date.today():%Y-%m-%d}_{slug(name)}"
            folder, n = stem, 1
            while self.store.one("SELECT 1 FROM jobs WHERE folder = ?", folder) or any((d / folder).exists() for d in self.destinations):
                n += 1
                folder = f"{stem}_{n}"
            job = self.store.add(name=name.strip(), source=str(root), kind=card.kind, folder=folder, targets=[str(d) for d in self.destinations],
                                 fingerprint=card.fingerprint, theia_folder=theia_folder or None, metadata=items,
                                 chosen=chosen, files=card.files)
        self._copy_wake.set()
        return job

    def _choice(self, clips: object, sendable: set[str]) -> set[str]:
        """Clips à envoyer : rien par défaut, « all » pour tous (ligne de commande)."""
        if clips == "all":
            clips = sorted(sendable)
        if not isinstance(clips, (list, tuple)) or not all(isinstance(c, str) for c in clips):
            raise Refused("clips : liste de fichiers attendue")
        if unknown := set(clips) - sendable:
            raise Refused(f"clip introuvable ou qui n'est pas un média : {min(unknown)}")
        if clips and self.theia is None:
            raise Refused("aucun serveur Theia configuré")
        return set(clips)

    def send(self, job_id: int, clips: object) -> None:
        """Clips choisis après coup : envoyés depuis les copies, sans la carte."""
        job = self._known(job_id)
        chosen = self._choice(clips, {f["path"] for f in self.store.files(job_id) if f["media"]})
        if not chosen:
            raise Refused("choisissez au moins un clip")
        if job["copy_state"] in ("failed", "cancelled"):
            raise Refused("terminez d'abord la copie (Reprendre)")
        self._cancelled.discard(job_id)
        for path in chosen:
            self.store.run("UPDATE files SET chosen = 1 WHERE job = ? AND path = ?", job_id, path)
        self.store.run("UPDATE jobs SET upload_state = 'pending', error = NULL, attempts = 0, next_try = 0 WHERE id = ? AND upload_state != 'running'", job_id)
        self._upload_wake.set()

    def copy_root(self, job_id: int) -> Path:
        """Une copie encore présente, pour visionner."""
        job = self._known(job_id)
        for target in job["targets"]:
            if (Path(target) / job["folder"]).is_dir():
                return Path(target) / job["folder"]
        raise Refused("aucune copie n'est accessible : rebranchez un disque")

    def retry(self, job_id: int) -> None:
        job = self._known(job_id)
        if job["copy_state"] in ("failed", "cancelled"):
            self._cancelled.discard(job_id)
            upload = "pending" if job["upload_state"] in ("cancelled", "failed") else job["upload_state"]
            self.store.update("jobs", job_id, copy_state="queued", upload_state=upload, error=None)
            self._copy_wake.set()
        elif job["upload_state"] in ("failed", "cancelled", "waiting"):
            if self.theia is None:
                raise Refused("aucun serveur Theia configuré")
            self._cancelled.discard(job_id)
            self.store.run("UPDATE files SET error = NULL WHERE job = ?", job_id)
            self.store.update("jobs", job_id, upload_state="pending", error=None, attempts=0, next_try=0)
            self._upload_wake.set()
        else:
            raise Refused("rien à reprendre")

    def cancel(self, job_id: int) -> None:
        """Arrête la copie et l'envoi. Les fichiers déjà copiés et vérifiés restent en place."""
        job = self._known(job_id)
        copying = job["copy_state"] in ("queued", "running")
        if not copying and job["upload_state"] not in ("pending", "running", "waiting"):
            raise Refused("rien à annuler")
        self._cancelled.add(job_id)            # lu par la copie ou l'envoi en cours
        self.store.run("UPDATE jobs SET copy_state = 'cancelled' WHERE id = ? AND copy_state = 'queued'", job_id)
        self.store.run("UPDATE jobs SET upload_state = 'cancelled' WHERE id = ? AND upload_state IN ('pending', 'waiting')", job_id)

    def _known(self, job_id: int) -> dict:
        job = self.store.job(job_id)
        if job is None:
            raise Refused("déchargement inconnu")
        return job

    def _stopper(self, job_id: int):
        return lambda: self._stop.is_set() or job_id in self._cancelled

    # --- Copie -------------------------------------------------------------------------------

    def copy_next(self) -> bool:
        row = self.store.one("SELECT id FROM jobs WHERE copy_state = 'queued' ORDER BY id")
        if row is None or not self.store.run("UPDATE jobs SET copy_state = 'running', error = NULL WHERE id = ? AND copy_state = 'queued'", row["id"]):
            return False
        job = self.store.job(row["id"])
        try:
            self._copy(job)
        except Stopped:
            cancelled = job["id"] in self._cancelled
            self.store.update("jobs", job["id"], copy_state="cancelled" if cancelled else "queued")
        except Exception as exc:
            if not isinstance(exc, (copier.CopyError, OSError)):
                log.exception("copie du déchargement %d", job["id"])
            error = str(exc) or type(exc).__name__
            if isinstance(exc, OSError) and not os.path.isdir(job["source"]):
                error = f"la carte n'est plus là ({job['source']}) : remettez-la, puis cliquez sur Reprendre"
            self.store.update("jobs", job["id"], copy_state="failed", error=error)
        else:
            self.store.update("jobs", job["id"], copy_state="done", copied_at=time.time())
            self._upload_wake.set()
        finally:
            self.live.pop(job["id"], None)
        return True

    def _copy(self, job: dict) -> None:
        source, stop, files = Path(job["source"]), self._stopper(job["id"]), self.store.files(job["id"])
        roots = [Path(t) for t in job["targets"]]
        left = sum(f["size"] for f in files if not f["sha256"])
        for root in roots:
            # Un disque débranché laisse souvent un point de montage vide : ne pas créer le dossier, ce serait écrire ailleurs.
            if not root.is_dir():
                raise copier.CopyError(f"destination absente : {root}")
            if shutil.disk_usage(root).free < left + MARGIN:
                raise copier.CopyError(f"place insuffisante sur {root}")
        for f in files:
            if stop():
                raise Stopped
            if f["sha256"]:
                continue
            live = self.live[job["id"]] = {"file": f["path"], "phase": "copy", "bytes": 0, "size": f["size"], "total": f["size"] * (1 + len(roots))}

            def progress(phase: str, n: int, live=live) -> None:
                live["phase"] = phase
                live["bytes"] += n
            sha = copier.copy_verified(source.joinpath(*f["path"].split("/")), [r.joinpath(job["folder"], *f["path"].split("/")) for r in roots],
                                       f["size"], f["mtime_ns"], stop, progress)
            self.store.update("files", f["id"], sha256=sha)
        text = copier.manifest(job["folder"], [(f["sha256"], f["path"]) for f in self.store.files(job["id"])])
        for root in roots:
            with open(root / f"{job['folder']}.sha256", "w", encoding="utf-8", newline="\n") as out:
                out.write(text)
                out.flush()
                os.fsync(out.fileno())

    # --- Envoi à Theia -----------------------------------------------------------------------

    def upload_next(self) -> bool:
        if self.theia is None:
            return False
        row = self.store.one("SELECT id FROM jobs WHERE copy_state = 'done' AND (upload_state = 'pending' OR upload_state = 'waiting' AND next_try <= ?) "
                             "ORDER BY id", time.time())
        if row is None or not self.store.run("UPDATE jobs SET upload_state = 'running' WHERE id = ? AND upload_state IN ('pending', 'waiting')", row["id"]):
            return False
        job = self.store.job(row["id"])
        stop = self._stopper(job["id"])
        try:
            problems = self._upload(job, stop)
        except Stopped:
            if job["id"] in self._cancelled:
                self._abandon(job["id"])
                self.store.update("jobs", job["id"], upload_state="cancelled")
            else:
                self.store.update("jobs", job["id"], upload_state="pending")
        except TheiaUnavailable as exc:
            wait = BACKOFF[min(job["attempts"], len(BACKOFF) - 1)]
            state = "cancelled" if job["id"] in self._cancelled else "waiting"
            self.store.update("jobs", job["id"], upload_state=state, error=str(exc), attempts=job["attempts"] + 1, next_try=time.time() + wait)
        except Exception as exc:
            if not isinstance(exc, (TheiaError, OSError)):
                log.exception("envoi du déchargement %d", job["id"])
            self.store.update("jobs", job["id"], upload_state="failed", error=str(exc) or type(exc).__name__)
        else:
            # Des clips ont pu être ajoutés pendant l'envoi : ils partent au passage suivant.
            more = self.store.one("SELECT 1 FROM files WHERE job = ? AND chosen AND asset_id IS NULL AND error IS NULL", job["id"])
            state = "pending" if more else "failed" if problems else "done"
            self.store.update("jobs", job["id"], upload_state=state, error=f"{problems} média(s) à revoir" if problems else None)
        return True

    def _upload(self, job: dict, stop) -> int:
        problems = 0
        for f in self.store.files(job["id"]):
            if not f["chosen"]:
                continue
            if stop():
                raise Stopped
            try:
                if not f["asset_id"]:
                    self._send(job, f, stop)
                if job["metadata"] and not f["described"]:
                    try:
                        self.theia.describe(f["asset_id"], job["metadata"])
                    except TheiaUnavailable:
                        raise
                    except TheiaError as exc:
                        raise TheiaError(f"média envoyé, mais sa fiche n'a pas pu être remplie. {exc}", exc.status) from exc
                    self.store.update("files", f["id"], described=1)
                self.store.update("files", f["id"], error=None)
            except TheiaUnavailable:
                raise
            except (TheiaError, copier.CopyError, OSError) as exc:
                if getattr(exc, "status", 0) == 401:   # tous les fichiers suivants seraient refusés aussi
                    raise TheiaError("connexion à Theia coupée ou expirée : reconnectez-vous dans Réglages, puis cliquez sur Reprendre", 401) from exc
                problems += 1
                self.store.update("files", f["id"], error=str(exc))
        return problems

    def _send(self, job: dict, f: dict, stop) -> None:
        path = self._local(job, f)
        state = None
        if f["upload_id"]:                     # envoi coupé : reprendre au premier morceau manquant
            try:
                state = self.theia.state(f["upload_id"])
            except TheiaUnavailable:
                raise
            except TheiaError as exc:
                if exc.status != 404:
                    raise
                try:                           # 404 : terminé (la réponse s'est perdue) ou expiré
                    return self._sent(f, self.theia.complete(f["upload_id"]))
                except TheiaUnavailable:
                    raise
                except TheiaError as gone:
                    if gone.status != 404:
                        raise
        if state is None:
            name = path.name
            title = f"{job['name']} - {path.stem}"[:255]
            try:
                state = self.theia.start(title, name, f["size"], job["theia_folder"] or self.theia.ingest_folder())
            except TheiaError as exc:
                if exc.status != 404 or job["theia_folder"]:
                    raise
                # INGEST supprimé entre-temps : redemandé une fois, pas davantage.
                state = self.theia.start(title, name, f["size"], self.theia.ingest_folder(refresh=True))
            f["upload_id"] = state["id"]
            self.store.update("files", f["id"], upload_id=state["id"], sent=0)
        done, size = set(state["done"]), state["part_size"]

        def length(number: int) -> int:
            return min(size, f["size"] - (number - 1) * size)
        sent = sum(length(n) for n in done)
        with open(path, "rb") as src:
            for number in range(1, state["parts"] + 1):
                if number in done:
                    continue
                if stop():
                    raise Stopped
                src.seek((number - 1) * size)
                data = src.read(length(number))
                if len(data) != length(number):
                    raise copier.CopyError(f"copie locale tronquée : {path}")
                self.theia.part(f["upload_id"], number, data)
                sent += len(data)
                self.store.update("files", f["id"], sent=sent)
                self.store.update("jobs", job["id"], attempts=0, error=None)
        self._sent(f, self.theia.complete(f["upload_id"]))

    def _sent(self, f: dict, asset: dict) -> None:
        f["asset_id"] = asset["id"]
        self.store.update("files", f["id"], asset_id=asset["id"], asset_code=asset["code"], sent=f["size"])

    @staticmethod
    def _local(job: dict, f: dict) -> Path:
        """Première copie encore présente : l'envoi ne lit jamais la carte."""
        for target in job["targets"]:
            path = Path(target).joinpath(job["folder"], *f["path"].split("/"))
            if path.is_file() and path.stat().st_size == f["size"]:
                return path
        raise FileNotFoundError(f"copie introuvable sur les disques : {f['path']}")

    def _abandon(self, job_id: int) -> None:
        for f in self.store.all("SELECT id, upload_id FROM files WHERE job = ? AND upload_id IS NOT NULL AND asset_id IS NULL", job_id):
            try:
                self.theia.cancel(f["upload_id"])
            except TheiaError:
                pass                           # Theia efface lui-même les envois abandonnés au bout de 24 h
            self.store.update("files", f["id"], upload_id=None, sent=0)
