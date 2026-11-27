"""Métadonnées descriptives : champs TV standards et schéma configurable.

- champs standards fournis, protégés (ni suppression, ni changement de clé ou de type) ;
- schéma géré par les administrateurs (création, modification, archivage, suppression, ordre) ;
- valeurs validées selon le type, champs obligatoires, champs archivés conservés ;
- droits : lecture avec Lecture seule, modification avec Modification, rien sur un dossier interdit ;
- indexation Elasticsearch (document, mapping strict) et recherche (filtres, repli SQL)."""
import pytest
from sqlalchemy import select

from mam.auth import hash_password
from mam.metadata_fields import BUILTIN, FieldDef, clean_value, es_fields, validate_values
from mam.models import Asset, AssetStatus, FolderGrant, FolderRole, MetadataField, SearchOutbox, User
from mam.permissions import create_folder
from mam.search.index import MAPPINGS, build_document
from mam.search.query import SearchParams, build_es_query, sql_search

PASSWORD = "mot-de-passe-solide-123"


@pytest.fixture
def world(ctx):
    """admin ; bob : Modification sur Projets, Lecture seule sur Archives, rien sur Direction (recherche : repli SQL,
    voir conftest)."""
    client, _, Session, _ = ctx
    with Session() as s:
        users = {n: User(email=f"{n}@example.org", password_hash=hash_password(PASSWORD), is_active=True, is_admin=n == "admin")
                 for n in ("admin", "bob")}
        s.add_all(users.values())
        s.flush()
        folders = {n: create_folder(s, n, None) for n in ("Projets", "Archives", "Direction")}
        s.add_all([FolderGrant(folder_id=folders["Projets"].id, user_id=users["bob"].id, role=FolderRole.EDITOR),
                   FolderGrant(folder_id=folders["Archives"].id, user_id=users["bob"].id, role=FolderRole.READER)])
        assets = {}
        for name, folder in (("p", "Projets"), ("a", "Archives"), ("d", "Direction")):
            a = Asset(title=f"média {name}", filename=f"{name}.mp4", mime_type="video/mp4", size_bytes=1,
                      storage_key=f"o/{name}", folder_id=folders[folder].id, status=AssetStatus.INDEXED)
            s.add(a)
            s.flush()
            assets[name] = a.id
        s.commit()

    def login(n):
        r = client.post("/auth/login", json={"email": f"{n}@example.org", "password": PASSWORD})
        return {"Authorization": f"Bearer {r.json()['access_token']}"}
    return client, Session, login, assets


def fields_of(client, h, **params):
    r = client.get("/metadata-fields", headers=h, params=params)
    assert r.status_code == 200, r.text
    return {f["key"]: f for f in r.json()}


def put_fields(client, h, aid, fields):
    return client.put(f"/assets/{aid}/fields", headers=h, json={"fields": fields})


def errors(r):
    return {d["loc"][-1]: d["msg"] for d in r.json()["detail"]}


# --- Champs TV standards --------------------------------------------------------------------------------

def test_standard_tv_fields_provided_and_protected(world):
    client, Session, login, _ = world
    h = login("admin")
    f = fields_of(client, h)
    assert list(f) == [k for k, *_ in BUILTIN]
    assert f["shot_date"]["type"] == "date" and f["tags"]["type"] == "tags" and all(x["builtin"] for x in f.values())
    did = f["description"]["id"]
    assert client.delete(f"/metadata-fields/{did}", headers=h).status_code == 409
    assert client.patch(f"/metadata-fields/{did}", headers=h, json={"type": "text"}).status_code == 409
    r = client.patch(f"/metadata-fields/{did}", headers=h, json={"label": "Résumé", "required": True})
    assert r.status_code == 200 and r.json()["label"] == "Résumé" and r.json()["required"] is True
    assert client.post("/metadata-fields", headers=h, json={"key": "tags", "label": "x", "type": "text"}).status_code == 409


# --- Schéma configurable --------------------------------------------------------------------------------

def test_admin_manages_custom_fields(world):
    client, Session, login, assets = world
    h = login("admin")
    r = client.post("/metadata-fields", headers=h, json={"key": "numero_sujet", "label": "N° de sujet", "type": "number",
                                                         "help": "  Numéro   du conducteur  "})
    assert r.status_code == 201 and r.json()["position"] > 6 and r.json()["help"] == "Numéro du conducteur"
    r = client.post("/metadata-fields", headers=h, json={"key": "statut_droits", "label": "Statut des droits", "type": "choice",
                                                         "choices": ["Libre", "Restreint", " Libre "]})
    assert r.status_code == 422 and "double" in errors(r)["choices"]
    r = client.post("/metadata-fields", headers=h, json={"key": "statut_droits", "label": "Statut des droits", "type": "choice",
                                                         "choices": ["Libre", "Restreint", "Interdit"], "required": True})
    choice = r.json()
    assert r.status_code == 201 and choice["choices"] == ["Libre", "Restreint", "Interdit"]
    for bad, field in (({"key": "Numéro", "label": "x", "type": "text"}, "key"), ({"key": "ok_key", "label": " ", "type": "text"}, "label"),
                       ({"key": "ok_key", "label": "x", "type": "choice"}, "choices"),
                       ({"key": "ok_key", "label": "x", "type": "text", "choices": ["a"]}, "choices")):
        r = client.post("/metadata-fields", headers=h, json=bad)
        assert r.status_code == 422 and field in errors(r), (bad, r.text)
    assert client.post("/metadata-fields", headers=h, json={"key": "x", "label": "x", "type": "date"}).status_code == 422  # clé trop courte
    # valeur utilisée : choix non supprimable, type non modifiable, champ non supprimable (archivage proposé)
    assert put_fields(client, h, assets["p"], {"statut_droits": "Restreint", "numero_sujet": "12"}).status_code == 200
    r = client.patch(f"/metadata-fields/{choice['id']}", headers=h, json={"choices": ["Libre", "Interdit"]})
    assert r.status_code == 409 and "Restreint" in errors(r)["choices"]
    assert client.patch(f"/metadata-fields/{choice['id']}", headers=h, json={"choices": ["Libre", "Restreint", "Interdit", "À vérifier"]}).status_code == 200
    num = fields_of(client, h)["numero_sujet"]
    assert num["used_by"] == 1
    assert client.patch(f"/metadata-fields/{num['id']}", headers=h, json={"type": "text"}).status_code == 409
    r = client.delete(f"/metadata-fields/{num['id']}", headers=h)
    assert r.status_code == 409 and "archivez" in r.json()["detail"]
    # archivage : masqué, valeurs conservées, index resynchronisé ; réactivation
    with Session() as s:
        s.execute(SearchOutbox.__table__.delete())
        s.commit()
    assert client.patch(f"/metadata-fields/{num['id']}", headers=h, json={"active": False}).status_code == 200
    assert "numero_sujet" not in fields_of(client, h) and "numero_sujet" in fields_of(client, h, include_archived=True)
    with Session() as s:
        assert [o.asset_id for o in s.scalars(select(SearchOutbox))] == [assets["p"]]
    assert put_fields(client, h, assets["p"], {"statut_droits": "Libre"}).json()["fields"] == {"numero_sujet": 12, "statut_droits": "Libre"}
    assert put_fields(client, h, assets["p"], {"numero_sujet": 3, "statut_droits": "Libre"}).status_code == 422   # archivé
    client.patch(f"/metadata-fields/{num['id']}", headers=h, json={"active": True, "position": 0})
    assert list(fields_of(client, h))[0] == "numero_sujet"
    # champ inutilisé : supprimable
    unused = client.post("/metadata-fields", headers=h, json={"key": "a_supprimer", "label": "x", "type": "text"}).json()
    assert client.delete(f"/metadata-fields/{unused['id']}", headers=h).status_code == 204


def test_only_admins_manage_schema_everyone_reads_it(world):
    client, Session, login, _ = world
    hb = login("bob")
    f = fields_of(client, hb)
    assert "description" in f and f["description"]["used_by"] is None             # compteurs réservés aux admins
    assert client.post("/metadata-fields", headers=hb, json={"key": "pirate", "label": "x", "type": "text"}).status_code == 403
    assert client.patch(f"/metadata-fields/{f['description']['id']}", headers=hb, json={"label": "x"}).status_code == 403
    assert client.get("/metadata-fields").status_code == 401


# --- Valeurs ---------------------------------------------------------------------------------------------

def test_values_validated_by_type():
    defs = {d.key: d for d in [FieldDef("n", "N", "number"), FieldDef("d", "D", "date"), FieldDef("c", "C", "choice", ("Libre", "Restreint")),
                               FieldDef("t", "T", "tags"), FieldDef("s", "S", "text"), FieldDef("l", "L", "textarea")]}
    assert clean_value(defs["n"], "3,5") == 3.5 and clean_value(defs["n"], 12.0) == 12 and clean_value(defs["n"], "1 200") == 1200
    for bad in ("abc", True, "inf", "1e20"):
        with pytest.raises(ValueError):
            clean_value(defs["n"], bad)
    assert clean_value(defs["d"], "2026-11-27") == "2026-11-27"
    for bad in ("27/11/2026", "2026-02-30", 20261127):
        with pytest.raises(ValueError):
            clean_value(defs["d"], bad)
    assert clean_value(defs["c"], "  restreint ") == "Restreint"
    with pytest.raises(ValueError):
        clean_value(defs["c"], "Autre")
    assert clean_value(defs["t"], "Sport, JT ,sport,, Économie") == ["Sport", "JT", "Économie"]
    with pytest.raises(ValueError):
        clean_value(defs["t"], [f"t{i}" for i in range(31)])
    assert clean_value(defs["s"], "  Paris   15e ") == "Paris 15e" and clean_value(defs["l"], "ligne 1\nligne 2 ") == "ligne 1\nligne 2"
    assert clean_value(defs["s"], "a\nb") == "a b"                       # texte court : une seule ligne
    for f, bad in ((defs["s"], "a\x07b"), (defs["s"], "x" * 501), (defs["l"], "x" * 5001), (defs["s"], 3)):
        with pytest.raises(ValueError):
            clean_value(f, bad)
    out, err = validate_values([FieldDef("s", "S", "text", required=True), FieldDef("old", "O", "text", active=False)],
                               {"s": " ", "inconnu": "x"}, {"old": "conservée", "s": "avant"})
    assert err == {"inconnu": "champ inconnu ou archivé", "s": "champ obligatoire"} and out == {"old": "conservée"}


def test_asset_values_saved_displayed_and_rights_enforced(world, caplog):
    client, Session, login, assets = world
    hb = login("bob")
    values = {"description": "Reportage sur la rentrée\nà Lyon", "tags": "Éducation, rentrée", "programme": "JT 20h",
              "author": "Camille Martin", "shot_date": "2026-09-01", "location": "Lyon", "rights": "France TV"}
    with caplog.at_level("INFO"):
        r = put_fields(client, hb, assets["p"], values)
    assert r.status_code == 200, r.text
    saved = r.json()["fields"]
    assert saved["tags"] == ["Éducation", "rentrée"] and saved["shot_date"] == "2026-09-01"
    assert client.get(f"/assets/{assets['p']}", headers=hb).json()["fields"] == saved
    assert not any("Camille" in rec.getMessage() or "Camille" in str(rec.__dict__) for rec in caplog.records)   # valeurs non journalisées
    # erreurs rattachées au champ
    r = put_fields(client, hb, assets["p"], {**values, "shot_date": "01/09/2026", "inconnu": "x"})
    assert r.status_code == 422 and set(errors(r)) == {"shot_date", "inconnu"}
    # vider un champ le retire ; enregistrer à l'identique ne change rien
    assert "rights" not in put_fields(client, hb, assets["p"], {**values, "rights": ""}).json()["fields"]
    # Lecture seule : lecture oui, modification non ; Interdit : rien
    assert client.get(f"/assets/{assets['a']}", headers=hb).json()["fields"] == {}
    assert put_fields(client, hb, assets["a"], {"programme": "JT"}).status_code == 403
    assert put_fields(client, hb, assets["d"], {"programme": "JT"}).status_code == 404
    with Session() as s:
        assert s.get(Asset, assets["a"]).fields is None and s.get(Asset, assets["d"]).fields is None


def test_required_fields_enforced_on_save_only(world):
    client, Session, login, assets = world
    h = login("admin")
    did = fields_of(client, h)["description"]["id"]
    client.patch(f"/metadata-fields/{did}", headers=h, json={"required": True})
    r = put_fields(client, h, assets["p"], {"programme": "JT"})
    assert r.status_code == 422 and errors(r) == {"description": "champ obligatoire"}
    assert put_fields(client, h, assets["p"], {"programme": "JT", "description": "ok"}).status_code == 200
    # un dépôt sans métadonnée reste possible (obligatoire = vérifié à l'enregistrement de la fiche)
    with Session() as s:
        assert s.get(Asset, assets["a"]).fields is None


# --- Recherche ------------------------------------------------------------------------------------------

def test_es_document_and_mapping_strict():
    defs = [FieldDef(k, label, t) for k, label, t, _ in BUILTIN] + [FieldDef("numero_sujet", "N°", "number"),
                                                                    FieldDef("statut", "S", "choice", ("Libre",)),
                                                                    FieldDef("old", "O", "text", active=False)]
    doc = es_fields({"description": "Sujet", "tags": ["Sport"], "programme": "JT 20h", "shot_date": "2026-09-01",
                     "numero_sujet": 12, "statut": "Libre", "old": "masqué"}, defs)
    assert doc["programme"] == "JT 20h" and doc["tags"] == ["Sport"] and doc["shot_date"] == "2026-09-01"
    assert doc["meta_kv"] == ["numero_sujet=12", "statut=Libre"] and doc["meta_text"] == ["Libre"]   # archivé : non indexé
    asset = Asset(title="t", filename="f.mp4", mime_type="video/mp4", size_bytes=1, storage_key="k", status=AssetStatus.INDEXED,
                  version=1, fields={"programme": "JT"})
    full = build_document(asset, None, defs)
    assert set(full) <= set(MAPPINGS["properties"])                       # mapping strict : aucun champ refusé


def test_es_query_uses_metadata_filters():
    from datetime import date
    p = SearchParams(q="rentrée", tag="Sport", programme="JT 20h", shot_from=date(2026, 9, 1), shot_to=date(2026, 9, 30),
                     fields=(("numero_sujet", "number", "12"), ("author", "text", "Camille Martin")))
    body = build_es_query(p, None)
    filters = body["query"]["bool"]["filter"]
    assert {"term": {"tags": "Sport"}} in filters and {"term": {"programme.keyword": "JT 20h"}} in filters
    assert {"range": {"shot_date": {"gte": "2026-09-01", "lte": "2026-09-30"}}} in filters
    assert {"term": {"meta_kv": "numero_sujet=12"}} in filters and {"term": {"author.keyword": "Camille Martin"}} in filters
    words = body["query"]["bool"]["must"][0]["bool"]["should"][1]["multi_match"]["fields"]
    assert "description" in words and "tags.text" in words and "meta_text" in words


def test_search_api_filters_with_sql_fallback(world):
    client, Session, login, assets = world
    h = login("admin")
    client.post("/metadata-fields", headers=h, json={"key": "statut", "label": "Statut", "type": "choice", "choices": ["Libre", "Restreint"]})
    put_fields(client, h, assets["p"], {"description": "La rentree scolaire a Lyon", "tags": "Education, Rentree",
                                        "programme": "JT 20h", "shot_date": "2026-09-01", "statut": "Libre"})
    put_fields(client, h, assets["a"], {"programme": "JT 13h", "shot_date": "2026-10-15", "tags": "Sport", "statut": "Restreint"})

    def titles(**params):
        r = client.get("/assets", headers=h, params=params)
        assert r.status_code == 200, r.text
        return sorted(i["title"] for i in r.json()["items"])
    assert titles(q="scolaire") == ["média p"]                           # q cherche dans la description
    assert titles(tag="education") == ["média p"] and titles(tag="educ") == []   # mot-clé exact, casse indifférente
    assert titles(programme="jt 13H") == ["média a"]
    assert titles(shot_from="2026-09-15") == ["média a"] and titles(shot_to="2026-09-01") == ["média p"]
    assert titles(field="statut=restreint") == ["média a"]
    assert titles(field=["statut=Libre", "programme=JT 20h"]) == ["média p"]
    assert client.get("/assets", headers=h, params={"field": "inconnu=x"}).status_code == 422
    assert client.get("/assets", headers=h, params={"field": "shot_date=demain"}).status_code == 422
    # droits : bob ne trouve pas un asset d'un dossier interdit par ses métadonnées
    put_fields(client, h, assets["d"], {"programme": "JT 20h"})
    r = client.get("/assets", headers=login("bob"), params={"programme": "JT 20h"})
    assert [i["title"] for i in r.json()["items"]] == ["média p"]


def test_sql_fallback_directly(ctx):
    _, _, Session, _ = ctx
    with Session() as s:
        folder = create_folder(s, "F", None)
        s.add(Asset(title="x", filename="x.mp4", mime_type="video/mp4", size_bytes=1, storage_key="k", folder_id=folder.id,
                    fields={"tags": ["Politique", "Europe"], "rights": "AFP"}))
        s.add(Asset(title="y", filename="y.mp4", mime_type="video/mp4", size_bytes=1, storage_key="k2", folder_id=folder.id))
        s.commit()
        items, total = sql_search(s, SearchParams(tag="europe"), None)
        assert [a.title for a in items] == ["x"] and total == 1
        items, _ = sql_search(s, SearchParams(q="afp", text_keys=("rights",)), None)
        assert [a.title for a in items] == ["x"]
        assert s.scalar(select(MetadataField.key).where(MetadataField.key == "rights")) == "rights"
