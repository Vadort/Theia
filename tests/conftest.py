"""Fixture commune des tests de l'API : SQLite en mémoire, faux stockage, file fakeredis."""
import fakeredis
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from mam.api.deps import get_login_limiter
from mam.api.main import app, get_db
from mam.auth import LoginLimiter
from mam.db import Base
from mam.queue import TaskQueue, get_queue
from mam.storage import StorageError, get_storage


class FakeStorage:
    def __init__(self, fail=False):
        self.objects, self.fail = {}, fail

    def put(self, key, fileobj, content_type):
        if self.fail:
            raise StorageError("down")
        self.objects[key] = (fileobj.read(), content_type)

    def open(self, key, byte_range=None):
        from mam.storage import ObjectNotFound
        if self.fail:
            raise StorageError("down")
        if key not in self.objects:
            raise ObjectNotFound(key)
        return open_range(self.objects[key][0], byte_range)

    def delete(self, key):
        self.objects.pop(key, None)

    def ping(self):
        if self.fail:
            raise StorageError("down")


def open_range(data: bytes, byte_range):
    """Lecture partielle d'un objet en mémoire, comme S3 (tests et serveur de démonstration)."""
    import re as _re

    from mam.storage import RangeNotSatisfiable, StoredObject
    total = len(data)
    if not byte_range:
        return StoredObject(iter([data]), total, None, lambda: None)
    m = _re.fullmatch(r"bytes=(\d*)-(\d*)", byte_range)
    start, end = m.group(1), m.group(2)
    if start == "":
        start, end = max(total - int(end), 0), total - 1
    else:
        start, end = int(start), min(int(end) if end else total - 1, total - 1)
    if start >= total or start > end:
        raise RangeNotSatisfiable(byte_range)
    return StoredObject(iter([data[start:end + 1]]), end - start + 1, f"bytes {start}-{end}/{total}", lambda: None)


SETUP_SECRET_KEY = "cle-de-test-du-code-d-installation-0123456789"


@pytest.fixture
def setup_code(monkeypatch):
    """Clé MAM_SECRET_KEY d'essai et code d'installation correspondant (POST /setup)."""
    from mam.auth import setup_code as compute
    monkeypatch.setenv("MAM_SECRET_KEY", SETUP_SECRET_KEY)
    return compute()


@pytest.fixture
def file_sessions(tmp_path_factory):
    """Base dans un fichier, une connexion par session comme en production : l'enregistreur écrit depuis son propre fil, et
    la connexion unique de `ctx` (base en mémoire) laissait la session d'un fil annuler ou fermer la requête de l'autre."""
    from sqlalchemy.pool import NullPool
    engine = create_engine(f"sqlite:///{tmp_path_factory.mktemp('db')}/ingest.db", connect_args={"timeout": 30}, poolclass=NullPool)
    with engine.connect() as c:
        c.exec_driver_sql("PRAGMA journal_mode=WAL")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def ctx():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    with Session() as s:                # ligne de version des droits (créée par la migration 0037 en production)
        from mam.models import RightsVersion
        s.add(RightsVersion(id=1, version=0))
        s.commit()
    storage = FakeStorage()

    def db():
        with Session() as s:
            yield s

    app.dependency_overrides[get_db] = db
    queue = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 3, 60, 3600)
    from mam import rights_cache
    rights_cache.set_client(queue.r)   # cache des droits sur le même faux Valkey (invalidation testée)
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_queue] = lambda: queue
    from mam.api.asset_routes import get_search_backend
    app.dependency_overrides[get_search_backend] = lambda: None  # recherche SQL ; tests ES dédiés
    limiter = LoginLimiter(queue.r, max_account=3, max_ip=10, window=900)
    app.dependency_overrides[get_login_limiter] = lambda: limiter
    yield TestClient(app), storage, Session, queue
    app.dependency_overrides.clear()
    rights_cache.set_client(None)


@pytest.fixture
def auth_headers(ctx):
    """En-tête Authorization d'un utilisateur ordinaire connecté, `contributor` du dossier par défaut."""
    from mam.auth import hash_password
    from mam.models import FolderGrant, FolderRole, User
    from mam.permissions import default_folder

    client, _, Session, _ = ctx
    with Session() as s:
        user = User(email="tester@example.org", password_hash=hash_password("mot de passe de test"),
                    is_active=True, is_admin=False)
        s.add(user)
        s.flush()
        s.add(FolderGrant(folder_id=default_folder(s).id, user_id=user.id, role=FolderRole.CONTRIBUTOR))
        s.commit()
    r = client.post("/auth/login", json={"email": "tester@example.org", "password": "mot de passe de test"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}
