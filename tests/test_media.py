"""Accès contrôlé aux médias : vignette, proxy (lecture partielle), original ; jeton média du navigateur."""
import logging
import uuid
from datetime import datetime, timezone

import pytest

from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, User
from mam.permissions import create_folder, default_folder
from test_tokens import PASSWORD, add_user, bearer, new_token, session_headers

PROXY = bytes(range(256)) * 40          # 10 240 octets
THUMB = b"\xff\xd8\xff" + b"j" * 500     # « JPEG »
WAVE = b'{"v":1,"bucket":0.1,"duration":0.2,"channels":2,"floor_db":-90,"peaks":[[-6,-12],[-20,-90]]}'
ORIGINAL = b"original-" * 100


@pytest.fixture
def media(ctx):
    """Asset vidéo indexé dans le dossier par défaut, vignette et proxy prêts ; alice y est contributrice."""
    client, storage, Session, _ = ctx
    add_user(Session)
    with Session() as s:
        asset = Asset(title="Réunion d'équipe", filename="réunion équipe.mp4", mime_type="video/mp4",
                      size_bytes=len(ORIGINAL), storage_key="originals/a1", folder_id=default_folder(s).id,
                      status=AssetStatus.INDEXED)
        s.add(asset)
        s.flush()
        s.add_all([Derivative(asset_id=asset.id, kind=DerivativeKind.THUMBNAIL, status=DerivativeStatus.READY,
                              format="jpeg", storage_key="derivatives/a1/thumb.jpg"),
                   Derivative(asset_id=asset.id, kind=DerivativeKind.PROXY, status=DerivativeStatus.READY,
                              format="mp4", storage_key="derivatives/a1/proxy.mp4"),
                   Derivative(asset_id=asset.id, kind=DerivativeKind.WAVEFORM, status=DerivativeStatus.READY,
                              format="json", storage_key="derivatives/a1/waveform.json")])
        s.commit()
        asset_id = asset.id
    storage.objects.update({"originals/a1": (ORIGINAL, "video/mp4"), "derivatives/a1/thumb.jpg": (THUMB, "image/jpeg"),
                            "derivatives/a1/proxy.mp4": (PROXY, "video/mp4"),
                            "derivatives/a1/waveform.json": (WAVE, "application/json")})
    return client, Session, storage, asset_id


def media_token(client, headers):
    r = client.post("/auth/media-token", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["token"]


# --- Authentification et droits ----------------------------------------------------------------

@pytest.mark.parametrize("kind", ["thumbnail", "proxy", "original", "waveform"])
def test_media_requires_authentication(media, kind):
    client, _, _, asset_id = media
    assert client.get(f"/assets/{asset_id}/{kind}").status_code == 401
    assert client.get(f"/assets/{asset_id}/{kind}", params={"access": "mam_media_inconnu"}).status_code == 401
    assert client.get(f"/assets/{asset_id}/{kind}", params={"access": "pas-un-jeton"}).status_code == 401


def test_thumbnail_and_proxy_with_session(media):
    client, _, _, asset_id = media
    h = session_headers(client)
    r = client.get(f"/assets/{asset_id}/thumbnail", headers=h)
    assert r.status_code == 200 and r.content == THUMB and r.headers["content-type"] == "image/jpeg"
    assert r.headers["cache-control"].startswith("private") and r.headers["x-content-type-options"] == "nosniff"
    r = client.get(f"/assets/{asset_id}/proxy", headers=h)
    assert r.status_code == 200 and r.content == PROXY and r.headers["content-type"] == "video/mp4"
    assert r.headers["accept-ranges"] == "bytes"


def test_waveform_with_session_and_media_token(media):
    """Forme d'onde du lecteur : JSON servi avec les mêmes contrôles que la vignette et le proxy."""
    client, Session, _, asset_id = media
    h = session_headers(client)
    r = client.get(f"/assets/{asset_id}/waveform", params={"access": media_token(client, h)})
    assert r.status_code == 200 and r.content == WAVE and r.headers["content-type"] == "application/json"
    assert r.json()["peaks"][0] == [-6, -12]
    with Session() as s:
        next(d for d in s.get(Asset, asset_id).derivatives if d.kind is DerivativeKind.WAVEFORM).status = DerivativeStatus.PROCESSING
        s.commit()
    r = client.get(f"/assets/{asset_id}/waveform", headers=h)
    assert r.status_code == 404 and "processing" in r.json()["detail"]


def test_proxy_range_requests(media):
    client, _, _, asset_id = media
    h = session_headers(client)
    r = client.get(f"/assets/{asset_id}/proxy", headers={**h, "Range": "bytes=0-9"})
    assert r.status_code == 206 and r.content == PROXY[:10]
    assert r.headers["content-range"] == f"bytes 0-9/{len(PROXY)}" and r.headers["content-length"] == "10"
    r = client.get(f"/assets/{asset_id}/proxy", headers={**h, "Range": "bytes=10000-"})
    assert r.status_code == 206 and r.content == PROXY[10000:]
    r = client.get(f"/assets/{asset_id}/proxy", headers={**h, "Range": "bytes=-16"})
    assert r.status_code == 206 and r.content == PROXY[-16:]
    assert client.get(f"/assets/{asset_id}/proxy", headers={**h, "Range": "bytes=999999-"}).status_code == 416
    # plage multiple ou mal formée : ignorée, fichier entier
    r = client.get(f"/assets/{asset_id}/proxy", headers={**h, "Range": "bytes=0-1,5-6"})
    assert r.status_code == 200 and r.content == PROXY


def test_no_access_to_media_outside_readable_folders(media):
    """Sans droit de lecture sur le dossier : 404 (l'existence n'est pas révélée), y compris par jeton média."""
    client, Session, _, asset_id = media
    with Session() as s:
        secret = create_folder(s, "Confidentiel", None)
        s.get(Asset, asset_id).folder_id = secret.id
        s.commit()
    h = session_headers(client)
    token = media_token(client, h)
    for kind in ("thumbnail", "proxy", "original", "waveform"):
        assert client.get(f"/assets/{asset_id}/{kind}", headers=h).status_code == 404
        assert client.get(f"/assets/{asset_id}/{kind}", params={"access": token}).status_code == 404
    assert client.get(f"/assets/{uuid.uuid4()}/proxy", headers=h).status_code == 404


def test_derivative_not_ready(media):
    client, Session, _, asset_id = media
    with Session() as s:
        for d in s.get(Asset, asset_id).derivatives:
            d.status = DerivativeStatus.PROCESSING if d.kind is DerivativeKind.PROXY else DerivativeStatus.FAILED
        s.commit()
    h = session_headers(client)
    r = client.get(f"/assets/{asset_id}/proxy", headers=h)
    assert r.status_code == 404 and "processing" in r.json()["detail"]
    assert "failed" in client.get(f"/assets/{asset_id}/thumbnail", headers=h).json()["detail"]


def test_storage_errors(media):
    client, _, storage, asset_id = media
    h = session_headers(client)
    del storage.objects["derivatives/a1/thumb.jpg"]
    assert client.get(f"/assets/{asset_id}/thumbnail", headers=h).status_code == 404
    storage.fail = True
    assert client.get(f"/assets/{asset_id}/proxy", headers=h).status_code == 503


# --- Jeton média (balises <video> / <img>) ------------------------------------------------------

def test_media_token_works_and_follows_session(media):
    client, Session, _, asset_id = media
    h = session_headers(client)
    token = media_token(client, h)
    assert token.startswith("mam_media_")
    r = client.get(f"/assets/{asset_id}/proxy", params={"access": token}, headers={"Range": "bytes=0-3"})
    assert r.status_code == 206 and r.content == PROXY[:4]
    assert client.post("/auth/logout", headers=h).status_code == 204
    assert client.get(f"/assets/{asset_id}/proxy", params={"access": token}).status_code == 401  # session révoquée


def test_media_token_refused_for_deactivated_user(media):
    client, Session, _, asset_id = media
    token = media_token(client, session_headers(client))
    with Session() as s:
        s.query(User).filter_by(email="alice@example.org").one().is_active = False
        s.commit()
    assert client.get(f"/assets/{asset_id}/thumbnail", params={"access": token}).status_code == 401


def test_media_token_expires(media):
    client, _, _, asset_id = media
    token = media_token(client, session_headers(client))
    from mam.api.media_routes import REDIS_PREFIX
    from mam.auth import hash_token
    from mam.queue import get_queue
    from mam.api.main import app
    r = app.dependency_overrides[get_queue]().r
    assert 0 < r.ttl(REDIS_PREFIX + hash_token(token)) <= 3600
    r.delete(REDIS_PREFIX + hash_token(token))  # expiration Redis
    assert client.get(f"/assets/{asset_id}/thumbnail", params={"access": token}).status_code == 401


def test_media_token_requires_session_not_api_token(media):
    client, _, _, asset_id = media
    h = session_headers(client)
    api_token = new_token(client, h, scopes=("read",)).json()["token"]
    assert client.post("/auth/media-token", headers=bearer(api_token)).status_code == 403
    # un token d'API avec la permission read lit directement par l'en-tête
    assert client.get(f"/assets/{asset_id}/thumbnail", headers=bearer(api_token)).status_code == 200
    upload_only = new_token(client, h, scopes=("upload",), name="depot").json()["token"]
    assert client.get(f"/assets/{asset_id}/thumbnail", headers=bearer(upload_only)).status_code == 403


def test_media_token_refused_while_password_change_required(media):
    client, Session, _, _ = media
    with Session() as s:
        s.query(User).filter_by(email="alice@example.org").one().must_change_password = True
        s.commit()
    r = client.post("/auth/media-token", headers=session_headers(client))
    assert r.status_code == 403


# --- Original ---------------------------------------------------------------------------------

def test_original_download_is_attachment_and_audited(media, caplog):
    client, _, _, asset_id = media
    token = media_token(client, session_headers(client))
    with caplog.at_level(logging.INFO):
        r = client.get(f"/assets/{asset_id}/original", params={"access": token})
    assert r.status_code == 200 and r.content == ORIGINAL
    cd = r.headers["content-disposition"]
    assert cd.startswith("attachment;") and "filename*=UTF-8''r%C3%A9union%20%C3%A9quipe.mp4" in cd
    actions = [rec.action for rec in caplog.records if getattr(rec, "event", None) == "audit"]
    assert "asset_downloaded" in actions
    # le jeton média (chaîne de requête) n'apparaît dans aucun log du serveur (httpx = client de test)
    server = [rec for rec in caplog.records if not rec.name.startswith("httpx")]
    assert server and token not in " ".join(str(vars(rec)) for rec in server)


def test_original_unsafe_type_served_as_octet_stream(media):
    client, Session, _, asset_id = media
    with Session() as s:
        s.get(Asset, asset_id).mime_type = "text/html"
        s.commit()
    r = client.get(f"/assets/{asset_id}/original", headers=session_headers(client))
    assert r.headers["content-type"] == "application/octet-stream" and r.headers["content-disposition"].startswith("attachment")


# --- Recherche : indicateur de vignette ----------------------------------------------------------

def test_search_items_report_thumbnail_ready(media):
    client, Session, _, asset_id = media
    h = session_headers(client)
    item = next(i for i in client.get("/assets", headers=h).json()["items"] if i["id"] == str(asset_id))
    assert item["thumbnail_ready"] is True
    with Session() as s:
        next(d for d in s.get(Asset, asset_id).derivatives if d.kind is DerivativeKind.THUMBNAIL).status = DerivativeStatus.FAILED
        s.commit()
    item = next(i for i in client.get("/assets", headers=h).json()["items"] if i["id"] == str(asset_id))
    assert item["thumbnail_ready"] is False
    assert PASSWORD  # même utilisateur que test_tokens


def test_search_items_report_missing_source(media):
    """Liste des médias : missing_since signale une haute résolution absente du stockage (bille rouge dans l'UI)."""
    client, Session, _, asset_id = media
    h = session_headers(client)
    item = next(i for i in client.get("/assets", headers=h).json()["items"] if i["id"] == str(asset_id))
    assert item["missing_since"] is None
    with Session() as s:
        s.get(Asset, asset_id).missing_since = datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc)
        s.commit()
    item = next(i for i in client.get("/assets", headers=h).json()["items"] if i["id"] == str(asset_id))
    assert item["missing_since"].startswith("2026-12-05T14:00")


def test_media_token_refused_after_session_idle_timeout(media, monkeypatch):
    """Le jeton média ne survit pas à l'expiration de sa session pour inactivité (audit de sécurité)."""
    from datetime import timedelta
    client, Session, _, asset_id = media
    token = media_token(client, session_headers(client))
    assert client.get(f"/assets/{asset_id}/thumbnail", params={"access": token}).status_code == 200
    from mam.models import UserSession
    with Session() as s:
        for sess in s.query(UserSession).all():
            sess.last_seen_at = datetime.now(timezone.utc) - timedelta(hours=2)
        s.commit()
    monkeypatch.setenv("SESSION_IDLE_SECONDS", "3600")
    assert client.get(f"/assets/{asset_id}/thumbnail", params={"access": token}).status_code == 401
