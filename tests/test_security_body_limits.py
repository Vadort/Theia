"""Corps de requête : rien n'est lu ni écrit sur disque avant l'authentification d'un dépôt ; tailles bornées partout.

Avant correction, FastAPI écrivait tout le multipart sur disque (couche du conteneur, donc disque de l'hôte) avant de
répondre 401 : un client anonyme pouvait remplir le disque du serveur."""
import io
import uuid

import pytest
import starlette.datastructures as ds

from mam.api.uploads import BODY_MAX, MULTIPART_OVERHEAD


@pytest.fixture
def written(monkeypatch):
    """Octets écrits dans les fichiers temporaires du formulaire (disque au-delà de 1 Mo)."""
    count = {"n": 0}
    orig = ds.UploadFile.write

    async def counting(self, data):
        count["n"] += len(data)
        return await orig(self, data)
    monkeypatch.setattr(ds.UploadFile, "write", counting)
    return count


def _post_asset(client, size, headers=None, title="x"):
    return client.post("/assets", headers=headers or {}, data={"title": title},
                       files={"file": ("a.mp4", io.BytesIO(b"\0" * size), "video/mp4")})


def test_anonymous_upload_rejected_without_reading_body(ctx, written):
    client = ctx[0]
    r = _post_asset(client, 3 << 20)
    assert r.status_code == 401 and written["n"] == 0


def test_invalid_token_upload_rejected_without_reading_body(ctx, written):
    r = _post_asset(ctx[0], 3 << 20, headers={"Authorization": "Bearer mam_sess_faux"})
    assert r.status_code == 401 and written["n"] == 0


def test_version_upload_without_right_reads_nothing(ctx, auth_headers, written):
    """Nouvelle version : droits sur l'asset vérifiés avant la lecture (asset inconnu → 404, rien d'écrit)."""
    client = ctx[0]
    r = client.post(f"/assets/{uuid.uuid4()}/versions", headers=auth_headers,
                    files={"file": ("a.mp4", io.BytesIO(b"\0" * (3 << 20)), "video/mp4")})
    assert r.status_code == 404 and written["n"] == 0


def test_authenticated_upload_still_works(ctx, auth_headers):
    r = _post_asset(ctx[0], 1234, headers=auth_headers, title="Mon clip")
    assert r.status_code == 201 and r.json()["size_bytes"] == 1234 and r.json()["title"] == "Mon clip"


def test_upload_validation_errors(ctx, auth_headers):
    client = ctx[0]
    assert client.post("/assets", headers=auth_headers, data={"title": "x"}).status_code == 422          # sans fichier
    assert _post_asset(client, 10, headers=auth_headers, title="").status_code == 422                    # titre vide
    assert _post_asset(client, 10, headers=auth_headers, title="t" * 256).status_code == 422
    r = client.post("/assets", headers=auth_headers, data={"title": "x", "folder_id": "pas-un-uuid"},
                    files={"file": ("a.mp4", io.BytesIO(b"abc"), "video/mp4")})
    assert r.status_code == 422


def test_declared_oversize_upload_rejected_before_reading(ctx, auth_headers, written):
    """Longueur déclarée au-delà de MAX_UPLOAD_BYTES + marge : 413 immédiat, rien d'écrit (appel ASGI direct : 600 Mo
    annoncés, quelques octets envoyés)."""
    import asyncio

    from mam.api.main import app
    from mam.api.uploads import upload_body_max
    from mam.api.asset_routes import router
    route = next(r for r in router.routes if r.path == "/assets" and "POST" in r.methods)
    assert route.max_body_size == upload_body_max()
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"--x\r\n", "more_body": False}

    async def send(message):
        sent.append(message)
    headers = [(b"content-type", b"multipart/form-data; boundary=x"), (b"content-length", str(600 << 20).encode()),
               (b"authorization", auth_headers["Authorization"].encode())]
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": "/assets", "raw_path": b"/assets", "query_string": b"", "headers": headers,
             "client": ("127.0.0.1", 1), "server": ("testserver", 80), "root_path": ""}
    asyncio.run(app(scope, receive, send))
    assert sent[0]["status"] == 413 and written["n"] == 0


@pytest.mark.parametrize("path", ["/auth/login", "/folders"])
def test_json_bodies_bounded(ctx, path):
    client = ctx[0]
    big = b'{"x": "' + b"a" * (BODY_MAX + 10) + b'"}'
    assert client.post(path, content=big, headers={"Content-Type": "application/json"}).status_code == 413


def test_chunked_body_without_length_is_cut(ctx):
    client = ctx[0]
    chunks = (b"\0" * (1 << 20) for _ in range(BODY_MAX // (1 << 20) + 3))
    r = client.post("/auth/login", content=chunks, headers={"Content-Type": "application/json"})
    assert r.status_code == 413


def test_normal_json_unchanged(ctx):
    r = ctx[0].post("/auth/login", json={"email": "nobody@example.org", "password": "x" * 12})
    assert r.status_code == 401
