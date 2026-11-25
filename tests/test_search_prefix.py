"""Recherche par début de nom : comportement défini pour les espaces, la casse et les accents.

- Elasticsearch réel : TEST_ES_URL (et TEST_ES_PASSWORD) ; sinon ces tests sont ignorés.
- Repli SQL : SQLite (casse, espaces, ponctuation) et PostgreSQL réel pour les accents (TEST_DATABASE_URL).
"""
import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from mam.db import Base
from mam.models import Asset, AssetStatus
from mam.search.index import SearchIndex
from mam.search.query import SearchParams, build_es_query, fold, sql_search, words

# Titre, nom de fichier
CORPUS = {
    "reunion": ("Réunion équipe déploiement", "reunion_equipe.mp4"),
    "compte": ("Compte rendu de la réunion", "cr.mp4"),
    "interview": ("L'interview du maire", "itw-maire.mov"),
    "ete": ("Été 2026 — reportage", "ete2026.mp4"),
    "coeur": ("Cœur de ville", "coeur.mp4"),
    "comite": ("Ordre du jour", "réunion_comité-2026.mp4"),
    "videos": ("Les vidéos de l'été", "videos.mp4"),
}

# saisie → documents attendus (dans n'importe quel ordre, sauf si `first` est précisé)
CASES = [
    ("reu", {"reunion", "compte", "comite"}),                 # début de mot, titre ou nom de fichier
    ("Réunion", {"reunion", "compte", "comite"}),
    ("REUNION", {"reunion", "compte", "comite"}),              # casse indifférente
    ("reunion", {"reunion", "compte", "comite"}),              # accents indifférents
    ("réunion éq", {"reunion"}),                               # premiers mots, dernier mot partiel
    ("  réunion    équipe  ", {"reunion"}),                    # espaces multiples / en bord : ignorés
    ("réunion équipe déploiement", {"reunion"}),               # nom complet
    ("équipe", {"reunion"}),                                   # un mot du milieu est aussi trouvé
    ("eq reu", {"reunion"}),                                   # ordre des mots indifférent
    ("interv", {"interview"}),                                 # après une élision (L')
    ("l'interv", {"interview"}),                               # apostrophe = séparateur
    ("l’interview", {"interview"}),                            # apostrophe typographique
    ("ete 20", {"ete"}),                                       # « Été 2026 » sans accent, nombre partiel
    ("été — reportage", {"ete"}),                              # ponctuation ignorée
    ("coeur", {"coeur"}),                                      # ligature œ = oe
    ("cœur de", {"coeur"}),
    ("comite", {"comite"}),                                    # nom de fichier accentué, sans accent saisi
    ("ordre comité", {"comite"}),                              # un mot dans le titre, l'autre dans le nom
    ("vidéo", {"videos"}),                                     # racinisation française conservée
    ("xyz", set()),
    ("réunion xyz", set()),                                    # tous les mots sont requis
]


def test_fold_and_words():
    assert fold("  Réunion   ÉQUIPE ") == "reunion equipe"
    assert fold("Cœur") == "coeur" and fold("Ægis straße") == "aegis strasse"
    assert words("L’interview — Été_2026.mp4") == ["l", "interview", "ete", "2026", "mp4"]
    assert words("   ") == [] and words(None) == []


# --- Elasticsearch réel -------------------------------------------------------------------------

@pytest.fixture(scope="module")
def es_index():
    if not os.environ.get("TEST_ES_URL"):
        pytest.skip("TEST_ES_URL non défini")
    from elasticsearch import Elasticsearch
    client = Elasticsearch(os.environ["TEST_ES_URL"], basic_auth=("elastic", os.environ.get("TEST_ES_PASSWORD", "")))
    index = SearchIndex(client, f"mam-test-prefix-{uuid.uuid4().hex[:8]}")
    index.ensure()
    base = {"mime_type": "video/mp4", "media_type": "video", "status": "indexed", "size_bytes": 1,
            "derivatives_ready": [], "version": 1, "folder_id": "f", "folder_path": ["f"]}
    for i, (key, (title, filename)) in enumerate(CORPUS.items()):
        index.upsert({**base, "id": key, "title": title, "filename": filename,
                      "created_at": f"2026-01-{i + 1:02d}T00:00:00+00:00"})
    client.indices.refresh(index=index.alias)
    yield index, client
    client.options(ignore_status=404).indices.delete(index=index.index_name)


def es_ids(index, **params):
    ids, _ = index.search(build_es_query(SearchParams(limit=50, **params), None), 5000)
    return ids


@pytest.mark.parametrize("query,expected", CASES, ids=[c[0] for c in CASES])
def test_prefix_search_elasticsearch(es_index, query, expected):
    index, _ = es_index
    assert set(es_ids(index, q=query)) == expected


def test_names_starting_with_query_come_first(es_index):
    index, _ = es_index
    ids = es_ids(index, q="réunion")
    assert ids[0] == "reunion"            # « Réunion équipe… » avant « Compte rendu de la réunion »
    assert es_ids(index, q="compte r")[0] == "compte"


def test_title_and_filename_parameters_use_prefix_too(es_index):
    index, _ = es_index
    assert set(es_ids(index, title="reu")) == {"reunion", "compte"}       # titre seulement
    assert set(es_ids(index, filename="reu")) == {"reunion", "comite"}    # nom de fichier seulement


def test_filename_tokenizer_keeps_accented_words(es_index):
    """Correctif : sans UNICODE_CHARACTER_CLASS, « réunion » était découpé en « r » + « union »."""
    index, client = es_index
    tokens = [t["token"] for t in client.indices.analyze(index=index.alias, analyzer="filename",
                                                          text="réunion_comité-2026.mp4")["tokens"]]
    assert tokens == ["reunion", "comite", "2026", "mp4"]


# --- Repli SQL ----------------------------------------------------------------------------------

def _load(Session):
    with Session() as s:
        for i, (key, (title, filename)) in enumerate(CORPUS.items()):
            s.add(Asset(id=uuid.uuid5(uuid.NAMESPACE_URL, key), title=title, filename=filename, mime_type="video/mp4",
                        size_bytes=1, storage_key=f"o/{key}", status=AssetStatus.INDEXED))
        s.commit()


def _sql_keys(Session, **params):
    reverse = {uuid.uuid5(uuid.NAMESPACE_URL, k): k for k in CORPUS}
    with Session() as s:
        items, _ = sql_search(s, SearchParams(limit=50, **params), None)
        return {reverse[a.id] for a in items}


@pytest.fixture
def sqlite_session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    _load(Session)
    return Session


def test_sql_fallback_words_case_spaces_punctuation(sqlite_session):
    S = sqlite_session
    assert _sql_keys(S, q="interv") == {"interview"}
    assert _sql_keys(S, q="  ORDRE   du  ") == {"comite"}                  # casse (ASCII) et espaces
    assert _sql_keys(S, q="ordre 2026") == {"comite"}                      # mots dans le titre ou le nom
    assert _sql_keys(S, q="l’interview") == {"interview"}                  # apostrophe = séparateur
    assert _sql_keys(S, q="compte xyz") == set()                           # tous les mots requis
    assert _sql_keys(S, filename="itw") == {"interview"} and _sql_keys(S, title="itw") == set()


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL non défini")
def test_sql_fallback_ignores_accents_on_postgresql():
    schema = f"t_search_{uuid.uuid4().hex[:8]}"
    admin = create_engine(os.environ["TEST_DATABASE_URL"])
    with admin.begin() as c:
        c.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(os.environ["TEST_DATABASE_URL"], connect_args={"options": f"-csearch_path={schema}"})
    try:
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine, expire_on_commit=False)
        _load(Session)
        assert _sql_keys(Session, q="reunion equipe") == {"reunion"}
        assert _sql_keys(Session, q="RÉUNION") == {"reunion", "compte", "comite"}
        assert _sql_keys(Session, q="ete 2026") == {"ete"}
        assert _sql_keys(Session, q="coeur") == {"coeur"} and _sql_keys(Session, q="cœur") == {"coeur"}
        assert _sql_keys(Session, q="comite") == {"comite"}
    finally:
        engine.dispose()
        with admin.begin() as c:
            c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
