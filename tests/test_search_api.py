import os
import uuid

import pytest

from mam.api.asset_routes import get_search_backend
from mam.api.main import app
from mam.auth import hash_password
from mam.models import Asset, AssetStatus, FolderGrant, FolderRole, User
from mam.permissions import create_folder
from mam.search.index import SearchIndex
from mam.search.query import META_WORD_FIELDS, SearchParams, build_es_query

PASSWORD = "mot de passe solide"


class StubIndex(SearchIndex):
    """Index dont la recherche renvoie des identifiants choisis par le test, ou échoue."""

    def __init__(self):
        super().__init__(client=None, alias="mam-assets")
        self.ids, self.total, self.error, self.bodies = [], 0, None, []

    def search(self, body, timeout_ms):
        self.bodies.append(body)
        if self.error:
            raise self.error
        return self.ids, self.total


@pytest.fixture
def env(ctx):
    client, _, Session, _ = ctx
    with Session() as s:
        mine, other = create_folder(s, "Mien", None), create_folder(s, "Autre", None)
        alice = User(email="alice@example.org", password_hash=hash_password(PASSWORD), is_active=True)
        admin = User(email="admin@example.org", password_hash=hash_password(PASSWORD), is_active=True, is_admin=True)
        s.add_all([alice, admin])
        s.flush()
        s.add(FolderGrant(folder_id=mine.id, user_id=alice.id, role=FolderRole.READER))
        assets = {}
        for name, folder, title in (("a", mine, "Interview Marie"), ("b", mine, "Jingle été"),
                                    ("x", other, "Interview secrète")):
            assets[name] = Asset(title=title, filename=f"{name}.mp4", mime_type="video/mp4", size_bytes=1,
                                 storage_key=name, folder=folder, status=AssetStatus.INDEXED)
            s.add(assets[name])
        s.commit()
        ids = {k: str(v.id) for k, v in assets.items()} | {"mine": mine.id, "other": other.id}
    stub = StubIndex()
    app.dependency_overrides[get_search_backend] = lambda: stub

    def login(name):
        r = client.post("/auth/login", json={"email": f"{name}@example.org", "password": PASSWORD})
        return {"Authorization": f"Bearer {r.json()['access_token']}"}

    return client, stub, ids, login, Session


def test_elasticsearch_results_in_order_and_hydrated(env):
    client, stub, ids, login, _ = env
    stub.ids, stub.total = [ids["b"], ids["a"]], 2
    r = client.get("/assets", headers=login("alice"), params={"q": "été"})
    body = r.json()
    assert r.headers["X-Search-Backend"] == "elasticsearch" and "X-Search-Degraded" not in r.headers
    assert [a["title"] for a in body["items"]] == ["Jingle été", "Interview Marie"]   # ordre ES conservé
    assert (body["total"], body["backend"], body["degraded"]) == (2, "elasticsearch", False)


def test_rights_filter_sent_to_elasticsearch(env):
    client, stub, ids, login, _ = env
    client.get("/assets", headers=login("alice"))
    assert {"terms": {"folder_id": [str(ids["mine"])]}} in stub.bodies[-1]["query"]["bool"]["filter"]
    client.get("/assets", headers=login("admin"))
    assert not any("terms" in f for f in stub.bodies[-1]["query"]["bool"]["filter"])   # admin : aucun filtre


def test_stale_index_cannot_leak_or_show_deleted(env):
    """Même si l'index renvoyait un asset d'un autre dossier ou supprimé, l'API l'écarte."""
    client, stub, ids, login, _ = env
    stub.ids, stub.total = [ids["x"], str(uuid.uuid4()), ids["a"]], 3
    items = client.get("/assets", headers=login("alice")).json()["items"]
    assert [a["title"] for a in items] == ["Interview Marie"]


def test_fallback_sql_when_elasticsearch_down_and_circuit_breaker(env, monkeypatch):
    client, stub, ids, login, _ = env
    stub.error = ConnectionError("es down")
    alice = login("alice")
    r = client.get("/assets", headers=alice, params={"q": "terv"})          # sous-chaîne : sémantique SQL
    assert r.status_code == 200
    assert r.headers["X-Search-Backend"] == "postgres" and r.headers["X-Search-Degraded"] == "true"
    body = r.json()
    assert body["degraded"] is True and [a["title"] for a in body["items"]] == ["Interview Marie"]
    calls = len(stub.bodies)
    client.get("/assets", headers=alice)                                     # coupe-circuit : ES non rappelé
    assert len(stub.bodies) == calls
    stub.error, stub._down_until = None, 0                                   # délai écoulé, ES revenu
    assert client.get("/assets", headers=alice).json()["backend"] == "elasticsearch"


def test_postgres_backend_by_configuration_is_not_degraded(env):
    client, _, _, login, _ = env
    app.dependency_overrides[get_search_backend] = lambda: None
    r = client.get("/assets", headers=login("alice"))
    assert r.json()["backend"] == "postgres" and r.json()["degraded"] is False
    assert "X-Search-Degraded" not in r.headers


def test_no_readable_folder_skips_search(env, ctx):
    client, stub, _, _, Session = env
    with Session() as s:
        s.add(User(email="bob@example.org", password_hash=hash_password(PASSWORD), is_active=True))
        s.commit()
    r = client.post("/auth/login", json={"email": "bob@example.org", "password": PASSWORD})
    body = client.get("/assets", headers={"Authorization": f"Bearer {r.json()['access_token']}"}).json()
    assert body["items"] == [] and body["total"] == 0 and stub.bodies == []


def test_result_window_limit(env):
    client, _, _, login, _ = env
    assert client.get("/assets", headers=login("alice"), params={"offset": 9_990, "limit": 20}).status_code == 422


def test_sql_sorts(env):
    client, _, _, login, _ = env
    app.dependency_overrides[get_search_backend] = lambda: None
    alice = login("alice")
    titles = lambda sort: [a["title"] for a in client.get("/assets", headers=alice, params={"sort": sort}).json()["items"]]  # noqa: E731
    assert titles("title") == ["Interview Marie", "Jingle été"]
    assert set(titles("oldest")) == {"Interview Marie", "Jingle été"}
    assert client.get("/assets", headers=alice, params={"sort": "hasard"}).status_code == 422


def test_es_timeout_marks_fallback(env):
    class TimedOutClient:
        def options(self, **_):
            return self

        def search(self, **_):
            return {"timed_out": True, "hits": {"hits": [], "total": {"value": 0}}}

    index = SearchIndex(TimedOutClient(), "mam-assets")
    with pytest.raises(TimeoutError):
        index.search({}, 100)


# --- Requête Elasticsearch ---------------------------------------------------------------------

def test_build_es_query_filters_and_sort():
    folder = uuid.uuid4()
    body = build_es_query(SearchParams(q="interview été", type="video", status=AssetStatus.INDEXED,
                                       folder_id=folder, limit=10, offset=20), readable={folder})
    must, filters = body["query"]["bool"]["must"], body["query"]["bool"]["filter"]
    prefix, whole = must[0]["bool"]["should"]
    assert must[0]["bool"]["minimum_should_match"] == 1
    assert prefix["multi_match"] == {"query": "interview été", "type": "cross_fields",
                                     "fields": ["title.prefix^3", "filename.prefix"], "operator": "and"}
    assert whole["multi_match"]["fields"] == ["title^3", "filename", *META_WORD_FIELDS] and whole["multi_match"]["operator"] == "and"
    # bonus « le nom commence par », sur le texte normalisé (minuscules, sans accents)
    assert {"prefix": {"title.sort": {"value": "interview ete", "boost": 10.0}}} in body["query"]["bool"]["should"]
    assert {"bool": {"should": [{"term": {"media_type": "video"}}, {"term": {"mime_type": "application/mxf"}}],
                     "minimum_should_match": 1}} in filters and {"term": {"status": "indexed"}} in filters
    assert {"term": {"folder_id": str(folder)}} in filters
    assert body["sort"][0] == "_score" and body["sort"][-1] == {"id": "asc"}
    assert (body["from_"], body["size"]) == (20, 10)
    exact = build_es_query(SearchParams(type="Video/MP4"), None)
    assert {"term": {"mime_type": "video/mp4"}} in exact["query"]["bool"]["filter"]
    assert exact["sort"][0] == {"created_at": "desc"} and exact["query"]["bool"]["must"] == [{"match_all": {}}]
    assert "should" not in exact["query"]["bool"]
    blank = build_es_query(SearchParams(q="   "), None)                 # saisie vide = pas de filtre texte
    assert blank["query"]["bool"]["must"] == [{"match_all": {}}]


@pytest.mark.skipif(not os.environ.get("TEST_ES_URL"), reason="TEST_ES_URL non défini")
def test_real_elasticsearch_query():
    from elasticsearch import Elasticsearch
    client = Elasticsearch(os.environ["TEST_ES_URL"], basic_auth=("elastic", os.environ.get("TEST_ES_PASSWORD", "")))
    index = SearchIndex(client, f"mam-test-{uuid.uuid4().hex[:8]}")
    mine, other = uuid.uuid4(), uuid.uuid4()
    base = {"filename": "x.mp4", "mime_type": "video/mp4", "media_type": "video", "status": "indexed",
            "size_bytes": 1, "derivatives_ready": [], "version": 1, "created_at": "2026-01-01T00:00:00+00:00"}
    try:
        index.ensure()
        for i, (title, folder) in enumerate([("Les vidéos de l'été", mine), ("Vidéo secrète", other)]):
            index.upsert({**base, "id": f"d{i}", "title": title, "folder_id": str(folder),
                          "folder_path": [str(folder)]})
        client.indices.refresh(index=index.alias)
        ids, total = index.search(build_es_query(SearchParams(q="video ete"), {mine}), 2000)
        assert (ids, total) == (["d0"], 1)
    finally:
        client.options(ignore_status=404).indices.delete(index=index.index_name)


def test_advanced_search_parameter(env):
    client, stub, ids, login, _ = env
    h = login("alice")
    assert client.get("/assets", headers=h, params={"where": "type:not:subclip"}).status_code == 200
    assert {"bool": {"must_not": {"term": {"media_type": "subclip"}}}} in stub.bodies[-1]["query"]["bool"]["filter"]
    r = client.get("/assets", headers=h, params={"where": "resolution:gt:grand"})
    assert r.status_code == 422 and "nombre attendu" in r.text
