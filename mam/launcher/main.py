"""Service de lancement des conteneurs FFmpeg (`ffmpeg-launcher`).

C'est le **seul** composant qui accède au socket Docker. Il n'expose qu'une API étroite — « exécuter ce job
FFmpeg » — et construit lui-même la spécification du conteneur ; l'appelant ne choisit ni l'image, ni les
montages, ni les privilèges. Un worker compromis ne peut donc que lancer FFmpeg, dans ces conditions :

- image fixe (`FFMPEG_JOB_IMAGE`), point d'entrée `ffmpeg` ;
- aucun réseau, système de fichiers en lecture seule (sauf `/tmp` en mémoire), utilisateur non root,
  toutes les capacités Linux retirées, `no-new-privileges` ;
- un seul montage en écriture : le sous-dossier du job dans le volume de travail (`/work/<job>`) ; pour un
  proxy en direct, en plus, le dossier d'un enregistrement d'ingest en **lecture seule** (`/input`,
  `input_dir` = identifiant de l'enregistrement, sous-dossier du volume d'ingest) ; rien d'autre ;
- limites CPU, mémoire, nombre de processus et durée ;
- au plus `effective_limit` conteneurs à la fois (jamais plus de 12), en plus de la limite globale Redis ;
- conteneur **toujours supprimé** à la fin (succès, échec, délai dépassé, appelant déconnecté) ; au
  démarrage et périodiquement, les conteneurs orphelins (étiquette `mam.ffmpeg-job`) sont supprimés.

API (jeton `LAUNCHER_TOKEN` exigé, sauf /health) :
- `GET /capacity` : limite effective et ressources du serveur ;
- `POST /jobs` `{job_id, args, timeout_s, idle_timeout_s?, input_dir?}` : exécute le job ; réponse NDJSON en flux :
  `started`, puis `progress` (`out_time_us`), puis `done` (`exit_code`, `timed_out`, `timeout_reason`, `error`) ;
  `timeout_s` est le plafond de sécurité ; avec `idle_timeout_s` (jobs longs : proxy, pivot), le conteneur n'est
  arrêté que si FFmpeg ne progresse plus pendant ce délai — jamais tant qu'il avance ;
- envoi PAD « Send to » : `tool` (`ffmpeg`, ou les outils MXF de l'EBU `raw2bmx` / `mxf2raw`, liste fermée) et
  `output_dir` `{storage_id, path}` : le **seul** dossier temporaire d'un envoi sur un stockage de playout
  (dernier élément `.theia-send-<identifiant>`, créé au préalable par le worker) est monté en écriture sur `/output`.
  Le chemin hôte des stockages est lu sur le propre montage `/storages` du lanceur (jamais fourni par l'appelant) ;
- `DELETE /jobs/{job_id}` : arrête et supprime le conteneur d'un job ;
- `GET /nvenc` : NVENC réellement utilisable dans un conteneur de job (conteneur d'essai muni du GPU NVIDIA, encodage
  de quelques images ; résultat mis en cache FFMPEG_NVENC_CHECK_SECONDS). Un job `{"gpu": true}` reçoit le GPU
  (`device_requests` NVIDIA, capacités video/compute/utility) ; sans GPU disponible, il est refusé (409) ;
- `GET /opencl` : analyse EBU R 103 sur GPU (OpenCL, contrôle PAD « Send to ») réellement utilisable : conteneur
  d'essai muni du GPU qui exécute le noyau mam/pad_r103.cl sur une image connue et vérifie le résultat (cache
  FFMPEG_OPENCL_CHECK_SECONDS). Un job `{"gpu": true, "gpu_api": "opencl"}` n'est lancé que si cet essai a réussi.
- `GET /cuda` : transcription Whisper sur GPU (CUDA) réellement utilisable : conteneur d'essai muni du GPU qui charge
  le modèle base sur le GPU et transcrit 2 s de son (cache FFMPEG_WHISPER_GPU_CHECK_SECONDS). Seule une transcription
  (`python3`, grand conteneur) peut demander `{"gpu": true, "gpu_api": "cuda"}` ; elle prend alors la mémoire
  FFMPEG_CONTAINER_MEMORY_GPU et le CPU d'un conteneur normal (moins de places qu'une transcription sur CPU).
- `GET /gpu` : usage de la carte (calcul, mémoire, encodeur, décodeur, température), voir mam.launcher.gpu_watch.
"""
import hmac
import json
import math
import logging
import os
import threading
import time
import uuid
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from mam.ffmpeg_slots import ABSOLUTE_MAX, effective_limit, parse_memory
from mam.launcher import gpu_watch
from mam.logs import configure_logging
from mam.transcoder.ffmpeg import Watchdog
from mam.transcoder.gpu import CACHE_DIR, WARM_ARGS

log = logging.getLogger("mam.launcher")
# Deux piles Theia sur un même Docker : une étiquette chacune, sinon chaque lanceur supprime les jobs de l'autre (reap).
LABEL = os.environ.get("FFMPEG_JOB_LABEL") or "mam.ffmpeg-job"
WORK_ROOT = "/work"
INPUT_ROOT = "/input"   # enregistrement d'ingest lu par un proxy en direct (lecture seule)
OUTPUT_ROOT = "/output"  # dossier temporaire d'un envoi PAD sur un stockage de playout (écriture)
TOOLS = ("ffmpeg", "raw2bmx", "mxf2raw", "python3")   # python3 : brique de workflow « Script », arguments fixés
SEND_DIR_RE = __import__("re").compile(r"\.theia-send-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SEGMENT_RE = __import__("re").compile(r"[A-Za-z0-9 _.@()+-]{1,200}")
REAP_EVERY_SECONDS = 30
DOCKER_TIMEOUT = 30          # appels Docker courts (liste, création, suppression) : jamais d'attente sans fin
SEED_TIMEOUT = 5             # dépôt facultatif des filtres CUDA, fait sous le verrou : jamais de longue attente
LOCK_WAIT_SECONDS = 30       # attente maximale du verrou interne par une requête (sinon 503 : le transcoder réessaie)
LOCK_STUCK_SECONDS = 120     # verrou tenu plus longtemps : lanceur déclaré en mauvaise santé (Swarm le remplace)


class LockTimeout(HTTPException):
    def __init__(self):
        super().__init__(status.HTTP_503_SERVICE_UNAVAILABLE, "lanceur occupé : verrou interne non obtenu (Docker lent ?)")


class TimedLock:
    """Verrou du lanceur : attente bornée et durée de détention mesurée. Constaté en test de charge (2 h) : après
    l'arrêt brutal du transcoder, un appel Docker resté sans réponse a gardé le verrou 36 min ; chaque requête suivante
    attendait sans fin et occupait un fil, jusqu'à priver /health de fil. Désormais : 503 au bout de
    LOCK_WAIT_SECONDS, et /health en échec si le verrou est tenu plus de LOCK_STUCK_SECONDS."""

    def __init__(self, wait: float = LOCK_WAIT_SECONDS):
        self._lock = threading.Lock()
        self.wait = wait
        self.since: float | None = None

    def __enter__(self):
        if not self._lock.acquire(timeout=self.wait):
            raise LockTimeout()
        self.since = time.monotonic()
        return self

    def __exit__(self, *exc) -> None:
        self.since = None
        self._lock.release()

    def held_for(self) -> float:
        since = self.since
        return time.monotonic() - since if since is not None else 0.0
GPU_NAMES = {"nvenc": "NVENC", "opencl": "OpenCL", "cuda": "Whisper CUDA"}


def cuda_failure(stderr: str) -> str:
    """Dernière ligne utile de l'essai CUDA (exception Python), sans chemin de l'image."""
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    text = lines[-1] if lines else "aucun message"
    if "libcublas" in text or "libcudart" in text:
        return f"bibliothèques CUDA absentes de l'image ({text[:160]})"
    if "compute capability" in text.lower() or "no kernel image" in text.lower():
        return f"GPU trop ancien pour CTranslate2 ({text[:160]})"
    return text[:240]


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


class Settings:
    def __init__(self):
        self.token = _env("LAUNCHER_TOKEN")
        self.image = _env("FFMPEG_JOB_IMAGE", "mam-transcoder:latest")
        self.work_volume = _env("FFMPEG_WORK_VOLUME", "mam-ffmpeg-work")
        self.max_containers = int(_env("FFMPEG_MAX_CONTAINERS", "2"))
        self.nodes = max(1, int(_env("FFMPEG_NODES", "1") or 1))     # serveurs FFmpeg qui se partagent FFMPEG_MAX_CONTAINERS
        # Places à part pour les jobs NVENC (proxys, briques et proxy en direct sur GPU) : décodés, filtrés et encodés
        # par le GPU, ils prennent peu de CPU ; ils ne bloquent plus les places CPU (0 : pas de places à part).
        self.max_gpu_containers = max(0, int(_env("FFMPEG_MAX_GPU_CONTAINERS", "0") or 0))
        self.cpus = float(_env("FFMPEG_CONTAINER_CPUS", "1"))
        # CPU qu'un job peut prendre quand le serveur en a de libres (il ne sert pas au calcul des places) : un long média
        # seul va presque deux fois plus vite. Serveur chargé : partage par le noyau, les services avant les jobs.
        self.cpus_burst = max(self.cpus, float(_env("FFMPEG_CONTAINER_CPUS_BURST", "2") or 0))
        self.memory = parse_memory(_env("FFMPEG_CONTAINER_MEMORY", "768m"))
        self.pids = int(_env("FFMPEG_CONTAINER_PIDS", "128"))
        # Grand conteneur (transcription Whisper) : compte pour plusieurs places dans la limite de conteneurs.
        self.cpus_large = float(_env("FFMPEG_CONTAINER_CPUS_LARGE", "2"))
        self.memory_large = parse_memory(_env("FFMPEG_CONTAINER_MEMORY_LARGE", "3g"))
        # Scripts avec accès réseau : réseau interne (sans sortie) dont le seul passage est le proxy des scripts.
        self.egress_network = _env("SCRIPT_EGRESS_NETWORK").strip()
        self.proxy_url = _env("SCRIPT_PROXY_URL", "http://script-proxy:3128").strip().rstrip("/")
        # Plafond de sécurité d'un job (jamais une durée courte fixe : un proxy ou un pivot long qui progresse va
        # jusqu'au bout) : FFMPEG_MAX_JOB_SECONDS (24 h), au moins la durée d'un enregistrement d'ingest + 10 min.
        self.max_timeout = max(int(_env("FFMPEG_MAX_JOB_SECONDS", "86400")), int(_env("FFMPEG_TIMEOUT_SECONDS", "600")),
                               int(_env("INGEST_MAX_DURATION_SECONDS", str(4 * 3600))) + 600) + 60
        self.input_volume = _env("FFMPEG_INPUT_VOLUME", "mam_ingestwork")
        self.input_root = INPUT_ROOT
        self.user = _env("FFMPEG_CONTAINER_USER", "10001:10001")
        self.work_root = _env("FFMPEG_WORK_ROOT", WORK_ROOT).rstrip("/")
        self.nvenc_mode = _env("FFMPEG_NVENC", "auto").strip().lower()          # auto | off
        self.nvenc_check_seconds = int(_env("FFMPEG_NVENC_CHECK_SECONDS", "300"))
        self.opencl_mode = _env("FFMPEG_OPENCL", "auto").strip().lower()        # auto | off
        self.opencl_check_seconds = int(_env("FFMPEG_OPENCL_CHECK_SECONDS", "300"))
        # Transcription Whisper sur GPU (CUDA) : auto (si l'essai réel réussit) ou off ; mémoire de son conteneur.
        self.cuda_mode = _env("FFMPEG_WHISPER_GPU", "auto").strip().lower()      # auto | off
        self.cuda_check_seconds = int(_env("FFMPEG_WHISPER_GPU_CHECK_SECONDS", "300"))
        self.memory_gpu = parse_memory(_env("FFMPEG_CONTAINER_MEMORY_GPU", "1536m"))
        # Dossier hôte des stockages SMB/NFS (montages du service storage-mounter). Vide : lu sur le montage /storages
        # du lanceur lui-même (Compose et Swarm), jamais fourni par l'appelant.
        self.storage_host_root = _env("FFMPEG_STORAGE_HOST_ROOT").rstrip("/")
        self.storage_mount = _env("STORAGE_MOUNT_ROOT", "/storages").rstrip("/")


class DockerBackend:
    """Accès Docker réel (bibliothèque officielle). Remplacé par un faux dans les tests."""

    def __init__(self):
        import docker
        self.client = docker.from_env(version="auto", timeout=DOCKER_TIMEOUT)
        self.api = self.client.api

    def _own_client(self, timeout: int | None):
        """Client Docker propre à un appel long (journaux suivis, attente de fin) : sa connexion ne repasse jamais par
        le pool des appels courts, dont les délais restent ainsi garantis (un flux abandonné à mi-lecture par un
        transcoder tué ne peut plus laisser une connexion sans délai, réutilisée ensuite sous le verrou)."""
        import docker
        return docker.from_env(version=self.api.api_version, timeout=timeout).api

    def info(self) -> tuple[int, int]:
        info = self.client.info()
        return int(info.get("NCPU") or 0), int(info.get("MemTotal") or 0)

    def jobs(self) -> list[dict]:
        """Conteneurs de jobs (tous états) : id, job, état, création (epoch)."""
        rows = self.api.containers(all=True, filters={"label": LABEL})
        return [{"id": c["Id"], "job": c["Labels"].get(LABEL), "state": c["State"], "created": c["Created"]} for c in rows]

    def remove_labelled(self, label: str) -> None:
        for c in self.api.containers(all=True, filters={"label": label}):
            self.remove(c["Id"])

    def run(self, name: str, spec: dict) -> str:
        host = self.api.create_host_config(**spec["host_config"])
        container = self.api.create_container(spec["image"], command=spec["command"], entrypoint=spec["entrypoint"],
                                              user=spec["user"], labels=spec["labels"], host_config=host, name=name,
                                              network_disabled=spec["host_config"].get("network_mode", "none") == "none",
                                              environment=spec.get("environment"))
        if spec.get("seed"):                         # (dossier du job, archive) : filtres CUDA déjà compilés
            try:
                api = self._own_client(SEED_TIMEOUT)
                try:
                    api.put_archive(container["Id"], *spec["seed"])
                finally:
                    api.close()
            except Exception:
                log.warning("filtres CUDA compilés non déposés dans le dossier du job : il les recompilera", exc_info=True,
                            extra={"event": "cuda_seed_failed"})
        try:
            self.api.start(container["Id"])
        except Exception:
            # Démarrage refusé (ex. GPU demandé sans runtime NVIDIA) : jamais de conteneur « Created » qui occuperait
            # une place jusqu'au nettoyage périodique.
            self.api.remove_container(container["Id"], force=True)
            raise
        return container["Id"]

    def stdout_lines(self, container_id: str):
        api = self._own_client(None)                 # flux suivi : sans délai (inactivité gérée par le Watchdog)
        try:
            buffer = b""
            for chunk in api.logs(container_id, stdout=True, stderr=False, stream=True, follow=True):
                buffer += chunk
                *lines, buffer = buffer.split(b"\n")
                yield from (line.decode(errors="replace") for line in lines)
            if buffer:
                yield buffer.decode(errors="replace")
        finally:
            api.close()                              # flux abandonné (client parti) : connexion fermée, jamais réutilisée

    def wait(self, container_id: str) -> int:
        api = self._own_client(None)
        try:
            return int(api.wait(container_id).get("StatusCode", -1))
        finally:
            api.close()

    def host_path(self, target: str) -> str | None:
        """Source hôte d'un montage de ce conteneur (ex. /storages), lue par l'API Docker."""
        import socket
        try:
            mounts = self.api.inspect_container(socket.gethostname()).get("Mounts") or []
        except Exception:
            return None
        return next((m.get("Source") for m in mounts if m.get("Destination") == target), None)

    def stderr_tail(self, container_id: str) -> str:
        """Fin du journal d'erreurs ; vide si le conteneur vient d'être supprimé (job annulé : 404, ou 409 « dead or
        marked for removal », constaté en « Exception in ASGI application »)."""
        import docker.errors
        try:
            return self.api.logs(container_id, stdout=False, stderr=True, tail=40).decode(errors="replace")
        except docker.errors.APIError as exc:
            if exc.status_code not in (404, 409):
                raise
            return ""

    def stdout_tail(self, container_id: str) -> str:
        return self.api.logs(container_id, stdout=True, stderr=False, tail=200).decode(errors="replace")

    def export(self, container_id: str, path: str, limit: int) -> bytes | None:
        """Archive d'un dossier d'un conteneur terminé ; None si elle dépasse `limit` octets."""
        stream, _ = self.api.get_archive(container_id, path)
        data = bytearray()
        for chunk in stream:
            data += chunk
            if len(data) > limit:
                return None
        return bytes(data)

    def kill(self, container_id: str) -> None:
        self.api.kill(container_id)

    def remove(self, container_id: str) -> None:
        """Supprime (force). Déjà supprimé, ou suppression déjà en cours (fin de job et nettoyage simultanés) : rien
        à faire, pas une erreur."""
        import docker.errors
        try:
            self.api.remove_container(container_id, force=True)
        except docker.errors.NotFound:
            pass
        except docker.errors.APIError as exc:
            if exc.status_code != 409 or "already in progress" not in f"{exc} {exc.explanation or ''}":
                raise


class JobIn(BaseModel):
    job_id: uuid.UUID
    # Jobs PAD (« Send to ») : 1 sortie vidéo + 8 sorties audio (~125 arguments), graphe d'analyse EBU R 103 (~1 000
    # caractères). Limites larges mais bornées ; tout chemin reste contrôlé argument par argument (validate).
    args: list[Annotated[str, Field(max_length=8192)]] = Field(min_length=1, max_length=256)
    timeout_s: int = Field(ge=1, le=7 * 86_400, description="plafond de sécurité")
    idle_timeout_s: int | None = Field(None, ge=1, le=86_400, description="arrêt si FFmpeg ne progresse plus pendant ce délai")
    # Proxy en direct : dossier d'un enregistrement (identifiant), monté en lecture seule sur /input.
    input_dir: uuid.UUID | None = None
    gpu: bool = Field(False, description="conteneur muni du GPU NVIDIA (encodage NVENC, analyse OpenCL, Whisper CUDA)")
    gpu_api: Literal["nvenc", "opencl", "cuda"] = Field("nvenc", description="usage du GPU, vérifié par un essai avant le job")
    tool: str = Field("ffmpeg", description="ffmpeg | raw2bmx | mxf2raw | python3 (script de workflow)")
    # Envoi PAD : dossier temporaire de l'envoi sur le stockage de playout, monté en écriture sur /output.
    output_dir: "OutputDir | None" = None
    size: Literal["normal", "large"] = Field("normal", description="large : transcription, encodage CPU au-delà de la HD (plus de mémoire et de CPU)")
    network: Literal["none", "egress"] = Field("none", description="egress : script avec accès réseau par le proxy")
    proxy_auth: str | None = Field(None, pattern=r"^[0-9a-f-]{36}\.(hosts|free):[0-9a-f]{64}$",
                                   description="identifiant du proxy des scripts (job.mode:signature)")
    # Tour d'attente quand les places sont prises : le même `waiter` à chaque nouvel essai. Sans lui, le job démarre dès
    # qu'il y a une place, sans passer par la file (envois, essais, worker d'une version précédente).
    waiter: uuid.UUID | None = None
    priority: int = Field(0, ge=0, le=4, description="0 aucune … 3 urgent (mam.priority), 4 proxy en direct")
    waited_s: float = Field(0, ge=0, le=7 * 86_400, description="attente depuis la première demande")
    first: bool = Field(False, description="proxy, vignette, forme d'onde d'un média déposé : à priorité égale, avant les briques de workflow (HEAD_START)")


class OutputDir(BaseModel):
    storage_id: uuid.UUID
    path: str = Field(max_length=400, description="chemin relatif au stockage, terminé par .theia-send-<identifiant>")


JobIn.model_rebuild()


# Une carte professionnelle (Quadro) n'a pas de limite d'encodages simultanés ; une carte grand public en refuse au-delà de
# quelques-uns : le job refusé est refait sur le processeur.
GPU_PLACES_MAX = 10


def gpu_limit(settings: "Settings", cpu_limit: int, host_memory: int) -> int:
    """Places GPU effectives : FFMPEG_MAX_GPU_CONTAINERS, bornée à 10, par le maximum absolu de
    conteneurs (avec les places CPU) et la mémoire restante du serveur (80 % au plus réservés) ; 0 si NVENC est
    désactivé."""
    wanted = settings.max_gpu_containers
    if wanted <= 0 or settings.nvenc_mode == "off":
        return 0
    limit = min(wanted, GPU_PLACES_MAX, max(0, ABSOLUTE_MAX - cpu_limit))
    if host_memory and settings.memory:
        spare = int(host_memory * 0.8) - cpu_limit * settings.memory
        limit = min(limit, max(0, spare // settings.memory))
    if limit < wanted:
        log.warning("places GPU ramenées à %d (demandé : %d ; 10 places GPU et 24 conteneurs au plus par serveur, mémoire)", limit, wanted,
                    extra={"event": "ffmpeg_gpu_limit_capped", "action": "réduire FFMPEG_MAX_GPU_CONTAINERS ou FFMPEG_MAX_CONTAINERS"})
    return limit


WARM_TRIES = 3
SEED_MAX_BYTES = 32 * 1024 ** 2
WAITER_TTL = 10.0           # demande qui ne revient plus (worker arrêté, job annulé) : son tour est perdu après ce délai
# Un média est lisible dès que son proxy est prêt : ses dérivés passent avant les briques arrivées jusqu'à 30 min plus tôt.
# Avance bornée, et non priorité absolue : un flot de dépôts ne bloque jamais les workflows.
HEAD_START = 1800


class Launcher:
    def __init__(self, backend, settings: Settings):
        self.backend = backend
        self.s = settings
        self.lock = TimedLock()
        self.active: dict[str, str] = {}   # job → conteneur, jobs suivis par un flux en cours
        self.weights: dict[str, int] = {}  # job → places occupées (grand conteneur)
        self.gpu_jobs: set[str] = set()     # jobs lancés sur les places GPU
        self.waiting: dict[str, tuple] = {} # demande en attente → (places GPU ?, rang, dernière visite)
        self.tick = 1.0                     # période de la surveillance (inactivité, plafond)
        self.cuda_seed: bytes | None = None # filtres CUDA compilés par ce lanceur (archive), copiés dans chaque job GPU
        self._warm_tries = 0
        self._gpu: dict[str, dict] = {}     # derniers statuts NVENC / OpenCL vérifiés (cache)
        self.watch = gpu_watch.GpuWatch(backend, self._watch_spec)
        ncpu, mem = backend.info()
        self.host_cpus, self.host_memory = ncpu, mem
        self.limit = effective_limit(settings.max_containers, settings.memory, settings.cpus, mem, ncpu, settings.nodes)
        self.gpu_limit = gpu_limit(settings, self.limit, mem)
        log.info("lanceur FFmpeg prêt", extra={"event": "launcher_ready", "effective_limit": self.limit,
                                                "gpu_limit": self.gpu_limit, "gpu_configured": settings.max_gpu_containers,
                                                "configured": settings.max_containers, "host_cpus": ncpu,
                                                "host_memory": mem, "image": settings.image})

    # --- Validation et spécification ------------------------------------------------------------
    def validate(self, job: JobIn) -> list[str]:
        if job.tool not in TOOLS:
            raise HTTPException(422, "outil inconnu")
        if job.tool == "python3":
            # Script de workflow : uniquement l'enveloppe écrite par Theia dans le dossier du job, ni entrée, ni sortie,
            # ni GPU (sauf la transcription : grand conteneur, CUDA, sans réseau) ; mêmes restrictions que les jobs
            # FFmpeg (aucun réseau, lecture seule, sans privilège).
            gpu_ok = not job.gpu or (job.size == "large" and job.gpu_api == "cuda" and job.network == "none")
            if job.args != ["-I", "-B", f"{self.s.work_root}/{job.job_id}/wrapper.py"] or job.input_dir or job.output_dir or not gpu_ok:
                raise HTTPException(422, "script : arguments refusés")
            if job.network == "egress":
                if not self.s.egress_network:
                    raise HTTPException(status.HTTP_409_CONFLICT, "accès réseau des scripts non configuré (SCRIPT_EGRESS_NETWORK)")
                if not job.proxy_auth or not job.proxy_auth.startswith(f"{job.job_id}."):
                    raise HTTPException(422, "script : identifiant du proxy manquant ou d'un autre job")
            return list(job.args)
        if job.network != "none":
            raise HTTPException(422, "réseau : scripts seulement")
        if job.size != "normal" and (job.tool != "ffmpeg" or job.gpu):
            raise HTTPException(422, "grand conteneur : encodage FFmpeg sur processeur, script ou transcription")
        prefixes = [f"{self.s.work_root}/{job.job_id}/"]
        if job.input_dir is not None:
            prefixes.append(f"{self.s.input_root}/")
        if job.output_dir is not None:
            self._output_source(job.output_dir)                      # chemin vérifié avant tout lancement
            prefixes.append(f"{OUTPUT_ROOT}/")
        for arg in job.args:
            if "\x00" in arg:
                raise HTTPException(422, "argument invalide")
            # Tout chemin absolu doit rester dans les montages du conteneur (dossier du job, entrée éventuelle).
            if arg.startswith("/") and (not any(arg.startswith(p) for p in prefixes) or "/../" in arg or arg.endswith("/..")):
                raise HTTPException(422, f"chemin hors du dossier du job : {arg[:80]}")
        if job.tool != "ffmpeg":
            return list(job.args)
        return ["-nostdin", "-hide_banner", "-v", "error", "-y", "-progress", "pipe:1", "-nostats", *job.args]

    def _output_source(self, out: "OutputDir") -> str:
        """Chemin hôte du dossier temporaire d'un envoi : <racine des stockages>/<stockage>/<chemin>, dont le dernier
        élément est .theia-send-<uuid> ; aucun « .. », aucun élément vide ou caché ailleurs qu'au dernier niveau."""
        parts = out.path.strip("/").split("/")
        if not parts or not SEND_DIR_RE.fullmatch(parts[-1]) or any(
                p in ("", ".", "..") or p.startswith(".") or not SEGMENT_RE.fullmatch(p) for p in parts[:-1]):
            raise HTTPException(422, "dossier de sortie invalide (attendu : <sous-dossier>/.theia-send-<identifiant>)")
        root = self.s.storage_host_root or (self.backend.host_path(self.s.storage_mount) if hasattr(self.backend, "host_path") else None)
        if not root:
            raise HTTPException(status.HTTP_409_CONFLICT, "emplacement des stockages inconnu du lanceur (montage /storages absent)")
        return f"{root.rstrip('/')}/{out.storage_id}/{'/'.join(parts)}"

    def spec(self, job: JobIn, command: list[str]) -> dict:
        spec = self._spec(job, command)
        if job.gpu:
            self._with_gpu(spec)
            home = f"{self.s.work_root}/{job.job_id}"
            spec["environment"]["CUDA_CACHE_PATH"] = f"{home}/{CACHE_DIR}"
            if self.cuda_seed:
                spec["seed"] = (home, self.cuda_seed)
        return spec

    @staticmethod
    def _with_gpu(spec: dict) -> dict:
        """GPU NVIDIA attribué au conteneur par le runtime NVIDIA (nvidia-container-toolkit sur l'hôte) : capacités
        « video » (NVENC), « compute » et « utility ». Les autres restrictions (réseau, utilisateur, CPU, mémoire,
        PID, lecture seule) restent inchangées."""
        spec["host_config"]["device_requests"] = [{"driver": "nvidia", "count": -1, "capabilities": [["gpu", "video", "compute", "utility"]]}]
        spec["environment"] = {"NVIDIA_VISIBLE_DEVICES": "all", "NVIDIA_DRIVER_CAPABILITIES": "video,compute,utility"}
        return spec

    def on_gpu_places(self, job: JobIn) -> bool:
        """Job compté dans les places GPU : encodage NVENC (le décodage et les filtres suivent sur GPU quand la source
        s'y prête). OpenCL (analyse R 103 : décodage CPU) et Whisper (CPU et mémoire) restent sur les places CPU."""
        return self.gpu_limit > 0 and job.gpu and job.gpu_api == "nvenc" and job.size == "normal"

    def _cpu_running(self, running: list[dict]) -> int:
        return sum(1 for c in running if c["job"] not in self.gpu_jobs)

    def weight(self, job: JobIn) -> int:
        """Places occupées dans la limite : 1, ou plus pour un grand conteneur (mémoire, CPU)."""
        if job.size != "large":
            return 1
        if job.gpu:                                  # transcription sur GPU : CPU d'un conteneur normal
            return max(1, math.ceil(self.s.memory_gpu / self.s.memory))
        places = max(1, math.ceil(self.s.memory_large / self.s.memory), math.ceil(self.s.cpus_large / self.s.cpus))
        # Encodage 4K sur un petit serveur : seul, en prenant toutes les places, plutôt que jamais.
        return min(places, max(1, self.limit)) if job.tool == "ffmpeg" else places

    def _spec(self, job: JobIn, command: list[str]) -> dict:
        mounts = [{"Type": "volume", "Source": self.s.work_volume, "Target": f"{self.s.work_root}/{job.job_id}",
                   "ReadOnly": False, "VolumeOptions": {"Subpath": str(job.job_id)}}]
        if job.input_dir is not None:
            mounts.append({"Type": "volume", "Source": self.s.input_volume, "Target": self.s.input_root, "ReadOnly": True,
                           "VolumeOptions": {"Subpath": str(job.input_dir)}})
        if job.output_dir is not None:
            mounts.append({"Type": "bind", "Source": self._output_source(job.output_dir), "Target": OUTPUT_ROOT,
                           "ReadOnly": False, "BindOptions": {"Propagation": "rslave"}})
        large = job.size == "large"
        memory, cpus = (self.s.memory_large, self.s.cpus_large) if large else (self.s.memory, self.s.cpus)
        if large and job.gpu:
            memory, cpus = self.s.memory_gpu, self.s.cpus
        if job.tool != "python3":                    # scripts des utilisateurs : jamais plus que leur part
            cpus = max(cpus, min(self.s.cpus_burst, float(self.host_cpus or 1)))
        spec_env = None
        network = "none"
        if job.network == "egress":
            # Réseau interne sans sortie : le proxy des scripts est le seul passage (hôtes déclarés, ou tous,
            # selon le mode signé dans l'identifiant), chaque connexion est journalisée par le proxy.
            network = self.s.egress_network
            scheme, _, host = self.s.proxy_url.partition("://")
            proxy = f"{scheme}://{job.proxy_auth}@{host}"
            spec_env = {"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy, "https_proxy": proxy,
                        "NO_PROXY": "", "no_proxy": ""}
        return {
            "image": self.s.image, "entrypoint": [job.tool], "command": command, "user": self.s.user,
            "labels": {LABEL: str(job.job_id)},
            **({"environment": spec_env} if spec_env else {}),
            "host_config": {
                "network_mode": network, "read_only": True, "tmpfs": {"/tmp": "size=64m,mode=1777"},
                "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"], "privileged": False,
                "pids_limit": self.s.pids, "mem_limit": memory, "memswap_limit": memory,
                "nano_cpus": int(cpus * 1e9),
                # Part du processeur quand il est saturé (1024 pour un conteneur ordinaire) : un proxy en direct ne doit
                # pas prendre de retard ; les autres jobs passent après les services du nœud.
                "cpu_shares": 1024 if job.input_dir is not None else 512,
                # Montages : le sous-dossier du job (VolumeOptions.Subpath, Docker ≥ 26) ; l'enregistrement lu par un
                # proxy en direct (lecture seule) ; le dossier temporaire d'un envoi PAD (écriture).
                "mounts": mounts,
            },
        }

    # --- Exécution ------------------------------------------------------------------------------
    # --- GPU : NVENC (proxys), OpenCL (analyse EBU R 103) -----------------------------------------------
    def nvenc_status(self, refresh: bool = False) -> dict:
        return self.gpu_status("nvenc", refresh)

    def opencl_status(self, refresh: bool = False) -> dict:
        return self.gpu_status("opencl", refresh)

    def cuda_status(self, refresh: bool = False) -> dict:
        return self.gpu_status("cuda", refresh)

    def gpu_status(self, api: str, refresh: bool = False) -> dict:
        """NVENC ou OpenCL utilisable dans un conteneur de job ? Vérifié par un conteneur d'essai muni du GPU (même
        image, mêmes restrictions, aucun montage) : encodage de quelques images (NVENC), ou analyse R 103 d'une image
        connue dont le résultat est contrôlé (OpenCL). Compté dans la limite des conteneurs, jamais lancé si elle est
        atteinte. Résultat mis en cache."""
        from mam import pad
        from mam.transcoder import nvenc, opencl
        from mam.workflows import whisper_job
        name = GPU_NAMES[api]
        mode, ttl = {"nvenc": (self.s.nvenc_mode, self.s.nvenc_check_seconds),
                     "opencl": (self.s.opencl_mode, self.s.opencl_check_seconds),
                     "cuda": (self.s.cuda_mode, self.s.cuda_check_seconds)}[api]
        if mode == "off":
            var = "FFMPEG_WHISPER_GPU" if api == "cuda" else f"FFMPEG_{name.upper()}"
            return {"available": False, "reason": f"{name} désactivé ({var}=off)"}
        now = time.time()
        cached = self._gpu.get(api)
        if cached and not refresh and now - cached["checked_at"] < ttl:
            return {k: cached[k] for k in ("available", "reason")}
        args = (nvenc.TEST_ARGS if api == "nvenc"
                else opencl.test_args(pad.kernel_path(), "'pipe\\:1'"))       # mesures sur la sortie standard
        with self.lock:
            running = [c for c in self.backend.jobs() if c["state"] in ("created", "running")]
            if self._cpu_running(running) >= self.limit:
                return {k: cached[k] for k in ("available", "reason")} if cached and not refresh else \
                    {"available": False, "reason": f"{name} non vérifié : tous les conteneurs FFmpeg sont occupés", "conclusive": False}
            if api == "cuda":                        # python3 de l'image, mémoire d'une transcription sur GPU
                job = JobIn(job_id=uuid.uuid4(), args=whisper_job.GPU_CHECK_ARGS, timeout_s=180, tool="python3",
                            size="large", gpu=True, gpu_api="cuda")
                spec = self._with_gpu(self._spec(job, list(whisper_job.GPU_CHECK_ARGS)))
            else:
                job = JobIn(job_id=uuid.uuid4(), args=args, timeout_s=120)
                spec = self._with_gpu(self._spec(job, ["-nostdin", "-hide_banner", "-v", "error", "-y", *args]))
            spec["host_config"]["mounts"] = []                       # aucun montage pour l'essai
            cname = f"mam-ffmpeg-{api}-test-{uuid.uuid4().hex[:6]}"
            try:
                cid = self.backend.run(cname, spec)
                # Suivi comme un job : sinon le nettoyage le prenait pour un orphelin et le supprimait pendant l'essai
                # (lecture de ses journaux en 409, « Exception in ASGI application », constaté au redémarrage).
                self.active[str(job.job_id)] = cid
            except Exception as exc:
                text = str(exc)
                if not ("nvidia" in text.lower() or "device driver" in text.lower()):
                    # Docker lent ou injoignable (serveur très chargé) : ne dit rien de la carte. Constaté en test de charge :
                    # la carte était déclarée absente, et un job partait sur le processeur.
                    log.warning(f"essai de {name} non démarré : état précédent gardé, nouvel essai à la prochaine demande", exc_info=True,
                                extra={"event": "gpu_check_interrupted", "api": api})
                    return {k: cached[k] for k in ("available", "reason")} if cached else \
                        {"available": False, "reason": f"conteneur d'essai {name} impossible : {text[:200]}", "conclusive": False}
                reason = ("aucun GPU NVIDIA attribuable aux conteneurs (runtime NVIDIA / nvidia-container-toolkit absent "
                          "sur l'hôte)")
                self._gpu[api] = {"available": False, "reason": reason, "checked_at": now}
                return {"available": False, "reason": reason}
        try:
            code = self.backend.wait(cid)
            if code != 0 and api == "cuda":
                result = {"available": False, "reason": "GPU NVIDIA attribué mais Whisper (CUDA) indisponible dans le "
                                                         "conteneur : " + cuda_failure(self.backend.stderr_tail(cid))}
            elif api == "cuda" and "cuda ok" not in self.backend.stdout_tail(cid):
                result = {"available": False, "reason": "GPU NVIDIA attribué mais essai Whisper (CUDA) sans résultat"}
            elif code != 0:
                explain = nvenc.explain_failure if api == "nvenc" else opencl.explain_failure
                result = {"available": False, "reason": f"GPU NVIDIA attribué mais {name} indisponible dans le conteneur : "
                                                         + explain(self.backend.stderr_tail(cid))}
            elif api == "opencl" and (problem := opencl.check_result(self.backend.stdout_tail(cid))):
                result = {"available": False, "reason": f"GPU NVIDIA attribué mais {problem}"}
            else:
                result = {"available": True, "reason": {
                    "nvenc": "encodage d'essai NVENC réussi dans un conteneur de job",
                    "opencl": "analyse d'essai OpenCL réussie dans un conteneur de job (résultat vérifié)",
                    "cuda": "transcription d'essai Whisper sur GPU (CUDA) réussie dans un conteneur de job"}[api]}
        except Exception as exc:                                 # conteneur disparu, Docker injoignable : non conclu
            log.warning(f"vérification de {name} interrompue : nouvel essai à la prochaine demande", exc_info=True,
                        extra={"event": "gpu_check_interrupted", "api": api})
            return {k: cached[k] for k in ("available", "reason")} if cached and not refresh else \
                {"available": False, "reason": f"{name} non vérifié : essai interrompu ({type(exc).__name__})", "conclusive": False}
        finally:
            try:                                 # supprimé AVANT de cesser de le suivre : sinon compté comme orphelin
                self.backend.remove(cid)
            except Exception:
                log.warning(f"conteneur d'essai {name} non supprimé : le nettoyage périodique s'en chargera", exc_info=True,
                            extra={"event": "gpu_test_container_not_removed", "api": api})
            with self.lock:
                self.active.pop(str(job.job_id), None)
        self._gpu[api] = {**result, "checked_at": now}
        log.info(f"disponibilité de {name} (conteneurs de jobs)", extra={"event": f"{api}_check", **result})
        if api == "nvenc" and result["available"]:
            self._warm_cuda()
        return result

    def _watch_spec(self) -> dict:
        spec = self._with_gpu(self._spec(JobIn(job_id=uuid.uuid4(), args=["-version"], timeout_s=60), gpu_watch.COMMAND))
        spec.update(entrypoint=["timeout"], labels={gpu_watch.LABEL: "1"})      # ni job, ni place occupée
        spec["host_config"].update(mounts=[], mem_limit=128 * 1024 ** 2, memswap_limit=128 * 1024 ** 2, nano_cpus=int(0.2e9))
        return spec

    def gpu_usage(self) -> list[dict]:
        """Usage des cartes du nœud ; vide tant qu'aucun essai n'a trouvé de carte utilisable."""
        return self.watch.read() if any(v.get("available") for v in list(self._gpu.values())) else []

    def _warm_cuda(self) -> None:
        """Compile une fois les filtres CUDA (mam.transcoder.gpu.WARM_ARGS) dans un conteneur sans aucun fichier
        d'utilisateur, et garde le résultat : jamais celui d'un job. En échec, les jobs les recompilent, comme avant."""
        with self.lock:
            if self.cuda_seed or self._warm_tries >= WARM_TRIES:
                return
            self._warm_tries += 1
            job = JobIn(job_id=uuid.uuid4(), args=WARM_ARGS, timeout_s=120)
            spec = self._with_gpu(self._spec(job, ["-nostdin", "-hide_banner", "-v", "error", "-y", *WARM_ARGS]))
            # Aucun montage ; dossier relu après la fin, donc écrit dans le conteneur et non dans un tmpfs.
            spec["host_config"].update(mounts=[], tmpfs={}, read_only=False)
            spec["environment"]["CUDA_CACHE_PATH"] = f"/tmp/{CACHE_DIR}"
            try:
                cid = self.backend.run(f"mam-ffmpeg-cuda-warm-{uuid.uuid4().hex[:6]}", spec)
                self.active[str(job.job_id)] = cid
            except Exception:
                log.warning("filtres CUDA non préparés : chaque job GPU les compilera", exc_info=True,
                            extra={"event": "cuda_warm_failed"})
                return
        try:
            code = self.backend.wait(cid)
            seed = self.backend.export(cid, f"/tmp/{CACHE_DIR}", SEED_MAX_BYTES) if code == 0 else None
            if seed:
                self.cuda_seed = seed
                log.info("filtres CUDA compilés une fois pour tous les jobs GPU (%d octets)", len(seed),
                         extra={"event": "cuda_warm_ready", "size_bytes": len(seed)})
            else:
                log.warning("filtres CUDA non préparés : chaque job GPU les compilera",
                            extra={"event": "cuda_warm_failed", "exit_code": code,
                                   "error": self.backend.stderr_tail(cid)[-400:] if code else "archive trop grande"})
        except Exception:
            log.warning("filtres CUDA non préparés : chaque job GPU les compilera", exc_info=True,
                        extra={"event": "cuda_warm_failed"})
        finally:
            try:                                 # supprimé AVANT de cesser de le suivre : sinon compté comme orphelin
                self.backend.remove(cid)
            except Exception:
                log.warning("conteneur de préparation CUDA non supprimé : le nettoyage périodique s'en chargera",
                            exc_info=True, extra={"event": "gpu_test_container_not_removed", "api": "cuda-warm"})
            with self.lock:
                self.active.pop(str(job.job_id), None)

    def _refuse(self, job: JobIn, detail: str) -> None:
        """429, avec le tour : le premier de la file revient plus souvent, pour reprendre aussitôt une place libérée."""
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail,
                            headers={"X-Theia-Next": "1"} if job.waiter and self._ahead(job) is False else None)

    def _ahead(self, job: JobIn) -> bool:
        """Une autre demande passe-t-elle avant, pour les mêmes places ? (priorité, puis la plus ancienne)"""
        gpu, rank, _ = self.waiting.get(str(job.waiter), (None, None, 0))
        return rank is None or any(g == gpu and r < rank for g, r, _ in self.waiting.values())

    def _take_turn(self, job: JobIn, on_gpu: bool) -> None:
        now = time.monotonic()
        self.waiting = {k: v for k, v in self.waiting.items() if now - v[2] < WAITER_TTL}
        if job.waiter is None or (not on_gpu and self.weight(job) > self.limit):   # trop grand pour ce serveur : ne bloque personne
            return
        key = str(job.waiter)
        known = self.waiting.get(key)
        # Rang stable d'une visite à l'autre.
        since = known[1][1] if known else now - job.waited_s - (HEAD_START if job.first else 0)
        self.waiting[key] = (on_gpu, (-job.priority, since, key), now)
        if self._ahead(job):
            self._refuse(job, "places FFmpeg prises : d'autres traitements attendent avant celui-ci")

    def start(self, job: JobIn) -> str:
        command = self.validate(job)
        if job.gpu and not self.gpu_status(job.gpu_api)["available"]:
            raise HTTPException(status.HTTP_409_CONFLICT, f"{GPU_NAMES[job.gpu_api]} indisponible : job à lancer sans GPU")
        with self.lock:
            on_gpu = self.on_gpu_places(job)
            self._take_turn(job, on_gpu)
            running = [c for c in self.backend.jobs() if c["state"] in ("created", "running")]
            if on_gpu:
                if sum(1 for c in running if c["job"] in self.gpu_jobs) + 1 > self.gpu_limit:
                    self._refuse(job, f"capacité GPU atteinte ({self.gpu_limit} conteneurs NVENC)")
            else:
                extra = sum(w - 1 for jid, w in self.weights.items() if jid in self.active)
                if self._cpu_running(running) + extra + self.weight(job) > self.limit:
                    self._refuse(job, f"capacité atteinte ({self.limit} conteneurs)")
            if str(job.job_id) in self.active:
                raise HTTPException(status.HTTP_409_CONFLICT, "job déjà en cours")
            name = f"mam-ffmpeg-{str(job.job_id)[:8]}-{uuid.uuid4().hex[:6]}"
            container_id = self.backend.run(name, self.spec(job, command))
            self.active[str(job.job_id)] = container_id
            self.waiting.pop(str(job.waiter), None)
            if on_gpu:
                self.gpu_jobs.add(str(job.job_id))
            elif self.weight(job) > 1:
                self.weights[str(job.job_id)] = self.weight(job)
        log.info("conteneur FFmpeg démarré", extra={"event": "ffmpeg_container_started", "job": str(job.job_id),
                                                     "container": container_id[:12], "pool": "gpu" if on_gpu else "cpu"})
        return container_id

    def stream(self, job: JobIn, container_id: str):
        timeout = min(job.timeout_s, self.s.max_timeout)

        def kill() -> None:
            try:
                self.backend.kill(container_id)
            except Exception:
                log.warning("conteneur FFmpeg hors délai non arrêté : nouvel essai au prochain nettoyage", exc_info=True, extra={"event": "ffmpeg_container_kill_failed", "action": "si le message se répète : vérifier Docker sur le nœud"})

        dog = Watchdog(timeout, job.idle_timeout_s, kill, tick=self.tick)
        dog.thread.start()
        started = time.monotonic()
        result = {"event": "done", "exit_code": None, "timed_out": False, "timeout_reason": None, "error": None}
        try:
            yield json.dumps({"event": "started", "container": container_id[:12]}) + "\n"
            for line in self.backend.stdout_lines(container_id):
                pos = dog.feed(line)
                if pos is not None:
                    yield json.dumps({"event": "progress", "out_time_us": pos}) + "\n"
            code = self.backend.wait(container_id)
            dog.done.set()
            result["exit_code"] = code
            result["timed_out"] = dog.reason is not None
            result["timeout_reason"] = dog.reason
            if dog.reason:
                result["error"] = dog.message()
            elif code != 0:
                result["error"] = self.backend.stderr_tail(container_id).strip()[-500:] or f"ffmpeg code {code}"
            yield json.dumps(result) + "\n"
        finally:
            dog.done.set()
            timed_out = dog
            self.cleanup(str(job.job_id), container_id)
            log.info("conteneur FFmpeg terminé et supprimé", extra={
                "event": "ffmpeg_container_removed", "job": str(job.job_id), "container": container_id[:12],
                "exit_code": result["exit_code"], "timed_out": result["timed_out"] or timed_out.reason is not None,
                "timeout_reason": timed_out.reason,
                "seconds": round(time.monotonic() - started, 1)})

    def cleanup(self, job_id: str, container_id: str) -> None:
        # Suppression AVANT de cesser de le suivre : le nettoyage périodique ne le prend jamais pour un orphelin
        # pendant sa suppression (constaté : 404 / 409 « removal already in progress » en avertissement).
        try:
            self.backend.remove(container_id)   # force : arrête aussi un conteneur encore actif
        except Exception:
            log.warning("conteneur FFmpeg terminé non supprimé : le nettoyage périodique s'en chargera", exc_info=True, extra={"event": "ffmpeg_container_not_removed"})
        finally:
            # Docker lent : le verrou peut tarder. Attendu jusqu'au bout, sinon un job réussi passe pour interrompu, est refait,
            # puis refusé (« job déjà en cours ») faute d'avoir été oublié ici (test de charge du 25/12/2026).
            while True:
                try:
                    with self.lock:
                        self.active.pop(job_id, None)
                        self.weights.pop(job_id, None)
                        self.gpu_jobs.discard(job_id)
                    break
                except LockTimeout:
                    log.info("verrou du lanceur occupé (Docker lent) : fin du job enregistrée dès qu'il se libère")

    def stop_job(self, job_id: str) -> bool:
        with self.lock:
            container_id = self.active.get(job_id)
        found = False
        for c in self.backend.jobs():
            if c["job"] == job_id or c["id"] == container_id:
                found = True
                self.backend.remove(c["id"])
        return found

    def reap(self, startup: bool = False) -> int:
        """Supprime les conteneurs de jobs orphelins : au démarrage, tous ; ensuite, ceux qu'aucun flux ne
        suit plus et ceux qui dépassent la durée maximale."""
        with self.lock:
            tracked = set(self.active.values())
        jobs = self.backend.jobs()
        with self.lock:                      # relu après la liste : un job démarré entre-temps passait pour orphelin et était coupé
            tracked |= set(self.active.values())
        removed = 0
        now = time.time()
        for c in jobs:
            # Au démarrage, tous les conteneurs du processus précédent ; jamais un conteneur suivi par celui-ci (essai
            # GPU lancé pendant ce premier nettoyage).
            orphan = c["id"] not in tracked or now - c["created"] > self.s.max_timeout + 60
            if orphan:
                try:
                    self.backend.remove(c["id"])
                    removed += 1
                except Exception:
                    log.warning("conteneur FFmpeg orphelin non supprimé : nouvel essai au prochain nettoyage", exc_info=True, extra={"event": "ffmpeg_orphan_not_removed", "action": "si le message se répète : vérifier Docker sur le nœud"})
        if removed:
            log.warning("conteneurs FFmpeg orphelins supprimés (job interrompu ou worker arrêté) : jobs repris par la file", extra={"event": "ffmpeg_orphans_removed", "count": removed})
        return removed


# --- Application -------------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(_app):
    # En service (LAUNCHER_EAGER=1) : connexion à Docker et nettoyage des orphelins dès le démarrage.
    if os.environ.get("LAUNCHER_EAGER") == "1":
        get_launcher()
    yield


app = FastAPI(title="Theia — lanceur FFmpeg", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@lru_cache
def get_launcher() -> Launcher:
    launcher = Launcher(DockerBackend(), Settings())
    launcher.reap(startup=True)

    def periodic() -> None:
        while True:
            time.sleep(REAP_EVERY_SECONDS)
            try:
                launcher.reap()
            except Exception:
                log.warning("nettoyage périodique des conteneurs FFmpeg impossible (Docker injoignable ?) : nouvel essai dans 30 s", exc_info=True, extra={"event": "launcher_reap_failed", "action": "si le message se répète : vérifier le socket Docker du lanceur"})

    threading.Thread(target=periodic, name="reaper", daemon=True).start()
    return launcher


def authorized(authorization: Annotated[str | None, Header()] = None) -> None:
    token = Settings().token
    scheme, _, value = (authorization or "").partition(" ")
    # Fermé par défaut : sans jeton configuré, aucune requête n'est acceptée.
    if not token or scheme.lower() != "bearer" or not hmac.compare_digest(value.strip(), token):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "jeton du lanceur requis")


def _live_launcher() -> "Launcher | None":
    """Lanceur déjà créé (jamais créé ici : /health ne doit pas toucher Docker)."""
    return get_launcher() if get_launcher.cache_info().currsize else None


@app.get("/health")
async def health():
    """Sans fil de travail (async) : répond même si tous les fils sont pris ; en échec (503) si le verrou interne est
    tenu depuis plus de LOCK_STUCK_SECONDS — le lanceur ne peut alors plus rien lancer ni terminer."""
    launcher = _live_launcher()
    if launcher is not None:
        held = launcher.lock.held_for()
        if held > LOCK_STUCK_SECONDS:
            log.error("lanceur figé : verrou interne tenu depuis %d s, santé en échec (Swarm le remplacera)", held,
                      extra={"event": "launcher_lock_stuck", "seconds": round(held)})
            return JSONResponse({"status": "stuck", "lock_held_seconds": round(held)}, status_code=503)
    return {"status": "ok"}


@app.get("/capacity", dependencies=[Depends(authorized)])
def capacity(launcher: Annotated[Launcher, Depends(get_launcher)]) -> dict:
    running = [c for c in launcher.backend.jobs() if c["state"] in ("created", "running")]
    return {"effective_limit": launcher.limit, "absolute_max": ABSOLUTE_MAX, "configured": launcher.s.max_containers,
            "gpu_limit": launcher.gpu_limit, "gpu_configured": launcher.s.max_gpu_containers,
            "gpu_running": sum(1 for c in running if c["job"] in launcher.gpu_jobs),
            "running": len(running), "host_cpus": launcher.host_cpus, "host_memory": launcher.host_memory,
            "container_cpus": launcher.s.cpus, "container_cpus_burst": launcher.s.cpus_burst,
            "container_memory": launcher.s.memory}


@app.get("/nvenc", dependencies=[Depends(authorized)])
def nvenc(launcher: Annotated[Launcher, Depends(get_launcher)], refresh: bool = False) -> dict:
    return launcher.nvenc_status(refresh)


@app.get("/opencl", dependencies=[Depends(authorized)])
def opencl(launcher: Annotated[Launcher, Depends(get_launcher)], refresh: bool = False) -> dict:
    return launcher.opencl_status(refresh)


@app.get("/cuda", dependencies=[Depends(authorized)])
def cuda(launcher: Annotated[Launcher, Depends(get_launcher)], refresh: bool = False) -> dict:
    return launcher.cuda_status(refresh)


@app.get("/gpu", dependencies=[Depends(authorized)])
def gpu(launcher: Annotated[Launcher, Depends(get_launcher)]) -> dict:
    return {"gpus": launcher.gpu_usage()}


@app.post("/jobs", dependencies=[Depends(authorized)])
def run_job(job: JobIn, launcher: Annotated[Launcher, Depends(get_launcher)]) -> StreamingResponse:
    from requests.exceptions import ConnectionError as DockerDown, Timeout
    try:
        container_id = launcher.start(job)
    except (DockerDown, Timeout) as exc:
        # Docker n'a pas répondu à temps : passager, le job attend et revient (un 500 comptait comme un échec du traitement).
        # Conteneur créé malgré tout : suivi par personne, retiré au prochain nettoyage.
        log.warning("Docker trop lent : démarrage du job remis à plus tard", extra={"event": "launcher_docker_slow", "job": str(job.job_id),
                    "error": type(exc).__name__, "action": "si le message se répète : vérifier la charge et le disque du nœud"})
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Docker ne répond pas : nouvel essai") from None
    return StreamingResponse(launcher.stream(job, container_id), media_type="application/x-ndjson")


@app.delete("/jobs/{job_id}", dependencies=[Depends(authorized)], status_code=204)
def delete_job(job_id: uuid.UUID, launcher: Annotated[Launcher, Depends(get_launcher)]) -> None:
    if not launcher.stop_job(str(job_id)):
        raise HTTPException(404, "aucun conteneur pour ce job")


configure_logging("ffmpeg-launcher")


def serve(host: str = "0.0.0.0", port: int = 8090) -> None:
    """Écoute TCP (santé, Compose) et, si LAUNCHER_SOCKET est défini, sur un socket Unix : en Swarm à plusieurs nœuds
    FFmpeg, ce socket est posé dans un volume local au nœud, partagé avec le transcoder du même nœud. Le transcoder
    joint ainsi toujours le lanceur de SA machine (dont les conteneurs voient son volume de travail), jamais celui
    d'un autre nœud que le DNS du réseau overlay aurait pu lui donner."""
    import socket

    import uvicorn
    sockets = []
    tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    tcp.bind((host, port))
    sockets.append(tcp)
    path = os.environ.get("LAUNCHER_SOCKET", "").strip()
    if path:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path):                     # socket laissé par un arrêt brutal
            os.unlink(path)
        uds = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o117)                        # 0660 : même utilisateur (10001) que le transcoder
        try:
            uds.bind(path)
        finally:
            os.umask(old)
        sockets.append(uds)
        log.info("lanceur joignable par le socket local %s", path, extra={"event": "launcher_socket", "path": path})
    uvicorn.Server(uvicorn.Config(app, access_log=False, log_config=None)).run(sockets=sockets)


if __name__ == "__main__":
    serve()
