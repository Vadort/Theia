"""GET /folders : ETag tiré de la version des droits (304 sans relire les dossiers si rien n'a changé ; toute
modification de dossier ou de droit change l'ETag) ; compression gzip des réponses, jamais des médias."""
import gzip

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from mam.auth import hash_password
from mam.models import Folder, FolderGrant, FolderRole, User
from mam.permissions import create_folder, default_folder

PASSWORD = "mot de passe solide"


@pytest.fixture
def world(ctx):
    client, _, Session, _ = ctx
    with Session() as s:
        media = default_folder(s)
        news = create_folder(s, "Info", None)
        users = [User(email=f"{n}@example.org", password_hash=hash_password(PASSWORD), is_active=True) for n in ("a", "b")]
        admin = User(email="admin@example.org", password_hash=hash_password(PASSWORD), is_active=True, is_admin=True)
        s.add_all([*users, admin])
        s.flush()
        for u in users:
            s.add(FolderGrant(folder_id=media.id, user_id=u.id, role=FolderRole.READER))
        s.add(FolderGrant(folder_id=news.id, user_id=users[0].id, role=FolderRole.EDITOR))
        s.commit()
        ids = {"media": media.id, "news": news.id, "a": users[0].id}
    return client, Session, ids


def login(client, email):
    r = client.post("/auth/login", json={"email": email, "password": PASSWORD})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def get(client, headers, etag=None):
    return client.get("/folders", headers={**headers, **({"If-None-Match": etag} if etag else {})})


def test_unchanged_tree_returns_304_without_reading_folders(world):
    client, _, _ = world
    h = login(client, "a@example.org")
    r = get(client, h)
    assert r.status_code == 200 and len(r.json()) == 2
    etag = r.headers["etag"]
    assert etag.startswith('W/"folders-') and "private" in r.headers["cache-control"]
    statements = []
    listener = lambda _c, _cur, statement, *_a: statements.append(statement)  # noqa: E731
    event.listen(Engine, "before_cursor_execute", listener)
    try:
        r = get(client, h, etag)
    finally:
        event.remove(Engine, "before_cursor_execute", listener)
    assert r.status_code == 304 and r.content == b"" and r.headers["etag"] == etag
    assert not [q for q in statements if "folder" in q.lower() and "rights_version" not in q.lower()]
    assert get(client, h, f'W/"autre", {etag}').status_code == 304   # liste d'ETags (If-None-Match)


def test_etag_is_per_principal(world):
    client, _, _ = world
    ha, hb = login(client, "a@example.org"), login(client, "b@example.org")
    etag_a = get(client, ha).headers["etag"]
    assert get(client, hb, etag_a).status_code == 200          # jamais l'arborescence d'un autre compte
    assert get(client, hb).headers["etag"] != etag_a


@pytest.mark.parametrize("change", ["create", "rename", "grant_removed"])
def test_any_folder_or_right_change_invalidates(world, change):
    client, Session, ids = world
    h, ha = login(client, "admin@example.org"), login(client, "a@example.org")
    etag = get(client, ha).headers["etag"]
    if change == "create":
        assert client.post("/folders", headers=h, json={"name": "Sport", "parent_id": None}).status_code in (200, 201)
    elif change == "rename":
        assert client.patch(f"/folders/{ids['news']}", headers=h, json={"name": "Actualités"}).status_code == 200
    else:
        with Session() as s:
            s.query(FolderGrant).filter_by(folder_id=ids["news"], user_id=ids["a"]).delete()
            s.commit()
    r = get(client, ha, etag)
    assert r.status_code == 200 and r.headers["etag"] != etag
    names = {f["name"] for f in r.json()}
    if change == "rename":
        assert "Actualités" in names
    if change == "grant_removed":
        assert "Info" not in names


def test_login_does_not_change_etag(world):
    client, _, _ = world
    etag = get(client, login(client, "a@example.org")).headers["etag"]
    h2 = login(client, "a@example.org")                         # last_login_at mis à jour
    assert get(client, h2, etag).status_code == 304


def test_large_json_is_gzipped(world):
    client, Session, _ = world
    with Session() as s:
        parent = s.query(Folder).filter_by(name="Info").one()
        for i in range(60):
            create_folder(s, f"Info/Sous-dossier numéro {i:03d}", parent)
        s.commit()
    h = login(client, "admin@example.org")
    r = client.get("/folders", headers={**h, "Accept-Encoding": "gzip"})
    assert r.status_code == 200 and r.headers.get("content-encoding") == "gzip"
    assert len(r.json()) >= 62
    raw = client.get("/folders", headers={**h, "Accept-Encoding": "identity"})
    assert "content-encoding" not in raw.headers
    assert len(gzip.compress(raw.content)) < len(raw.content) / 4


def test_media_downloads_are_never_compressed():
    from starlette.middleware.gzip import GZipMiddleware

    from mam.api.main import app
    gz = [m for m in app.user_middleware if m.cls is GZipMiddleware]
    assert len(gz) == 1
    excluded = gz[0].kwargs["exclude_content_types"]
    assert {"video/*", "audio/*", "image/jpeg", "application/octet-stream"} <= set(excluded)
