import os
import uuid

import fakeredis
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from mam.db import Base
from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, SearchOutbox
from mam.permissions import create_folder
from mam.queue import TaskQueue
from mam.search.index import MAPPING_VERSION, MAPPINGS, SETTINGS, SearchIndex, build_document
from mam.search.relay import relay_once
from mam.search.worker import SearchSync


class FakeES:
    """Sous-ensemble du client Elasticsearch utilisé, avec la sémantique des versions externes."""

    class _Indices:
        def __init__(self, es):
            self.es = es

        def exists_alias(self, name):
            return name in self.es.aliases

        def get_alias(self, name):
            return {self.es.aliases[name]: {"aliases": {name: {}}}}

        def create(self, index, settings, mappings, aliases):
            if index in self.es.created:
                return self.es._error(400)
            self.es.created[index] = {"settings": settings, "mappings": mappings}
            for alias in aliases:
                self.es.aliases[alias] = index

    def __init__(self):
        self.created, self.aliases, self.docs = {}, {}, {}
        self.ignore, self.down = set(), False
        self.indices = FakeES._Indices(self)

    def options(self, ignore_status=()):
        self.ignore = {ignore_status} if isinstance(ignore_status, int) else set(ignore_status)
        return self

    def _error(self, status):
        if status not in self.ignore:
            raise RuntimeError(f"HTTP {status}")

    def index(self, index, id, document, version, version_type):
        if self.down:
            raise ConnectionError("elasticsearch injoignable")
        assert version_type == "external_gte" and index == "mam-assets"
        current = self.docs.get(id)
        if current and current["version"] > version:
            return self._error(409)
        self.docs[id] = document

    def delete(self, index, id):
        if self.down:
            raise ConnectionError("elasticsearch injoignable")
        if id not in self.docs:
            return self._error(404)
        del self.docs[id]

    def ping(self):
        return not self.down


@pytest.fixture
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    queue = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 2, 60, 3600)
    es = FakeES()
    index = SearchIndex(es, "mam-assets")
    return Session, queue, es, index


def make_asset(Session, title="Interview de l'été", **kw):
    with Session() as s:
        root = create_folder(s, f"Racine-{uuid.uuid4().hex[:6]}", None)
        child = create_folder(s, "Projet", root)
        asset = Asset(title=title, filename="interview_ete.mp4", mime_type="video/mp4", size_bytes=10,
                      storage_key=str(uuid.uuid4()), folder=child, **kw)
        s.add(asset)
        s.commit()
        return asset.id, root.id, child.id


def pump(Session, queue, index):
    """Relais puis traitement de toutes les tâches « search »."""
    with Session() as s:
        relay_once(s, queue, 100)
    sync = SearchSync(Session, index, queue)
    while (task := queue.reserve("search", 0.05)) is not None:
        sync.handle(task)


# --- Index et documents ------------------------------------------------------------------------

def test_mapping_is_strict_and_french():
    assert MAPPINGS["dynamic"] == "strict"
    assert MAPPINGS["properties"]["title"]["analyzer"] == "fr_text"
    filters = SETTINGS["analysis"]["analyzer"]["fr_text"]["filter"]
    assert {"fr_elision", "asciifolding", "fr_stop", "fr_stemmer"} <= set(filters)
    assert SETTINGS["analysis"]["filter"]["fr_stemmer"]["language"] == "light_french"


def test_ensure_creates_versioned_index_and_alias_once(env):
    *_, es, index = env
    index.ensure()
    index.ensure()
    assert es.aliases == {"mam-assets": f"mam-assets-v{MAPPING_VERSION}"}
    assert es.created[f"mam-assets-v{MAPPING_VERSION}"]["mappings"] is MAPPINGS


def test_build_document_fields(env):
    Session, *_ = env
    asset_id, root_id, child_id = make_asset(Session, status=AssetStatus.INDEXED, duration_seconds=12.5,
                                             media_metadata={"detected_kind": "video", "streams": [
                                                 {"codec_type": "video", "width": 1920, "height": 1080}]})
    with Session() as s:
        asset = s.get(Asset, asset_id)
        s.add(Derivative(asset_id=asset_id, kind=DerivativeKind.THUMBNAIL, status=DerivativeStatus.READY,
                         format="jpeg", attempts=1, storage_key="t"))
        s.commit()
        s.refresh(asset)
        from mam.models import Folder
        doc = build_document(asset, s.get(Folder, asset.folder_id))
    assert doc["folder_path"] == [str(root_id), str(child_id)]
    assert (doc["width"], doc["height"], doc["detected_kind"], doc["media_type"]) == (1920, 1080, "video", "video")
    assert doc["derivatives_ready"] == ["thumbnail"] and doc["status"] == "indexed"
    assert set(doc) <= set(MAPPINGS["properties"])          # mapping strict : aucun champ inconnu
    assert "storage_key" not in doc                           # pas d'accès direct aux fichiers


# --- Relais outbox → file ----------------------------------------------------------------------

def test_relay_coalesces_and_deletes_rows(env):
    Session, queue, *_ = env
    asset_id, *_ = make_asset(Session)
    with Session() as s:
        s.get(Asset, asset_id).title = "Autre"
        s.commit()
        assert s.query(SearchOutbox).count() == 2
        assert relay_once(s, queue, 100) == 1
        assert s.query(SearchOutbox).count() == 0
    assert queue.stats("search")["pending"] == 1


def test_relay_keeps_rows_when_task_already_present(env):
    """Changement arrivé pendant une synchronisation en cours : il ne doit pas être perdu."""
    Session, queue, *_ = env
    asset_id, *_ = make_asset(Session)
    with Session() as s:
        relay_once(s, queue, 100)
    in_progress = queue.reserve("search", 0.1)
    with Session() as s:
        s.get(Asset, asset_id).title = "Modifié pendant la synchro"
        s.commit()
        assert relay_once(s, queue, 100) == 0
        assert s.query(SearchOutbox).count() == 1          # conservée
    queue.ack(in_progress)
    with Session() as s:
        assert relay_once(s, queue, 100) == 1
        assert s.query(SearchOutbox).count() == 0


def test_relay_rolls_back_when_redis_down(env, monkeypatch):
    Session, queue, *_ = env
    make_asset(Session)

    def down(*_):
        raise ConnectionError("redis")

    monkeypatch.setattr(queue, "enqueue", down)
    with Session() as s, pytest.raises(ConnectionError):
        relay_once(s, queue, 100)
    with Session() as s:
        assert s.query(SearchOutbox).count() == 1


# --- Synchronisation de bout en bout -----------------------------------------------------------

def test_create_update_delete_reach_index(env):
    Session, queue, es, index = env
    index.ensure()
    asset_id, *_ = make_asset(Session)
    pump(Session, queue, index)
    assert es.docs[str(asset_id)]["title"] == "Interview de l'été" and es.docs[str(asset_id)]["version"] == 1
    with Session() as s:
        s.get(Asset, asset_id).status = AssetStatus.INDEXED
        s.commit()
    pump(Session, queue, index)
    assert es.docs[str(asset_id)]["status"] == "indexed" and es.docs[str(asset_id)]["version"] == 2
    with Session() as s:
        s.delete(s.get(Asset, asset_id))
        s.commit()
    pump(Session, queue, index)
    assert str(asset_id) not in es.docs
    assert queue.stats("search") == {"pending": 0, "processing": 0, "failed": 0}


def test_older_version_never_overwrites(env):
    Session, queue, es, index = env
    asset_id, *_ = make_asset(Session)
    with Session() as s:
        asset = s.get(Asset, asset_id)
        old = build_document(asset, None)
        asset.title = "Récent"
        s.commit()
        s.refresh(asset)
        new = build_document(asset, None)
    index.upsert(new)
    index.upsert(old)                                          # rejoué en retard
    assert es.docs[str(asset_id)]["title"] == "Récent"
    index.upsert(new)                                          # même version : sans effet, sans erreur


def test_delete_missing_document_is_ok(env):
    *_, es, index = env
    index.delete(str(uuid.uuid4()))


def test_es_down_retries_then_failed_list(env):
    Session, queue, es, index = env
    asset_id, *_ = make_asset(Session)
    es.down = True
    pump(Session, queue, index)                                # 2 tentatives, puis abandon
    assert queue.stats("search")["failed"] == 1
    assert queue.failed("search")[0]["asset_id"] == str(asset_id)
    es.down = False                                            # un nouveau changement resynchronise
    with Session() as s:
        s.get(Asset, asset_id).title = "Après panne"
        s.commit()
    pump(Session, queue, index)
    assert es.docs[str(asset_id)]["title"] == "Après panne"


# --- Intégration réelle (facultative) ----------------------------------------------------------

@pytest.mark.skipif(not os.environ.get("TEST_ES_URL"), reason="TEST_ES_URL non défini")
def test_real_elasticsearch_french_analysis():
    from elasticsearch import Elasticsearch
    client = Elasticsearch(os.environ["TEST_ES_URL"], basic_auth=("elastic", os.environ.get("TEST_ES_PASSWORD", "")))
    alias = f"mam-test-{uuid.uuid4().hex[:8]}"
    index = SearchIndex(client, alias)
    try:
        index.ensure()
        tokens = [t["token"] for t in client.indices.analyze(
            index=index.index_name, analyzer="fr_text", text="L'été des Vidéos")["tokens"]]
        assert tokens == ["ete", "video"]
        doc = {"id": "a1", "title": "Interview de l'été", "filename": "x.mp4", "mime_type": "video/mp4",
               "media_type": "video", "status": "indexed", "size_bytes": 1, "folder_path": ["f"],
               "derivatives_ready": [], "version": 2}
        index.upsert(doc)
        index.upsert({**doc, "title": "ancien", "version": 1})
        client.indices.refresh(index=alias)
        hits = client.search(index=alias, query={"match": {"title": "ete"}})["hits"]["hits"]
        assert [h["_source"]["title"] for h in hits] == ["Interview de l'été"]
    finally:
        client.options(ignore_status=404).indices.delete(index=index.index_name)


def test_start_waits_for_elasticsearch_then_gives_up():
    """Elasticsearch en cours de redémarrage : attendre, au lieu de s'arrêter en boucle (retour en arrière par Swarm)."""
    from types import SimpleNamespace

    from elasticsearch import ApiError, ConnectionError as EsConnectionError

    from mam.search.worker import ensure_when_ready
    now = [0.0]
    wait = dict(timeout=60, pause=5, clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))

    def failing(*errors):
        left = list(errors)

        def ensure():
            if left:
                raise left.pop(0)
        return SimpleNamespace(ensure=ensure, left=left)
    api_error = lambda code: ApiError("x", SimpleNamespace(status=code), {})  # noqa: E731
    index = failing(EsConnectionError("absent"), api_error(503))
    ensure_when_ready(index, **wait)
    assert not index.left and now[0] == 10
    with pytest.raises(ApiError):                                         # erreur durable : pas d'attente
        ensure_when_ready(failing(api_error(400)), **wait)
    assert now[0] == 10
    with pytest.raises(EsConnectionError):                                # toujours absent : abandon
        ensure_when_ready(failing(*[EsConnectionError("absent")] * 50), **wait)
    assert now[0] == 70
