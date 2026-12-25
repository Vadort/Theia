"""Recherche avancée (`where`) : lecture, requête Elasticsearch, résultats en SQL (SQLite et PostgreSQL)."""
from datetime import UTC, datetime

import pytest
from mam.metadata_fields import FieldDef
from mam.models import Asset, AssetStatus, Subclip
from mam.search.criteria import es_filters, parse_where
from mam.search.query import SearchParams, sql_search

DEFS = {f.key: f for f in (FieldDef("tags", "Mots-clés", "tags"), FieldDef("programme", "Émission", "text"),
                           FieldDef("statut", "Statut", "choice", ("Libre", "Restreint")), FieldDef("pad", "PAD", "bool"))}


def _asset(name, height=None, duration=None, size=1, fields=None, mime="video/mp4", day=1, streams=None):
    if streams is None:
        streams = [{"codec_type": "audio"}] + ([{"codec_type": "video", "height": height, "width": 10}] if height else [])
    return Asset(title=name, filename=f"{name}.mp4", mime_type=mime, size_bytes=size, storage_key=name, status=AssetStatus.INDEXED,
                 duration_seconds=duration, fields=fields, created_at=datetime(2026, 12, day, 12, tzinfo=UTC), media_metadata={"streams": streams})


def fill(session):
    hd = _asset("JT été", 1080, 60.4, 5000, {"programme": "JT 20h", "tags": ["Sport", "Une"], "pad": True, "shot_date": "2026-11-02"})
    items = [hd, _asset("uhd", 2160, 3600.0, 9000, {"statut": "Libre", "shot_date": "2026-11-05"}, day=2),
             _asset("son", None, 30.0, 10, mime="audio/wav", day=3), _asset("vide", streams={}, mime="application/pdf", day=4)]
    session.add_all(items)
    session.flush()
    clip = Subclip(asset_id=hd.id, title="c", tc_in=1, tc_out=2)
    session.add(clip)
    session.flush()
    session.add(sub := _asset("extrait", 1080, 10.0, 5000, day=5))
    sub.subclip_id = clip.id
    session.commit()


CASES = {
    "type:is:subclip": "extrait", "type:not:subclip": "JT été,son,uhd,vide", "type:is:audio": "son", "type:not:video": "son,vide",
    "status:not:indexed": "", "resolution:eq:1080": "JT été,extrait", "resolution:ne:1080": "uhd", "resolution:gt:1080": "uhd",
    "resolution:gte:1080": "JT été,extrait,uhd", "resolution:lt:2160": "JT été,extrait", "resolution:lte:1080;type:not:subclip": "JT été",
    "duration:eq:60": "JT été", "duration:gt:30": "JT été,uhd", "duration:lte:30": "extrait,son", "duration:ne:60": "extrait,son,uhd",
    "size:gt:5000": "uhd", "title:contains:jt": "JT été", "title:lacks:jt": "extrait,son,uhd,vide", "filename:contains:uhd": "uhd",
    "created:eq:2026-12-02": "uhd", "created:ne:2026-12-02": "JT été,extrait,son,vide", "created:gt:2026-12-03": "extrait,vide",
    "created:lte:2026-12-02": "JT été,uhd", "created:gte:2026-12-04T13:00:00+02:00": "extrait,vide", "created:lt:2026-12-02": "JT été",
    "shot_date:gte:2026-11-03": "uhd", "shot_date:ne:2026-11-02": "uhd", "programme:is:jt 20h": "JT été",
    "programme:not:JT 20h": "extrait,son,uhd,vide", "tag:is:sport": "JT été", "tag:not:sport": "extrait,son,uhd,vide",
    "f.statut:is:libre": "uhd", "f.statut:not:Libre": "JT été,extrait,son,vide", "f.pad:is:oui": "JT été",
    "f.pad:is:non": "extrait,son,uhd,vide", "f.pad:not:oui": "extrait,son,uhd,vide",
}


def check_all(session):
    wrong = {}
    for where, expected in CASES.items():
        items, total = sql_search(session, SearchParams(where=parse_where(where, DEFS)), None)
        got = ",".join(sorted(a.title for a in items))
        if got != expected or total != len(items):
            wrong[where] = got
    assert not wrong


def test_sql_results(ctx):
    with ctx[2]() as s:
        fill(s)
        check_all(s)


@pytest.mark.parametrize("bad, message", [
    ("couleur:is:rouge", "champ inconnu"), ("type:gt:video", "opérateur inconnu"), ("resolution:gt:", "valeur manquante"),
    ("resolution:gt:grand", "nombre attendu"), ("resolution:gt:nan", "nombre positif"), ("size:lt:-3", "nombre positif"),
    ("created:gt:hier", "date attendue"), ("status:is:perdu", "statut inconnu"), ("f.absent:is:x", "archivé"),
    ("f.statut:is:Autre", "liste de choix"), (";".join(["type:is:video"] * 21), "20 critères au plus"), ("title:contains:%00", "valeur invalide")])
def test_unreadable_criteria_are_explained(bad, message):
    with pytest.raises(ValueError, match=message):
        parse_where(bad, DEFS)


def test_project_and_mxf_types(ctx):
    """« Projet » : Premiere, After Effects et Resolve, sans les PDF ni les MXF ; un MXF est une vidéo."""
    from mam.mediatypes import mime_for
    with ctx[2]() as s:
        fill(s)
        s.add_all([_asset(n, streams={}, mime=mime_for(f"x.{n}")) for n in ("prproj", "aep", "aepx", "drp", "mxf")])
        s.commit()

        def got(where):
            return {a.title for a in sql_search(s, SearchParams(where=parse_where(where, DEFS)), None)[0]}
        assert got("type:is:project") == {"prproj", "aep", "aepx", "drp"}
        assert got("type:is:video") == {"JT été", "uhd", "extrait", "mxf"}
        assert got("type:not:project;type:not:video") == {"son", "vide"}
        assert {a.title for a in sql_search(s, SearchParams(type="project"), None)[0]} == {"prproj", "aep", "aepx", "drp"}
    assert es_filters(parse_where("type:is:project", DEFS)) == [{"terms": {"mime_type": [
        "application/x-premiere-project", "application/x-aftereffects-project", "application/x-davinci-resolve-project"]}}]


def test_elasticsearch_clauses():
    def es(where):
        return es_filters(parse_where(where, DEFS))
    assert es("") == [] and parse_where("title:contains:a%3Bb %25", DEFS)[0].value == "a;b %"
    assert es("type:not:subclip") == [{"bool": {"must_not": {"term": {"media_type": "subclip"}}}}]
    assert es("resolution:gt:1080") == [{"range": {"height": {"gt": 1080}}}]
    assert es("resolution:ne:1080") == [{"exists": {"field": "height"}}, {"bool": {"must_not": {"range": {"height": {"gte": 1080, "lte": 1080}}}}}]
    assert es("f.statut:not:libre") == [{"bool": {"must_not": {"term": {"meta_kv": "statut=Libre"}}}}]


def test_saved_search_keeps_the_criteria(ctx):
    from mam.search.saved import SavedSearchInvalid, clean_params, to_search_params
    assert clean_params({"where": "type:is:subclip"}) == {"where": "type:is:subclip"}
    with ctx[2]() as s:
        assert to_search_params(s, {"where": "resolution:gte:1080"}).where[0].value == 1080
        with pytest.raises(SavedSearchInvalid, match="recherche avancée"):
            to_search_params(s, {"where": "x:is:y"})
