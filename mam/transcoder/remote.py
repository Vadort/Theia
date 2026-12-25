"""Exécution des jobs FFmpeg dans des conteneurs dédiés, via le service `ffmpeg-launcher`.

Le worker ne parle jamais à Docker : il prépare le dossier du job dans le volume de travail partagé
(`/work/<job>`), demande au lanceur d'exécuter FFmpeg sur ces fichiers, lit l'avancement en flux, puis
récupère le résultat. Même signature que `run_ffmpeg` : `(args, timeout, on_progress=None, duration=None)`.
"""
import json
import time
import logging
import os
import shutil
import threading
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from typing import TYPE_CHECKING

import urllib3

from mam.ffmpeg_slots import ABSOLUTE_MAX
from mam.transcoder.ffmpeg import FFmpegError, FFmpegTimeout

if TYPE_CHECKING:
    from mam.transcoder.nvenc import NvencStatus

log = logging.getLogger("mam.transcoder.remote")

LEFTOVER_SECONDS = 6 * 3600
_open: set[str] = set()                  # dossiers de job ouverts par ce service


def _last_write(path: str) -> float:
    """Écriture la plus récente dans un dossier de job (0 si illisible : déjà supprimé)."""
    last = 0.0
    for folder, _, names in os.walk(path):
        for name in ("", *names):
            try:
                last = max(last, os.lstat(os.path.join(folder, name)).st_mtime)
            except OSError:
                continue
    return last


def sweep_workspaces(work_root: str, older: float = LEFTOVER_SECONDS) -> int:
    """Supprime les dossiers de job laissés par un arrêt brutal (coupure de courant, service tué) : rien d'autre ne les
    effacerait. Seulement ceux nommés comme un job, que ce service n'utilise pas, et sans écriture depuis `older` secondes."""
    removed = 0
    try:
        names = os.listdir(work_root)
    except OSError:
        return 0
    for name in names:
        path = os.path.join(work_root, name)
        try:
            if str(uuid.UUID(name)) != name or name in _open or os.path.islink(path) or not os.path.isdir(path):
                continue
        except ValueError:
            continue
        last = _last_write(path)
        if last and time.time() - last > older and name not in _open:
            shutil.rmtree(path, ignore_errors=True)
            removed += not os.path.exists(path)
    if removed:
        log.info("dossiers de travail abandonnés supprimés : %d (service arrêté brutalement)", removed,
                 extra={"event": "work_leftovers_removed", "count": removed})
    return removed


def start_sweeper(work_root: str, every: float = 3600) -> None:
    """Au démarrage, puis toutes les heures."""
    def loop():
        while True:
            try:
                sweep_workspaces(work_root)
            except Exception:
                log.warning("nettoyage des dossiers de travail en échec", exc_info=True, extra={"event": "work_sweep_failed"})
            time.sleep(every)
    threading.Thread(target=loop, name="work-sweep", daemon=True).start()


class _UnixConnection(urllib3.connection.HTTPConnection):
    """Connexion HTTP sur un socket Unix (lanceur du même nœud)."""

    def __init__(self, socket_path: str, *args, **kwargs):
        super().__init__("localhost", *args, **kwargs)
        self.socket_path = socket_path

    def connect(self) -> None:
        import socket
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if isinstance(self.timeout, (int, float)):
            sock.settimeout(self.timeout)
        try:
            sock.connect(self.socket_path)
        except OSError as exc:
            sock.close()
            raise urllib3.exceptions.NewConnectionError(self, f"socket du lanceur {self.socket_path} : {exc}") from exc
        self.sock = sock


class _UnixPool(urllib3.HTTPConnectionPool):
    def __init__(self, socket_path: str, **kwargs):
        super().__init__("localhost", **kwargs)
        self.socket_path = socket_path

    def _new_conn(self):
        return _UnixConnection(self.socket_path, timeout=self.timeout.connect_timeout)


class UnixPoolManager:
    """Même interface que `PoolManager.request` pour les URL du lanceur, transportées par un socket Unix."""

    def __init__(self, socket_path: str, maxsize: int = ABSOLUTE_MAX):
        self.pool = _UnixPool(socket_path, maxsize=maxsize, retries=False)

    def request(self, method: str, url: str, **kwargs):
        path = "/" + url.split("://", 1)[-1].split("/", 1)[-1] if "/" in url.split("://", 1)[-1] else "/"
        return self.pool.request(method, path, **kwargs)


class LauncherError(Exception):
    """Lanceur injoignable ou réponse inattendue : erreur transitoire (la tâche sera retentée)."""


class LauncherBusy(LauncherError):
    """Lanceur plein (HTTP 429) : toutes ses places sont prises (grand conteneur de transcription compté plusieurs fois,
    proxys d'ingest en direct…). Attendre une place et réessayer, ce n'est pas un échec du traitement.
    `next_in_line` : premier de la file d'attente du lanceur, à relancer sans tarder."""

    def __init__(self, *args, next_in_line: bool = False):
        super().__init__(*args)
        self.next_in_line = next_in_line


class LauncherUnavailable(LauncherBusy):
    """Lanceur injoignable avant toute réponse (redémarrage, conteneur remplacé par Swarm, socket absent) : même
    conduite qu'un lanceur plein — attendre et réessayer sans consommer les tentatives du traitement. Constaté en test
    de charge : 8 jobs en échec pendant les quelques secondes du redémarrage du lanceur."""


_TURN = threading.local()
LIVE_PRIORITY = 4                                  # proxy d'un ingest en direct : la réception n'attend pas


class Turn:
    """Tour d'un traitement dans la file d'attente du lanceur (priorité, puis ordre d'arrivée), gardé d'un essai à l'autre :
    `with turn:` autour de chaque essai ; `delay(exc)` : attente avant le suivant."""

    def __init__(self, priority: int = 0, on_start: Callable[[], None] | None = None, first: bool = False):
        self.first = first                             # proxy, vignette, forme d'onde : avant les briques, à priorité égale
        self.on_start = on_start                       # place obtenue
        self.id, self.priority, self.since, self._backoff = str(uuid.uuid4()), int(priority or 0), time.monotonic(), 2.0

    def __enter__(self) -> "Turn":
        _TURN.current = self
        return self

    def __exit__(self, *exc) -> None:
        _TURN.current = None

    def fields(self) -> dict:
        return {"waiter": self.id, "priority": self.priority, "first": self.first, "waited_s": round(time.monotonic() - self.since, 3)}

    def delay(self, exc: LauncherBusy) -> float:
        if isinstance(exc, LauncherUnavailable):       # lanceur redémarré : essais de plus en plus espacés
            wait, self._backoff = self._backoff, min(self._backoff * 1.5, 15.0)
            return wait
        return 0.5 if exc.next_in_line else 2.0        # bien moins que WAITER_TTL du lanceur : le tour est conservé


def _turn_fields() -> dict:
    turn = getattr(_TURN, "current", None)
    return turn.fields() if turn else {}


def _turn_started() -> None:
    turn = getattr(_TURN, "current", None)
    if turn and turn.on_start:
        turn.on_start()


def _is_next(resp) -> bool:
    return (getattr(resp, "headers", None) or {}).get("X-Theia-Next") == "1"


class LauncherRunner:
    def __init__(self, url: str, token: str, work_root: str = "/work", http: urllib3.PoolManager | None = None):
        self.token = token
        self.work_root = work_root
        self._local = threading.local()
        if url.startswith("unix://"):
            # LAUNCHER_URL=unix:///run/mam-launcher/launcher.sock : lanceur du même nœud (Swarm à plusieurs nœuds
            # FFmpeg ; son socket est dans un volume local au nœud).
            self.url = "http://launcher"
            self.http = http or UnixPoolManager(url[len("unix://"):])
            return
        self.url = url.rstrip("/")
        # Une connexion par job FFmpeg simultané (24 au plus) : avec la taille par défaut (1), urllib3 jetait les
        # connexions en trop (« Connection pool is full ») à chaque job parallèle.
        self.http = http or urllib3.PoolManager(retries=False, maxsize=ABSOLUTE_MAX)

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}

    def nvenc_status(self, refresh: bool = False) -> "NvencStatus":
        """NVENC réellement utilisable dans un conteneur de job (vérifié par le lanceur, encodage d'essai)."""
        from mam.transcoder.nvenc import NvencStatus
        r = self.http.request("GET", f"{self.url}/nvenc{'?refresh=true' if refresh else ''}", headers=self._headers(), timeout=urllib3.Timeout(connect=5, read=180))
        if r.status != 200:
            raise LauncherError(f"lanceur : statut NVENC indisponible (HTTP {r.status})")
        data = json.loads(r.data)
        return NvencStatus(bool(data.get("available")), str(data.get("reason") or ""), time.time(), data.get("conclusive", True))

    def opencl_status(self, refresh: bool = False) -> "NvencStatus":
        """Analyse EBU R 103 sur GPU (OpenCL) réellement utilisable dans un conteneur de job (essai vérifié par le
        lanceur)."""
        from mam.transcoder.nvenc import NvencStatus
        r = self.http.request("GET", f"{self.url}/opencl{'?refresh=true' if refresh else ''}", headers=self._headers(), timeout=urllib3.Timeout(connect=5, read=180))
        if r.status != 200:
            raise LauncherError(f"lanceur : statut OpenCL indisponible (HTTP {r.status})")
        data = json.loads(r.data)
        return NvencStatus(bool(data.get("available")), str(data.get("reason") or ""), time.time(), data.get("conclusive", True))

    def cuda_status(self, refresh: bool = False) -> "NvencStatus":
        """Transcription Whisper sur GPU (CUDA) réellement utilisable dans un conteneur de job (essai du lanceur)."""
        from mam.transcoder.nvenc import NvencStatus
        r = self.http.request("GET", f"{self.url}/cuda{'?refresh=true' if refresh else ''}", headers=self._headers(), timeout=urllib3.Timeout(connect=5, read=240))
        if r.status != 200:
            raise LauncherError(f"lanceur : statut CUDA indisponible (HTTP {r.status})")
        data = json.loads(r.data)
        return NvencStatus(bool(data.get("available")), str(data.get("reason") or ""), time.time(), data.get("conclusive", True))

    def gpu_usage(self) -> list[dict]:
        """Usage des cartes du nœud (mam.launcher.gpu_watch) ; vide sans carte, ou avec un lanceur plus ancien."""
        r = self.http.request("GET", f"{self.url}/gpu", headers=self._headers(), timeout=urllib3.Timeout(connect=5, read=10))
        return json.loads(r.data).get("gpus") or [] if r.status == 200 else []

    def capacity(self) -> dict:
        r = self.http.request("GET", f"{self.url}/capacity", headers=self._headers(), timeout=urllib3.Timeout(connect=5, read=10))
        if r.status != 200:
            raise LauncherError(f"lanceur : capacité indisponible (HTTP {r.status})")
        return json.loads(r.data)

    @contextmanager
    def workspace(self):
        """Dossier du job dans le volume partagé ; supprimé à la fin, quoi qu'il arrive."""
        job_id = str(uuid.uuid4())
        path = os.path.join(self.work_root, job_id)
        _open.add(job_id)
        os.makedirs(path, mode=0o700)
        self._local.job_id = job_id
        try:
            yield path
        finally:
            self._local.job_id = None
            shutil.rmtree(path, ignore_errors=True)
            _open.discard(job_id)

    # Proxy en direct : l'enregistrement est monté en lecture seule sur /input dans le conteneur du job.
    input_root = "/input"

    def __call__(self, args: list[str], timeout: int, on_progress: Callable[[float], None] | None = None,
                 duration: float | None = None, input_dir: str | None = None, idle_timeout: int | None = None,
                 gpu: bool | str = False, size: str = "normal") -> None:
        """`gpu` : True (GPU NVIDIA vérifié par l'essai NVENC : encodage, décodage NVDEC, filtres CUDA) ou « opencl »
        (filtres OpenCL : vérifié par l'essai OpenCL). `size` « large » : grand conteneur (encodage CPU au-delà de la HD)."""
        job_id = getattr(self._local, "job_id", None)
        if not job_id:
            raise RuntimeError("LauncherRunner : appeler dans un bloc workspace()")
        payload = {"job_id": job_id, "args": args, "timeout_s": int(timeout), **_turn_fields()}
        if idle_timeout:
            payload["idle_timeout_s"] = int(idle_timeout)
        if size != "normal":
            payload["size"] = size
        if gpu:
            payload["gpu"] = True                  # conteneur muni du GPU NVIDIA (NVENC)
            if isinstance(gpu, str):
                payload["gpu_api"] = gpu
        if input_dir:
            payload["input_dir"] = input_dir
        body = json.dumps(payload).encode()
        try:
            resp = self.http.request("POST", f"{self.url}/jobs", body=body, headers=self._headers(),
                                     preload_content=False,
                                     # Délai entre deux lectures du flux (pas une durée totale) : le lanceur envoie
                                     # l'avancement en continu, et applique lui-même inactivité et plafond.
                                     timeout=urllib3.Timeout(connect=5, read=(idle_timeout or timeout) + 60))
        except urllib3.exceptions.HTTPError as exc:
            self._unreachable(job_id, exc)
        done = None
        try:
            if resp.status == 429:
                raise LauncherBusy(f"lanceur : {resp.data[:200].decode(errors='replace')}", next_in_line=_is_next(resp))
            if resp.status == 503:                 # verrou interne du lanceur indisponible : attendre, pas un échec
                raise LauncherUnavailable(f"lanceur : {resp.data[:200].decode(errors='replace')}")
            if resp.status != 200:
                raise LauncherError(f"lanceur : HTTP {resp.status} {resp.data[:200].decode(errors='replace')}")
            _turn_started()
            for raw in resp:
                event = json.loads(raw)
                if event.get("event") == "progress" and on_progress and duration:
                    try:
                        on_progress(min(event["out_time_us"] / 1_000_000 / duration, 1.0))
                    except Exception:
                        log.warning("avancement du job FFmpeg non enregistré (base injoignable) : le job continue", exc_info=True, extra={"event": "ffmpeg_progress_not_saved"})
                elif event.get("event") == "done":
                    done = event
        except (urllib3.exceptions.HTTPError, ValueError) as exc:
            self._stop(job_id)
            resp.close()                           # flux à moitié lu : connexion fermée, jamais réutilisée
            raise LauncherError(f"flux du lanceur interrompu : {exc}") from exc
        finally:
            resp.release_conn()
        if done is None:
            self._stop(job_id)
            raise LauncherError("flux du lanceur terminé sans résultat")
        if done.get("timed_out"):
            raise FFmpegTimeout(done.get("error") or f"ffmpeg a dépassé {timeout} s (conteneur arrêté)")
        if done.get("exit_code") != 0:
            raise FFmpegError(done.get("error") or f"ffmpeg code {done.get('exit_code')}")

    def run_tool(self, tool: str, args: list[str], timeout: int, output_dir: dict | None = None,
                 on_progress: Callable[[float], None] | None = None, duration: float | None = None,
                 idle_timeout: int | None = None, gpu: str | None = None) -> None:
        """Envoi PAD : exécute `tool` (ffmpeg, raw2bmx, mxf2raw) dans un conteneur dédié dont le seul montage en
        écriture, en plus du dossier du job, est le dossier temporaire de l'envoi sur le stockage de playout (/output)."""
        with self.workspace():
            job_id = self._local.job_id
            payload = {"job_id": job_id, "args": args, "timeout_s": int(timeout), "tool": tool}
            if idle_timeout:
                payload["idle_timeout_s"] = int(idle_timeout)
            if output_dir:
                payload["output_dir"] = output_dir
            if gpu:                                # conteneur muni du GPU NVIDIA (« opencl » : analyse R 103)
                payload["gpu"], payload["gpu_api"] = True, gpu
            self._post(job_id, payload, timeout, idle_timeout, on_progress, duration)

    def run_script(self, work: str, timeout: int, size: str = "normal", network: str = "none",
                   proxy_auth: str | None = None, gpu: bool = False) -> None:
        """Brique « Script » : `python3 -I -B <dossier du job>/wrapper.py` dans un conteneur jetable du lanceur (sans
        réseau, lecture seule, sans privilège, limites CPU, mémoire, processus). `work` : dossier du job ouvert par
        workspace() (le même vu du conteneur)."""
        job_id = getattr(self._local, "job_id", None)
        if not job_id or os.path.basename(work.rstrip("/")) != job_id:
            raise RuntimeError("run_script : appeler dans le bloc workspace() du job")
        payload = {"job_id": job_id, "args": ["-I", "-B", f"{self.work_root}/{job_id}/wrapper.py"], "timeout_s": int(timeout),
                   "tool": "python3", "size": size, "network": network}
        if proxy_auth:
            payload["proxy_auth"] = proxy_auth
        if gpu:                                    # transcription Whisper sur GPU (CUDA), grand conteneur
            payload["gpu"], payload["gpu_api"] = True, "cuda"
        self._post(job_id, payload, timeout, None, None, None)

    def _post(self, job_id: str, payload: dict, timeout: int, idle_timeout, on_progress, duration) -> None:
        body = json.dumps({**payload, **_turn_fields()}).encode()
        try:
            resp = self.http.request("POST", f"{self.url}/jobs", body=body, headers=self._headers(), preload_content=False,
                                     timeout=urllib3.Timeout(connect=5, read=(idle_timeout or timeout) + 60))
        except urllib3.exceptions.HTTPError as exc:
            self._unreachable(job_id, exc)
        done = None
        try:
            if resp.status == 429:
                # Réponse lue en entier avant de rendre la connexion au pool : sinon la requête suivante sur cette
                # connexion échoue (ResponseNotReady, constaté au test de charge avec un lanceur plein).
                resp.drain_conn()
                raise LauncherBusy("lanceur : capacité atteinte, nouvel essai", next_in_line=_is_next(resp))
            if resp.status == 503:
                resp.drain_conn()
                raise LauncherUnavailable("lanceur occupé (verrou interne), nouvel essai")
            if resp.status != 200:
                raise FFmpegError(f"lanceur : HTTP {resp.status} {resp.data[:300].decode(errors='replace')}")
            _turn_started()
            for raw in resp:
                event = json.loads(raw)
                if event.get("event") == "progress" and on_progress and duration:
                    try:
                        on_progress(min(event["out_time_us"] / 1_000_000 / duration, 1.0))
                    except Exception:
                        log.warning("avancement non enregistré (base injoignable) : le job continue", exc_info=True,
                                    extra={"event": "ffmpeg_progress_not_saved"})
                elif event.get("event") == "done":
                    done = event
        except (urllib3.exceptions.HTTPError, ValueError) as exc:
            self._stop(job_id)
            resp.close()                           # flux à moitié lu : connexion fermée, jamais réutilisée
            raise LauncherError(f"flux du lanceur interrompu : {exc}") from exc
        finally:
            resp.release_conn()
        if done is None:
            self._stop(job_id)
            raise LauncherError("flux du lanceur terminé sans résultat")
        if done.get("timed_out"):
            raise FFmpegTimeout(done.get("error") or f"délai de {timeout} s dépassé (conteneur arrêté)")
        if done.get("exit_code") != 0:
            raise FFmpegError(done.get("error") or f"code {done.get('exit_code')}")

    def _unreachable(self, job_id: str, exc: Exception):
        """Aucune réponse du lanceur. Refus de connexion ou socket absent : rien n'a démarré. Requête envoyée sans
        réponse (lanceur figé ou tué) : arrêt demandé au cas où le conteneur aurait démarré (le nettoyage périodique
        du lanceur suivant supprime de toute façon les orphelins)."""
        refused = isinstance(exc, (urllib3.exceptions.NewConnectionError, urllib3.exceptions.ConnectTimeoutError)) or \
            isinstance(getattr(exc, "reason", None), (urllib3.exceptions.NewConnectionError,
                                                      urllib3.exceptions.ConnectTimeoutError))
        if not refused:
            self._stop(job_id)
        raise LauncherUnavailable(f"lanceur injoignable : {exc}") from exc

    def stopper(self) -> Callable[[], None] | None:
        """Arrêt, depuis un autre fil, du conteneur que ce fil va lancer (job annulé) ; à prendre dans workspace()."""
        job_id = getattr(self._local, "job_id", None)
        return (lambda: self._stop(job_id)) if job_id else None

    def _stop(self, job_id: str) -> None:
        try:
            self.http.request("DELETE", f"{self.url}/jobs/{job_id}", headers=self._headers(), timeout=urllib3.Timeout(connect=5, read=10))
        except Exception:
            log.warning("conteneur du job FFmpeg non arrêté : le nettoyage périodique du lanceur le supprimera", exc_info=True, extra={"event": "ffmpeg_container_stop_failed"})
