"""Injections SQL : chaque entrée qui atteint une requête (recherche, filtres, tri, pagination, titre stocké puis
recherché) est traitée comme une donnée. Aucune erreur 500, aucun résultat en trop, base intacte.
Base SQLite en mémoire (fixture ctx) : aucun risque pour une base réelle."""
import io

import pytest
from sqlalchemy import func, inspect, select

from mam.models import Asset, User
from mam.search.query import words

PAYLOADS = [
    "' OR '1'='1", "' OR 1=1 --", "\" OR \"\"=\"", "'; DROP TABLE assets; --", "x' UNION SELECT password_hash FROM users --",
    "%", "_", "\\", "%' OR title LIKE '%", "1; SELECT pg_sleep(5)", "' AND (SELECT COUNT(*) FROM users) > 0 --",
    "admin'--", "\x00", "' || (SELECT version()) || '",
]


@pytest.fixture(autouse=True)
def _logged_in(ctx, auth_headers):
    ctx[0].headers.update(auth_headers)


def _upload(client, title, name="clip.mp4"):
    r = client.post("/assets", data={"title": title}, files={"file": (name, io.BytesIO(b"abc"), "video/mp4")})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _ids(r):
    assert r.status_code == 200, r.text
    return sorted(a["id"] for a in r.json()["items"])


@pytest.mark.parametrize("payload", PAYLOADS)
@pytest.mark.parametrize("param", ["q", "title", "filename", "tag", "programme", "author", "location", "type"])
def test_search_parameters_are_data_not_sql(ctx, param, payload):
    """La charge ne trouve rien de plus que ses seuls mots (jamais tout par « OR 1=1 ») (règle documentée :
    la ponctuation sépare les mots ; « or » trouve « Reportage »). Jamais d'erreur SQL, jamais de table touchée."""
    client, _, Session, _ = ctx
    _upload(client, "Interview Marie")
    _upload(client, "Reportage")
    r = client.get("/assets", params={param: payload})
    assert r.status_code in (200, 422), r.text                       # jamais 500 (erreur SQL)
    if r.status_code == 200 and param in ("q", "title", "filename"):
        plain = " ".join(words(payload))
        assert set(_ids(r)) <= set(_ids(client.get("/assets", params={param: plain} if plain else {}))), (param, payload)
    elif r.status_code == 200:
        assert r.json()["total"] == 0, (param, payload)              # filtres exacts : aucune correspondance
    with Session() as s:                                             # base intacte
        assert {"assets", "users"} <= set(inspect(s.get_bind()).get_table_names())
        assert s.scalar(select(func.count()).select_from(Asset)) == 2


def test_hidden_assets_never_returned_by_payloads(ctx):
    """« ' OR '1'='1 » ne contourne pas le filtrage par droits : un asset d'un dossier non lisible reste invisible."""
    client, _, Session, _ = ctx
    from mam.permissions import create_folder
    with Session() as s:
        secret = create_folder(s, "Secret", None)                    # aucun droit pour l'utilisateur de test
        s.flush()
        s.add(Asset(title="Interview secrète", filename="s.mp4", mime_type="video/mp4", size_bytes=1,
                    storage_key="originals/s", folder_id=secret.id))
        s.commit()
    for payload in PAYLOADS + [""]:
        r = client.get("/assets", params={"q": payload} if payload else {})
        assert r.status_code == 200
        assert all(a["title"] != "Interview secrète" for a in r.json()["items"]), payload


@pytest.mark.parametrize("payload", ["title; DROP TABLE assets", "title DESC, (SELECT 1)", "id", "1"])
def test_sort_is_a_closed_list(ctx, payload):
    client = ctx[0]
    assert client.get("/assets", params={"sort": payload}).status_code == 422


@pytest.mark.parametrize("value", ["-1", "1 OR 1=1", "99999999999999999999"])
def test_pagination_is_typed(ctx, value):
    client = ctx[0]
    assert client.get("/assets", params={"offset": value}).status_code == 422


def test_like_wildcards_do_not_widen_search(ctx):
    """« % » n'est pas un joker LIKE (autoescape) : il ne trouve pas « tout ». (« _ » sépare les mots, règle documentée.)"""
    client = ctx[0]
    _upload(client, "abc")
    _upload(client, "zzz")
    assert client.get("/assets", params={"filename": "%"}).json()["total"] == 0   # « % » littéral, pas « tout »


def test_second_order_payload_stored_then_searched(ctx):
    """Titre malveillant stocké tel quel, puis réutilisé dans une recherche : donnée, jamais SQL."""
    client, _, Session, _ = ctx
    evil = "x'); DELETE FROM users; --"
    aid = _upload(client, evil)
    assert client.get(f"/assets/{aid}").json()["title"] == evil
    r = client.get("/assets", params={"q": evil})
    assert r.status_code == 200
    with Session() as s:
        assert s.scalar(select(func.count()).select_from(User)) >= 1


@pytest.mark.parametrize("payload", ["' OR '1'='1", "admin'--", "x\" OR \"1\"=\"1"])
def test_login_identifier_is_data(ctx, payload):
    client = ctx[0]
    client.headers.pop("Authorization", None)
    r = client.post("/auth/login", json={"email": payload, "password": "' OR '1'='1"})
    assert r.status_code in (401, 422, 429)
