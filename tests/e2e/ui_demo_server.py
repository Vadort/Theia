"""Serveur de DÉMONSTRATION pour les tests de bout en bout de l'interface — JAMAIS en production.

Vraie API et vrais workers (ffprobe / FFmpeg) ; SQLite, fakeredis et stockage en mémoire remplacent
PostgreSQL, Redis et S3. Comptes de démonstration : contrib@, lecteur@demo.local (mot de passe
« demo-mot-de-passe »), créés au démarrage dans une base jetable. Aucun administrateur au départ :
le parcours e2e crée admin@demo.local par la page de configuration initiale, comme au premier démarrage.
Lancé par tests/e2e/run_ui_e2e.sh ; MAM_E2E_DIR = dossier de travail (base, vidéo d'exemple)."""
import os
from datetime import datetime, timezone
import sys
import threading
from pathlib import Path

import fakeredis
import uvicorn
from fastapi.responses import FileResponse
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from mam.api import deps
from mam.api.asset_routes import get_search_backend
from mam.api.main import app
from mam.auth import LoginLimiter, hash_password
from mam.db import Base
from mam.indexer.worker import Indexer
from mam.ingest.recorder import Recorder
from mam.api.storage_routes import require_mount
from mam.models import Storage
from mam.storages import MOUNTER_HEARTBEAT_KEY
from mam.storages.client import get_mounter_client
from mam.storages.files import RoutingStorage
from mam.storages.scanner import Scanner
from sqlalchemy import select
import time
from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, FolderGrant, FolderRole, User
from mam.permissions import create_folder
from mam.queue import TaskQueue, get_queue
from mam.storage import StorageError, get_storage
from mam.transcoder.ffmpeg import Profile
from mam.transcoder.nvenc import NvencDetector, detect_local
from mam.transcoder.worker import Transcoder

HERE = Path(os.environ["MAM_E2E_DIR"])
# Ingest SRT de démonstration : ports UDP locaux, poll rapide (lus par get_settings() à l'appel).
os.environ.update({"INGEST_PORT_MIN": "19600", "INGEST_PORT_MAX": "19603", "INGEST_WORK_ROOT": str(HERE / "ingest"),
                   "INGEST_POLL_SECONDS": "1", "INGEST_MIN_FREE_BYTES": str(1024 ** 2), "INGEST_PUBLIC_HOST": "127.0.0.1",
                   "STORAGE_MOUNT_ROOT": str(HERE / "storages"), "STORAGE_STABLE_SECONDS": "5",
                   # Annuaire AD/LDAP : clé de chiffrement d'essai (jamais en production), vérifications rapprochées.
                   "MAM_SECRET_KEY": "cle-de-demonstration-e2e-0123456789abcdef", "LDAP_POLL_SECONDS": "5",
                   # MXL (bêta) : racine avec deux domaines et des flux sans écrivain (page MXL, changement de domaine
                   # appliqué par le vrai service d'ingest ci-dessous).
                   "MXL_DOMAINS": str(HERE / "mxl")})
import json as _json  # noqa: E402
for _dom, _label, _flows in (("regie_1", "Régie démo 1", ["Caméra plateau"]), ("regie_2", "Régie démo 2", ["Caméra 2", "Son 2"])):
    for _i, _fl in enumerate(_flows):
        _fid = f"{_i:08d}-0000-4000-8000-{abs(hash(_dom)) % 10 ** 12:012d}"
        _fd = HERE / "mxl" / _dom / f"{_fid}.mxl-flow"
        _fd.mkdir(parents=True, exist_ok=True)
        _kind = "audio" if _fl.startswith("Son") else "video"
        (_fd / "flow_def.json").write_text(_json.dumps({"id": _fid, "label": _fl, "format": f"urn:x-nmos:format:{_kind}",
                                                        "media_type": "audio/float32" if _kind == "audio" else "video/v210",
                                                        "frame_width": 1920, "frame_height": 1080,
                                                        "grain_rate": {"numerator": 25, "denominator": 1}}))
        (_fd / "data").write_bytes(b"")
    (HERE / "mxl" / _dom / "domain_def.json").write_text(_json.dumps({"id": _dom, "label": _label}))
(HERE / "demo.db").unlink(missing_ok=True)
# Une connexion par session (comme PostgreSQL en production) ; SQLite sérialise les écritures.
engine = create_engine(f"sqlite:///{HERE / 'demo.db'}", connect_args={"check_same_thread": False, "timeout": 30})
Base.metadata.create_all(engine)
Session = sessionmaker(bind=engine, expire_on_commit=False)
lock = threading.Lock()


class MemoryStorage:
    def __init__(self):
        self.objects = {}

    def put(self, key, fileobj, content_type):
        self.objects[key] = fileobj.read()

    def download(self, key, fileobj):
        if key not in self.objects:
            raise StorageError("absent")
        fileobj.write(self.objects[key])

    def open(self, key, byte_range=None):
        from mam.storage import ObjectNotFound
        if key not in self.objects:
            raise ObjectNotFound(key)
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from conftest import open_range
        return open_range(self.objects[key], byte_range)

    def delete(self, key):
        self.objects.pop(key, None)

    def ping(self):
        pass


# Originaux indexés en place lus sur HERE/storages/<id> (montage SIMULÉ, voir plus bas).
storage = RoutingStorage(MemoryStorage(), str(HERE / "storages"), require_mount=False)
server = fakeredis.FakeServer()
queue = TaskQueue(fakeredis.FakeRedis(server=server, decode_responses=True), 2, 120, 3600)


def get_db():
    with Session() as s:
        yield s


app.dependency_overrides[deps.get_db] = get_db
app.dependency_overrides[get_storage] = lambda: storage
app.dependency_overrides[get_queue] = lambda: queue
app.dependency_overrides[deps.get_login_limiter] = lambda: LoginLimiter(queue.r, 5, 50, 900)
app.dependency_overrides[get_search_backend] = lambda: None
app.dependency_overrides[require_mount] = lambda: False


class DemoMounterClient:
    """Service de montage SIMULÉ : les identifiants ne sont conservés nulle part (démonstration)."""
    def put_credentials(self, *a):
        pass

    def delete_credentials(self, *a):
        pass

    def test(self, payload):
        """Test de connexion SIMULÉ : « nas.local » répond, tout autre serveur est injoignable."""
        if payload["host"] != "nas.local":
            return {"ok": False, "field": "host", "message": "serveur injoignable (adresse, pare-feu ou service SMB/NFS arrêté)"}
        if payload["options"].get("username") and not payload.get("password") and not payload.get("storage_id"):
            return {"ok": False, "field": "password", "message": "saisissez le mot de passe pour tester la connexion"}
        return {"ok": True, "message": "connexion réussie", "total_bytes": 4 * 1024 ** 4, "free_bytes": 3 * 1024 ** 4,
                "entries": 1, "writable": None if payload["read_only"] else True}


app.dependency_overrides[get_mounter_client] = lambda: DemoMounterClient()


@app.get("/e2e/sample.mp4", include_in_schema=False)
def sample():
    return FileResponse(HERE / "sample.mp4", media_type="video/mp4")


@app.get("/e2e/bars.mp4", include_in_schema=False)
def bars():
    """Mire légale (niveaux EBU R 103) avec son : livrable au profil PAD après transcodage."""
    return FileResponse(HERE / "bars.mp4", media_type="video/mp4")


# --- Données de DÉMONSTRATION ----------------------------------------------------------------
PASSWORD = "demo-mot-de-passe"
with Session() as s:
    root = create_folder(s, "Médias", None)
    news = create_folder(s, "Actualités", root)
    archives = create_folder(s, "Archives", root)
    create_folder(s, "À trier", news)  # cible du glisser-déposer (hérite de Modification pour contrib)
    people = {n: User(email=f"{n}@demo.local", password_hash=hash_password(PASSWORD), is_active=True,
                      is_admin=False) for n in ("contrib", "lecteur")}
    s.add_all(people.values())
    s.flush()
    s.add_all([FolderGrant(folder_id=news.id, user_id=people["contrib"].id, role=FolderRole.EDITOR),
               FolderGrant(folder_id=archives.id, user_id=people["contrib"].id, role=FolderRole.READER),  # cible refusée
               FolderGrant(folder_id=root.id, user_id=people["lecteur"].id, role=FolderRole.READER),
               FolderGrant(folder_id=archives.id, user_id=people["lecteur"].id, role=FolderRole.NONE)])
    # Média de DÉMONSTRATION dont les deux jobs ont échoué : sert au parcours « Jobs » (relance réelle).
    redo = Asset(title="Reportage à retraiter", filename="reportage.mp4", mime_type="video/mp4",
                 size_bytes=(HERE / "sample.mp4").stat().st_size, storage_key="originals/demo-retraiter",
                 folder_id=news.id, status=AssetStatus.INDEXED, duration_seconds=3.0,
                 media_metadata={"detected_kind": "video"})
    s.add(redo)
    s.flush()
    s.add_all([Derivative(asset_id=redo.id, kind=kind, status=DerivativeStatus.FAILED, format=fmt, attempts=3,
                          storage_key=f"derivatives/{redo.id}/{kind.value}.{fmt}",
                          error="échec simulé (données de démonstration)")
               for kind, fmt in ((DerivativeKind.THUMBNAIL, "jpg"), (DerivativeKind.PROXY, "mp4"))])
    storage.objects["originals/demo-retraiter"] = (HERE / "sample.mp4").read_bytes()
    s.commit()


def worker(name, handler):
    while True:
        task = queue.reserve(name, timeout=1)
        if task is not None:
            handler(task)


indexer = Indexer(Session, storage, queue)
transcoder = Transcoder(Session, storage, queue, Profile(threads=1, thumbnail_width=160, proxy_max_height=180), timeout=60,
                        live_idle_seconds=8, live_poll_seconds=0.5,
                        # NVENC réellement vérifié sur la machine (GPU NVIDIA) ; FFMPEG_NVENC=off force le mode actuel.
                        nvenc=NvencDetector(detect_local, mode=os.environ.get("FFMPEG_NVENC", "auto")))
threading.Thread(target=worker, args=("index", indexer.handle), daemon=True).start()
# Deux fils « derive » : un proxy en direct occupe le sien pendant toute la réception (comme une place FFmpeg).
for _ in range(2):
    threading.Thread(target=worker, args=("derive", transcoder.handle), daemon=True).start()
# File des proxys en direct (comme le transcoder en production) : sans elle, « Regarder en direct » n'apparaît jamais.
from mam.live import LIVE_QUEUE  # noqa: E402
threading.Thread(target=worker, args=(LIVE_QUEUE, transcoder.handle), daemon=True).start()
# Montage SIMULÉ des stockages SMB/NFS (le vrai service storage-mounter exige root et le noyau) : chaque
# stockage actif devient un dossier local contenant une vidéo de démonstration, puis l'état « monté ».
def demo_mounter():
    import shutil as _sh
    while True:
        with Session() as s:
            for st in s.scalars(select(Storage).where(Storage.enabled.is_(True), Storage.state != "mounted")):
                d = HERE / "storages" / str(st.id) / "Reportages"
                d.mkdir(parents=True, exist_ok=True)
                _sh.copy(HERE / "sample.mp4", d / "demo_plateau.mp4")
                os.utime(d / "demo_plateau.mp4", (time.time() - 3600, time.time() - 3600))
                st.state, st.mounted_revision, st.total_bytes, st.free_bytes = "mounted", st.revision, 10 * 1024 ** 3, 4 * 1024 ** 3
                # droits réellement constatés, comme le service de montage (fichier témoin sur le dossier local)
                from mam.storages.mounter import probe_access
                st.access, st.access_checked_at = probe_access(str(HERE / "storages" / str(st.id)), st.read_only), datetime.now(timezone.utc)
            s.commit()
        queue.r.set(MOUNTER_HEARTBEAT_KEY, str(time.time()))
        time.sleep(1)


threading.Thread(target=demo_mounter, daemon=True).start()
threading.Thread(target=Scanner(Session, queue, require_mount=False).run_forever, args=(threading.Event(), 1.0), daemon=True).start()
# Envois « Send to » vers les stockages de playout (fil du service transcoder en production).
# Profil PAD : FFmpeg et bmx réels (BMX_BIN_DIR si bmx n'est pas dans le PATH), analyse de toutes les images.
from mam.send import LocalTools, Sender  # noqa: E402
threading.Thread(target=Sender(Session, storage, queue, str(HERE / "storages"), require_mount=False,
                               tools=LocalTools(os.environ.get("BMX_BIN_DIR", "")), qc_fps=0, timeout=600, idle_timeout=120).run_forever,
                 args=(threading.Event(), 1.0), daemon=True).start()
# Service d'enregistrement réel (FFmpeg en écoute SRT), comme le service « ingest » de Compose.
threading.Thread(target=Recorder(Session, storage, queue).run_forever, args=(threading.Event(),), daemon=True).start()
# Synchronisation AD/LDAP (fil du worker indexer en production).
from mam.ldapsync.scheduler import LdapScheduler  # noqa: E402
threading.Thread(target=LdapScheduler(Session, queue.r).run_forever, args=(threading.Event(),), daemon=True).start()
# Moteur de workflows (service « workflow » en production).
from mam.workflows.engine import run_forever as run_workflows  # noqa: E402
threading.Thread(target=run_workflows, args=(Session, threading.Event(), 0.5), daemon=True).start()

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
