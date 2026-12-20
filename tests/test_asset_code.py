"""ID court des assets : 6 caractères A-Z et 0-9, unique, attribué à chaque création, recherchable (ES et repli SQL)."""
import io
import os
import re
import uuid

import pytest
from sqlalchemy.exc import IntegrityError

import mam.models as models
from mam.models import Asset, AssetStatus, FolderGrant, FolderRole, User, new_asset_code
from mam.permissions import create_folder, default_folder
from mam.search.index import MAPPINGS, SearchIndex, build_document
from mam.search.query import SearchParams, as_asset_code, as_partial_code, build_es_query, sql_search

CODE = re.compile(r"^[A-Z0-9]{6}$")


@pytest.fixture
def logged_in(ctx, auth_headers):
    ctx[0].headers.update(auth_headers)
    return ctx


def upload(client, title="Mon clip", name="clip.mp4"):
    return client.post("/assets", data={"title": title}, files={"file": (name, io.BytesIO(b"abc"), "video/mp4")})


def new_asset(s, key, **kw):
    a = Asset(title=kw.pop("title", key), filename=f"{key}.mp4", mime_type="video/mp4", size_bytes=1, storage_key=key,
              status=AssetStatus.INDEXED, **kw)
    s.add(a)
    s.flush()
    return a


def test_generator_format_and_alphabet():
    codes = [new_asset_code() for _ in range(2000)]
    assert all(CODE.match(c) for c in codes)
    assert set("".join(codes)) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
    assert len(set(codes)) > 1990          # aléatoire (36⁶ possibilités)


def test_upload_gives_a_code_shown_by_the_api(logged_in):
    client, _, Session, _ = logged_in
    first, second = upload(client).json(), upload(client, title="Autre").json()
    assert CODE.match(first["code"]) and CODE.match(second["code"]) and first["code"] != second["code"]
    assert client.get(f"/assets/{first['id']}").json()["code"] == first["code"]
    with Session() as s:
        assert s.get(Asset, uuid.UUID(first["id"])).code == first["code"]


def test_every_creation_path_gets_a_code(ctx):
    """Attribution au niveau du modèle : watchfolder, stockages et ingest créent des Asset sans code."""
    _, _, Session, _ = ctx
    with Session() as s:
        a = new_asset(s, "ingest", folder=default_folder(s))
        s.commit()
        assert CODE.match(a.code)


def test_code_kept_when_asset_changes(ctx):
    _, _, Session, _ = ctx
    with Session() as s:
        a = new_asset(s, "k", folder=default_folder(s))
        s.commit()
        code = a.code
        a.title = "Nouveau titre"
        s.commit()
        assert s.get(Asset, a.id).code == code


def test_collision_draws_again(ctx, monkeypatch):
    _, _, Session, _ = ctx
    with Session() as s:
        new_asset(s, "a", folder=default_folder(s), code="AAAAAA")
        s.commit()
        draws = iter(["AAAAAA", "AAAAAA", "BBBBB2"])
        monkeypatch.setattr(models, "new_asset_code", lambda: next(draws))
        b = new_asset(s, "b", folder=default_folder(s))
        assert b.code == "BBBBB2"


def test_duplicate_code_refused_by_the_database(ctx):
    _, _, Session, _ = ctx
    with Session() as s:
        new_asset(s, "a", folder=default_folder(s), code="ZZ99ZZ")
        s.commit()
        with pytest.raises(IntegrityError):
            new_asset(s, "b", folder=default_folder(s), code="ZZ99ZZ")


@pytest.mark.parametrize("text, expected", [
    ("AB12CD", "AB12CD"), ("ab12cd", "AB12CD"), ("  Ab12cD ", "AB12CD"), ("123456", "123456"),
    ("AB12C", None), ("AB12CDE", None), ("AB 12C", None), ("AB-12C", None), ("ÉB12CD", None), ("", None), (None, None)])
def test_what_counts_as_a_code(text, expected):
    assert as_asset_code(text) == expected


def test_es_query_matches_code_only_for_q():
    clause = {"term": {"code": {"value": "AB12CD", "boost": 100.0}}}
    q = build_es_query(SearchParams(q=" ab12cd "), None)["query"]["bool"]["must"][0]["bool"]["should"]
    assert clause in q
    for p in (SearchParams(title="ab12cd"), SearchParams(filename="ab12cd"), SearchParams(q="interview marie"),
              SearchParams(q="reu"), SearchParams(q="ab"), SearchParams(q="k5l 5wp")):
        assert "'code'" not in str(build_es_query(p, None))


@pytest.mark.parametrize("text, expected", [
    ("K5L", "K5L"), ("k5l5", "K5L5"), (" L5WP ", "L5WP"), ("5L5WP", "5L5WP"), ("JOUR", "JOUR"),
    ("reu", None), ("K5", None), ("K5L5WP", None), ("K5 L5", None), ("K5-L", None), ("", None), (None, None)])
def test_what_counts_as_a_partial_code(text, expected):
    assert as_partial_code(text) == expected


def test_es_query_matches_partial_code_anywhere():
    should = build_es_query(SearchParams(q=" 5l5w "), None)["query"]["bool"]["must"][0]["bool"]["should"]
    assert {"wildcard": {"code": {"value": "*5l5w*", "boost": 20.0, "case_insensitive": True}}} in should
    assert not any("term" in c and "code" in c["term"] for c in should)       # l'ID exact n'est pas cherché


def test_document_and_mapping_carry_the_code(ctx):
    _, _, Session, _ = ctx
    with Session() as s:
        a = new_asset(s, "d", folder=default_folder(s))
        s.commit()
        assert build_document(a, a.folder)["code"] == a.code
    assert MAPPINGS["properties"]["code"] == {"type": "keyword", "normalizer": "lower_ascii"}


def test_sql_search_by_code_case_insensitive_and_exact(ctx):
    _, _, Session, _ = ctx
    with Session() as s:
        folder = default_folder(s)
        target = new_asset(s, "t", folder=folder, title="Journal", code="QX7P2M")
        new_asset(s, "o", folder=folder, title="Autre")
        named = new_asset(s, "n", folder=folder, title="qx7p2m rushes")   # nom égal à l'ID : trouvé aussi
        s.commit()
        for q in ("QX7P2M", "qx7p2m", " Qx7P2m "):
            items, total = sql_search(s, SearchParams(q=q), None)
            assert {a.id for a in items} == {target.id, named.id} and total == 2
        for q in ("QX7P2", "x7p", "7P2M", " p2m "):                       # ID partiel, à toute position
            items, _ = sql_search(s, SearchParams(q=q), None)
            assert {a.id for a in items} == {target.id, named.id}, q
        assert sql_search(s, SearchParams(q="qxp"), None)[0] == []         # pas dans l'ID (ni dans un nom)


def test_code_search_respects_folder_rights(ctx):
    """Un ID connu ne donne pas accès : l'asset d'un dossier interdit reste introuvable."""
    client, _, Session, _ = ctx
    from mam.auth import hash_password
    with Session() as s:
        mine, other = create_folder(s, "Mien", None), create_folder(s, "Interdit", None)
        user = User(email="reader@example.org", password_hash=hash_password("mot de passe solide"), is_active=True)
        s.add(user)
        s.flush()
        s.add(FolderGrant(folder_id=mine.id, user_id=user.id, role=FolderRole.READER))
        new_asset(s, "visible", folder=mine, code="VIS111")
        new_asset(s, "cache", folder=other, code="HID222")
        s.commit()
    token = client.post("/auth/login", json={"email": "reader@example.org", "password": "mot de passe solide"}).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert [i["code"] for i in client.get("/assets", params={"q": "vis111"}, headers=headers).json()["items"]] == ["VIS111"]
    assert client.get("/assets", params={"q": "HID222"}, headers=headers).json()["items"] == []


@pytest.mark.skipif(not os.environ.get("TEST_ES_URL"), reason="TEST_ES_URL non défini")
def test_real_elasticsearch_finds_code_first():
    from elasticsearch import Elasticsearch
    client = Elasticsearch(os.environ["TEST_ES_URL"], basic_auth=("elastic", os.environ.get("TEST_ES_PASSWORD", "")))
    index = SearchIndex(client, f"mam-test-{uuid.uuid4().hex[:8]}")
    folder = str(uuid.uuid4())
    base = {"filename": "x.mp4", "mime_type": "video/mp4", "media_type": "video", "status": "indexed", "size_bytes": 1,
            "derivatives_ready": [], "version": 1, "created_at": "2026-01-01T00:00:00+00:00", "folder_id": folder,
            "folder_path": [folder]}
    try:
        index.ensure()
        index.upsert({**base, "id": "named", "code": "AAAAA1", "title": "K8M3QZ rushes"})
        index.upsert({**base, "id": "coded", "code": "K8M3QZ", "title": "Journal de 20 h"})
        index.upsert({**base, "id": "other", "code": "BBBBB2", "title": "Autre"})
        client.indices.refresh(index=index.alias)
        ids, total = index.search(build_es_query(SearchParams(q="k8m3qz"), {uuid.UUID(folder)}), 2000)
        assert ids[0] == "coded" and set(ids) == {"coded", "named"} and total == 2
        ids, _ = index.search(build_es_query(SearchParams(q="K8M3Q"), None), 2000)   # ID partiel : l'ID d'abord
        assert ids[0] == "coded" and set(ids) == {"coded", "named"}
        assert index.search(build_es_query(SearchParams(q="m3qz"), None), 2000)[0] == ["coded"]   # fin de l'ID
    finally:
        client.options(ignore_status=404).indices.delete(index=index.index_name)
