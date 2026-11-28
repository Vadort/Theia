"""Service `storage-mounter` : monte les stockages SMB/NFS déclarés dans Theia.

Seul composant privilégié de Theia (CAP_SYS_ADMIN, root dans son conteneur). Rôle volontairement étroit :
- toutes les STORAGE_POLL_SECONDS, lit la configuration voulue (table `storages`, sans secret) et monte,
  remonte (configuration modifiée) ou démonte sous STORAGE_MOUNT_ROOT/<id> ; ce dossier est partagé
  (propagation des montages) avec les autres services, qui le voient en lecture seule (ingest : écriture) ;
- vérifie que chaque montage répond (délai borné : un serveur tombé ne bloque pas le service) et écrit
  l'état, le message d'erreur compréhensible et l'espace libre ;
- API HTTP minimale, réservée au réseau interne et protégée par MOUNTER_TOKEN : dépôt et effacement des
  identifiants SMB, rangés dans son volume privé (fichier 0600 au format de mount.cifs). Ils ne passent ni
  par la base, ni par les journaux, ni par la ligne de commande (`credentials=<fichier>`).
Les options de montage sont construites par mam.storages.spec à partir de champs validés (nosuid, nodev,
noexec, lecture seule par défaut) : l'API de Theia ne transmet jamais d'option libre.
"""
import hmac
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from mam.config import get_settings
from mam.models import Storage
from mam.storages import MOUNTER_HEARTBEAT_KEY
from mam.storages.spec import MOUNT_GID, MOUNT_UID, SpecError, credentials_file_content, mount_command, validate

log = logging.getLogger("mam.storages.mounter")
MOUNT_TIMEOUT = 40
STAT_TIMEOUT = 10


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def explain(stderr: str, protocol: str) -> str:
    """Message compréhensible pour une erreur de montage (le détail technique est conservé à la suite)."""
    text = stderr.lower()
    hints = [
        (("permission denied", "access denied", "error(13)", "logon failure", "status_logon_failure"),
         "accès refusé : identifiants ou droits sur le partage incorrects"),
        (("no route to host", "host is down", "connection refused", "connection timed out", "timed out", "error(112)", "error(113)", "error(115)"),
         "serveur injoignable (adresse, pare-feu ou service SMB/NFS arrêté)"),
        (("no such file", "error(2)", "bad network name", "not found", "does not exist"),
         "partage ou chemin d'export introuvable sur le serveur" if protocol == "nfs" else "partage introuvable sur le serveur"),
        (("unknown filesystem type", "no such device"), "le noyau du serveur ne prend pas en charge ce protocole"),
        (("protocol not supported", "error(95)", "vers=", "operation not supported"), "version du protocole refusée par le serveur"),
        (("could not resolve", "name or service not known", "unable to find suitable address"), "nom du serveur introuvable (DNS)"),
        (("operation not permitted",), "montage refusé au service (droits du conteneur storage-mounter)"),
    ]
    detail = " ".join(stderr.split())[:300]
    for needles, hint in hints:
        if any(n in text for n in needles):
            return f"{hint} — {detail}" if detail else hint
    return f"échec du montage — {detail}" if detail else "échec du montage"


ACCESS_RECHECK_SECONDS = 3600
ACCESS_TIMEOUT = 20
# Droits réels pour l'utilisateur des services : liste du dossier, écriture d'un fichier témoin caché (ignoré par
# l'indexation), relecture, suppression. Exécuté sous l'utilisateur 10001 (le service de montage est root).
ACCESS_PROBE = """
import os, sys, uuid
path, read_only = sys.argv[1], sys.argv[2] == "1"
readable = writable = False
try:
    os.listdir(path)
    readable = True
except OSError:
    pass
if not read_only:
    probe = os.path.join(path, ".theia-access-" + uuid.uuid4().hex)
    try:
        with open(probe, "wb") as fh:
            fh.write(b"theia")
            fh.flush()
            os.fsync(fh.fileno())
        writable = True
        if readable:
            with open(probe, "rb") as fh:
                readable = fh.read() == b"theia"
    except OSError:
        pass
    finally:
        try:
            os.remove(probe)
        except OSError:
            pass
print("rw" if readable and writable else "ro" if readable else "wo" if writable else "none")
"""


def probe_access(path: str, read_only: bool) -> str | None:
    """rw | ro | wo | none, ou None si le stockage ne répond pas dans le délai (droits non confirmés)."""
    import sys
    as_service = {"user": MOUNT_UID, "group": MOUNT_GID} if os.geteuid() == 0 else {}
    try:
        out = subprocess.run([sys.executable, "-c", ACCESS_PROBE, path, "1" if read_only else "0"], capture_output=True,
                             text=True, timeout=ACCESS_TIMEOUT, check=False, **as_service)
    except (subprocess.TimeoutExpired, OSError):
        return None
    value = out.stdout.strip()
    return value if value in ("rw", "ro", "wo", "none") else None


def in_mount_table(path: str) -> bool:
    """Point de montage d'après la table du noyau (/proc/self/mounts), sans accéder au partage : un montage CIFS/NFS
    figé reste détecté (os.path.ismount, qui fait un stat, le croirait absent)."""
    target = os.path.normpath(path)
    try:
        with open("/proc/self/mounts", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) > 1 and parts[1].replace("\\040", " ") == target:
                    return True
    except OSError:
        return os.path.ismount(path)
    return False


def run_command(args: list[str], timeout: int) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        return p.returncode, (p.stderr or p.stdout or "").strip()
    except subprocess.TimeoutExpired:
        return 124, "connection timed out"


def statvfs_with_timeout(path: str, timeout: float = STAT_TIMEOUT) -> os.statvfs_result | None:
    """statvfs dans un fil : un serveur NFS/SMB qui ne répond plus ne bloque pas la supervision."""
    result: dict = {}

    def target():
        try:
            result["st"] = os.statvfs(path)
            os.listdir(path)                       # le partage répond vraiment
        except OSError as exc:
            result["error"] = exc
    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive() or "error" in result:
        return None
    return result["st"]


class TestIn(BaseModel):
    """Paramètres d'un stockage à tester, non enregistrés. Sans mot de passe, les identifiants déjà déposés
    pour `storage_id` sont utilisés (modification d'un stockage existant)."""
    protocol: str = Field(max_length=8)
    host: str = Field(max_length=253)
    share: str = Field(max_length=255)
    options: dict = Field(default_factory=dict)
    read_only: bool = True
    password: str | None = Field(None, max_length=256)
    storage_id: uuid.UUID | None = None


class Mounter:
    def __init__(self, session_factory, root: str, credentials_dir: str, runner: Callable = run_command,
                 is_mount: Callable[[str], bool] = in_mount_table, stat: Callable = statvfs_with_timeout,
                 redis=None, access_probe: Callable[[str, bool], str | None] = probe_access, clock=time.time):
        self.session = session_factory
        self.root = root
        self.credentials_dir = credentials_dir
        self.run = runner
        self.is_mount = is_mount
        self.stat = stat
        self.redis = redis
        self.access_probe = access_probe
        self.clock = clock
        # Un montage CIFS/NFS reste lié à l'espace de noms réseau du conteneur qui l'a créé : après un redémarrage de ce
        # service, les montages de l'instance précédente ne répondent plus. Au premier passage, tout est remonté.
        self.remount_inherited = True

    def target(self, storage_id: uuid.UUID) -> str:
        return os.path.join(self.root, str(storage_id))

    def credentials_path(self, storage_id: uuid.UUID) -> str:
        return os.path.join(self.credentials_dir, str(storage_id))

    # Identifiants -----------------------------------------------------------------------------------
    def save_credentials(self, storage_id: uuid.UUID, username: str, password: str, domain: str | None) -> None:
        content = credentials_file_content(username, password, domain)
        os.makedirs(self.credentials_dir, mode=0o700, exist_ok=True)
        path = self.credentials_path(storage_id)
        tmp = f"{path}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(content)
        os.replace(tmp, path)

    def delete_credentials(self, storage_id: uuid.UUID) -> bool:
        try:
            os.remove(self.credentials_path(storage_id))
            return True
        except FileNotFoundError:
            return False

    # Montages ---------------------------------------------------------------------------------------
    def _set(self, storage_id, **values) -> None:
        with self.session() as db:
            s = db.get(Storage, storage_id)
            if s is None:
                return
            if "state" in values and (values["state"] != s.state or values.get("state_message") != s.state_message):
                values["state_at"] = utcnow()
            for k, v in values.items():
                setattr(s, k, v)
            db.commit()

    def unmount(self, path: str) -> bool:
        if not self.is_mount(path):
            return True
        code, err = self.run(["umount", path], MOUNT_TIMEOUT)
        if code != 0:
            log.warning("démontage d'un stockage refusé (fichiers ouverts) : nouvel essai au prochain passage", extra={"event": "storage_unmount_deferred", "detail": err[:200]})
            code, err = self.run(["umount", "-l", path], MOUNT_TIMEOUT)
        return code == 0

    def mount(self, s: Storage) -> None:
        path = self.target(s.id)
        try:
            spec = validate(s.protocol, s.host, s.share, s.options, s.read_only)
        except SpecError as exc:                      # configuration modifiée hors de l'API
            self._set(s.id, state="error", state_message=f"configuration invalide : {exc}", mounted_revision=None)
            return
        creds = None
        if s.protocol == "smb" and s.options.get("username"):
            creds = self.credentials_path(s.id)
            if not os.path.exists(creds):
                self._set(s.id, state="error", state_message="identifiants SMB absents : les saisir à nouveau dans Theia",
                          mounted_revision=None)
                return
        if self.is_mount(path) and not self.unmount(path):
            self._set(s.id, state="error", state_message="ancien montage impossible à retirer (fichiers ouverts ?)")
            return
        try:
            os.makedirs(path, mode=0o755, exist_ok=True)
        except OSError as exc:                         # point de montage encore inaccessible (montage figé non retiré)
            self._set(s.id, state="error", state_message=f"point de montage inaccessible ({exc.strerror}) ; nouvel essai automatique",
                      mounted_revision=None)
            return
        code, err = self.run(mount_command(spec, path, creds), MOUNT_TIMEOUT)
        if code != 0:
            self._set(s.id, state="error", state_message=explain(err, s.protocol), mounted_revision=None,
                      total_bytes=None, free_bytes=None)
            log.error("montage du stockage en échec : ses médias sont inaccessibles et il n'est plus scanné", extra={"event": "storage_mount_failed", "action": "voir le message d'état dans le menu Stockage (identifiants, serveur, partage) et corriger la connexion", "storage_id": str(s.id), "protocol": s.protocol})
            return
        log.info("stockage monté", extra={"storage_id": str(s.id), "protocol": s.protocol, "read_only": s.read_only})
        self.check(s.id, s.revision)

    # Test de connexion -------------------------------------------------------------------------------
    def test(self, body: TestIn) -> dict:
        """Monte le partage dans un dossier temporaire PRIVÉ au service (hors de la racine partagée : rien n'est
        visible des autres services), vérifie la lecture (et l'écriture pour un stockage en écriture, par un
        fichier temporaire aussitôt effacé), puis démonte. Rien n'est enregistré, ni en base ni sur disque."""
        spec = validate(body.protocol, body.host, body.share, body.options, body.read_only)   # SpecError → 422
        work = tempfile.mkdtemp(prefix="mam-test-")
        target = os.path.join(work, "mnt")
        os.makedirs(target, mode=0o755)
        creds = None
        try:
            username = spec.options.get("username")
            if spec.protocol == "smb" and username:
                if body.password:
                    creds = os.path.join(work, "credentials")
                    fd = os.open(creds, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "w") as fh:
                        fh.write(credentials_file_content(username, body.password, spec.options.get("domain")))
                elif body.storage_id and os.path.exists(self.credentials_path(body.storage_id)):
                    creds = self.credentials_path(body.storage_id)
                else:
                    return {"ok": False, "field": "password", "message": "saisissez le mot de passe pour tester la connexion"}
            code, err = self.run(mount_command(spec, target, creds), MOUNT_TIMEOUT)
            if code != 0:
                return {"ok": False, "message": explain(err, spec.protocol)}
            try:
                st = self.stat(target)
                if st is None:
                    return {"ok": False, "message": "partage monté mais illisible ou sans réponse (droits du compte, serveur lent)"}
                try:
                    entries = sum(1 for n in os.listdir(target) if not n.startswith("."))
                except OSError:
                    entries = None
                out = {"ok": True, "message": "connexion réussie", "total_bytes": st.f_blocks * st.f_frsize,
                       "free_bytes": st.f_bavail * st.f_frsize, "entries": entries, "writable": None}
                if not spec.read_only:
                    probe = os.path.join(target, f".mam-test-{uuid.uuid4().hex}")
                    try:
                        with open(probe, "wb") as fh:
                            fh.write(b"mam")
                        os.remove(probe)
                        out["writable"] = True
                    except OSError as exc:
                        out.update(writable=False, ok=False,
                                   message=f"lecture possible mais écriture refusée ({exc.strerror}) : décochez « lecture "
                                           "et écriture » ou donnez le droit d'écriture au compte")
                return out
            finally:
                self.unmount(target)
        finally:
            shutil.rmtree(work, ignore_errors=True)    # identifiants temporaires effacés (jamais sur un montage)

    def _check_access(self, s: Storage, force: bool) -> None:
        """Droits réels mesurés au montage, puis toutes les heures ; jamais sur un stockage non monté (non confirmés)."""
        path = self.target(s.id)
        if not self.is_mount(path):
            if s.access is not None:
                self._set(s.id, access=None, access_checked_at=None)
            return
        last = s.access_checked_at.timestamp() if s.access_checked_at else None
        if not force and last is not None and self.clock() - last < ACCESS_RECHECK_SECONDS:
            return
        access = self.access_probe(path, s.read_only)
        self._set(s.id, access=access, access_checked_at=utcnow())
        if access != s.access:
            log.info("droits du stockage constatés", extra={"event": "storage_access_checked", "storage_id": str(s.id),
                                                            "access": access or "non confirmés"})

    def check(self, storage_id: uuid.UUID, revision: int) -> None:
        st = self.stat(self.target(storage_id))
        if st is None:
            # Montage figé (serveur redémarré, coupure réseau, session perdue) : remonté au passage suivant.
            self._set(storage_id, state="error", mounted_revision=None,
                      state_message="le stockage ne répond pas (serveur arrêté ou réseau coupé) ; nouvelle connexion automatique")
            return
        self._set(storage_id, state="mounted", state_message=None, mounted_revision=revision,
                  total_bytes=st.f_blocks * st.f_frsize, free_bytes=st.f_bavail * st.f_frsize)

    def reconcile(self) -> None:
        os.makedirs(self.root, exist_ok=True)
        with self.session() as db:
            storages = {s.id: s for s in db.scalars(select(Storage))}
            for s in storages.values():
                db.expunge(s)
        for s in storages.values():
            path = self.target(s.id)
            mounted = self.is_mount(path)
            if not s.enabled:
                if mounted:
                    self.unmount(path)
                if s.state != "unmounted" or s.access is not None:
                    self._set(s.id, state="unmounted", state_message=None, mounted_revision=None, access=None, access_checked_at=None)
                continue
            if mounted and s.mounted_revision == s.revision and not self.remount_inherited:
                self.check(s.id, s.revision)
                self._check_access(s, force=False)
            else:
                if mounted and self.remount_inherited:
                    log.info("montage hérité d'une instance précédente : remonté", extra={"event": "storage_remount_inherited",
                                                                                      "storage_id": str(s.id)})
                self.mount(s)
                self._check_access(s, force=True)
        self.remount_inherited = False
        # Montages et identifiants orphelins (stockage supprimé)
        for name in os.listdir(self.root):
            try:
                sid = uuid.UUID(name)
            except ValueError:
                continue
            if sid not in storages:
                path = self.target(sid)
                if self.unmount(path):
                    try:
                        os.rmdir(path)
                    except OSError:
                        pass
        if os.path.isdir(self.credentials_dir):
            for name in os.listdir(self.credentials_dir):
                try:
                    if uuid.UUID(name) not in storages:
                        os.remove(os.path.join(self.credentials_dir, name))
                except ValueError:
                    continue
        if self.redis is not None:
            try:
                self.redis.set(MOUNTER_HEARTBEAT_KEY, str(time.time()), ex=120)
            except Exception:
                log.warning("service de montage : battement de cœur non écrit (Redis injoignable) ; l'interface peut le signaler injoignable", extra={"event": "mounter_heartbeat_failed", "action": "si le message se répète : vérifier le service Redis"})

    def run_forever(self, stop: threading.Event, interval: float) -> None:
        while not stop.is_set():
            try:
                self.reconcile()
            except Exception:
                log.exception("supervision des montages impossible (PostgreSQL injoignable ?) ; nouvel essai", extra={"event": "mounter_loop_failed", "action": "si le message se répète : vérifier le service PostgreSQL"})
            stop.wait(interval)


# --- API interne ---------------------------------------------------------------------------------

class CredentialsIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    domain: str | None = Field(None, max_length=63)


_state: dict = {}


def get_mounter() -> Mounter:
    if "mounter" not in _state:
        from mam.db import get_session
        s = get_settings()
        _state["mounter"] = Mounter(get_session, s.storage_mount_root, s.mounter_credentials_dir)
    return _state["mounter"]


def require_token(authorization: Annotated[str | None, Header()] = None) -> None:
    expected = get_settings().mounter_token
    given = (authorization or "").removeprefix("Bearer ").strip()
    if not expected or not given or not hmac.compare_digest(given, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "jeton du service de montage requis")


@asynccontextmanager
async def lifespan(_app):  # pragma: no cover - conteneur
    stop = threading.Event()
    if os.environ.get("MOUNTER_EAGER") == "1":
        from mam.logs import configure_logging
        from mam.queue import get_queue
        configure_logging("storage-mounter")
        m = get_mounter()
        m.redis = get_queue().r
        threading.Thread(target=m.run_forever, args=(stop, get_settings().storage_poll_seconds), daemon=True,
                         name="mounter").start()
        log.info("service de montage démarré", extra={"root": m.root})
    yield
    stop.set()


app = FastAPI(title="Theia storage-mounter", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/test", dependencies=[Depends(require_token)])
def test_storage(body: TestIn, mounter: Annotated[Mounter, Depends(get_mounter)]) -> dict:
    try:
        return mounter.test(body)
    except SpecError as exc:
        return {"ok": False, "field": exc.field, "message": str(exc)}


@app.put("/credentials/{storage_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(require_token)])
def put_credentials(storage_id: uuid.UUID, body: CredentialsIn, mounter: Annotated[Mounter, Depends(get_mounter)]) -> Response:
    try:
        mounter.save_credentials(storage_id, body.username, body.password, body.domain)
    except SpecError as exc:
        raise HTTPException(422, str(exc)) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.delete("/credentials/{storage_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(require_token)])
def delete_credentials(storage_id: uuid.UUID, mounter: Annotated[Mounter, Depends(get_mounter)]) -> Response:
    mounter.delete_credentials(storage_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)



