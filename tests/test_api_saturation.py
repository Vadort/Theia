"""Comportement de l'API sous saturation (campagne de charge, scripts/loadtest/RESULTS-campagne.md) :
/health hors du pool de threads, pool PostgreSQL épuisé → 503 immédiat, connexion rendue avant un streaming."""
import asyncio
import inspect

from sqlalchemy.exc import TimeoutError as PoolTimeout

from mam.api import media_routes
from mam.api.main import app, get_db, health
from mam.config import get_settings
from mam.storage import StoredObject


def test_health_is_served_by_the_event_loop():
    # une route synchrone attend une place dans le pool de threads : saturé, /health ne répondait plus
    assert inspect.iscoroutinefunction(health)
    assert asyncio.run(health()) == {"status": "ok"}


def test_pool_exhausted_returns_503_with_retry_after(ctx, auth_headers):
    client = ctx[0]

    def exhausted():
        raise PoolTimeout("QueuePool limit of size 5 overflow 10 reached, connection timed out, timeout 10.00")
        yield  # pragma: no cover

    app.dependency_overrides[get_db] = exhausted
    r = client.get("/assets", headers=auth_headers)
    assert r.status_code == 503
    assert r.headers["Retry-After"] == "2"
    assert "saturé" in r.json()["detail"]
    assert client.get("/health").status_code == 200      # vivacité indépendante de la base


def test_pool_timeout_setting(monkeypatch):
    assert get_settings().db_pool_timeout == 10
    monkeypatch.setenv("DB_POOL_TIMEOUT", "3.5")
    assert get_settings().db_pool_timeout == 3.5


def test_stream_releases_db_connection_before_transfer():
    events = []

    class Db:
        def close(self):
            events.append("db fermée")

    class Storage:
        def open(self, key, byte_range):
            events.append("lecture du stockage")

            def chunks():
                events.append("transfert")
                yield b"data"
            return StoredObject(chunks(), 4, None, lambda: None)

    class Req:
        headers = {}

    resp = media_routes._stream(Req(), Storage(), "k", "video/mp4", db=Db())
    assert events == ["db fermée", "lecture du stockage"]   # rien transféré avant que la connexion soit rendue
    assert resp.status_code == 200


def test_media_route_still_streams_after_release(ctx, auth_headers):
    """Parcours réel : vignette servie (session refermée avant le transfert, attributs déjà chargés utilisables)."""
    client, storage, Session, _ = ctx
    from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus
    from mam.permissions import default_folder
    with Session() as s:
        a = Asset(title="t", filename="t.mp4", mime_type="video/mp4", size_bytes=1, storage_key="o/t.mp4",
                  status=AssetStatus.INDEXED, folder_id=default_folder(s).id)
        s.add(a)
        s.flush()
        s.add(Derivative(asset_id=a.id, kind=DerivativeKind.THUMBNAIL, status=DerivativeStatus.READY, format="jpg",
                         storage_key="d/t.jpg"))
        s.commit()
        aid = a.id
    storage.objects["d/t.jpg"] = (b"\xff\xd8jpeg", "image/jpeg")
    tok = client.post("/auth/media-token", headers=auth_headers).json()["token"]
    r = client.get(f"/assets/{aid}/thumbnail?access={tok}")
    assert r.status_code == 200 and r.content == b"\xff\xd8jpeg"


# --- Contrôle d'admission (mam.api.admission) ----------------------------------------------------------------------
from mam.api.admission import AdmissionControl  # noqa: E402
from mam.api.deps import get_db as real_get_db  # noqa: E402


def _call(mw, path, method="GET", headers=()):
    sent = []

    async def send(m):
        sent.append(m)

    async def receive():
        return {"type": "http.request", "body": b""}
    return mw({"type": "http", "path": path, "method": method, "headers": list(headers)}, receive, send), sent


def test_admission_refuses_with_503_when_full():
    gate = asyncio.Event()

    async def app(scope, receive, send):
        await gate.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def scenario():
        mw = AdmissionControl(app, limit=1, queue_timeout=0.2)
        first, sent1 = _call(mw, "/assets")
        t1 = asyncio.create_task(first)
        await asyncio.sleep(0.01)
        second, sent2 = _call(mw, "/assets")
        await second                                        # place occupée : refus après l'attente
        assert sent2[0]["status"] == 503 and (b"retry-after", b"2") in sent2[0]["headers"]
        health, sent3 = _call(mw, "/health")                # non comptée : passe malgré la saturation
        t3 = asyncio.create_task(health)
        gate.set()
        await t1
        await t3
        assert sent1[0]["status"] == 200 and sent3[0]["status"] == 200
    asyncio.run(scenario())


def test_admission_slot_released_at_response_start_for_streaming():
    gate = asyncio.Event()

    async def streaming(scope, receive, send):
        await send({"type": "http.response.start", "status": 206, "headers": []})
        await gate.wait()                                   # transfert long après les en-têtes
        await send({"type": "http.response.body", "body": b"x"})

    async def scenario():
        mw = AdmissionControl(streaming, limit=1, queue_timeout=0.2)
        a, _ = _call(mw, "/assets/x/proxy")
        ta = asyncio.create_task(a)
        await asyncio.sleep(0.01)
        b, sent_b = _call(mw, "/assets/y/proxy")
        tb = asyncio.create_task(b)
        await asyncio.sleep(0.05)
        assert sent_b and sent_b[0]["status"] == 206        # admise pendant le transfert de la première
        gate.set()
        await ta
        await tb
    asyncio.run(scenario())


def test_admission_exempts_multipart_uploads_and_releases_on_error():
    async def boom(scope, receive, send):
        raise RuntimeError("erreur de la route")

    async def scenario():
        mw = AdmissionControl(boom, limit=1, queue_timeout=0.1)
        for _ in range(3):                                   # la place est rendue même si la route lève
            coro, _ = _call(mw, "/assets")
            try:
                await coro
            except RuntimeError:
                pass
        assert mw._sem._value == 1
        assert mw._exempt({"type": "http", "path": "/assets", "method": "POST",
                           "headers": [(b"content-type", b"multipart/form-data; boundary=x")]})
        assert not mw._exempt({"type": "http", "path": "/assets", "method": "POST",
                               "headers": [(b"content-type", b"application/json")]})
    asyncio.run(scenario())


def test_admission_limit_defaults_to_pool_size(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "7")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "3")
    assert get_settings().api_concurrency == 10
    monkeypatch.setenv("API_MAX_CONCURRENCY", "4")
    assert get_settings().api_concurrency == 4


def test_db_session_closed_on_event_loop():
    # fermeture sans fil du pool de threads : une fermeture en attente de fil gardait sa connexion (interblocage)
    assert inspect.isasyncgenfunction(real_get_db)


def test_uploads_release_db_connection_before_reading_the_file():
    # dépôts hors contrôle d'admission : la connexion de l'authentification ne doit pas rester prise pendant l'envoi
    from mam.api import asset_routes, version_routes
    for dep in (asset_routes._asset_upload, version_routes._version_upload):
        src = inspect.getsource(dep)
        assert src.index("db.commit") < src.index("read_upload_form(")


def test_database_down_is_503_but_other_errors_stay_500(ctx, auth_headers):
    """Bascule ou redémarrage de PostgreSQL : 503 et réessai, pas une erreur 500 ; un verrou expiré reste une erreur."""
    import pytest
    from sqlalchemy.exc import OperationalError
    client = ctx[0]

    def broken(sqlstate):
        def dep():
            orig = Exception("connection failed")
            orig.sqlstate = sqlstate
            raise OperationalError("SELECT 1", {}, orig)
            yield  # pragma: no cover
        return dep
    for state in (None, "08006", "57P01"):
        app.dependency_overrides[get_db] = broken(state)
        r = client.get("/assets", headers=auth_headers)
        assert r.status_code == 503 and r.headers["Retry-After"] == "2" and "SELECT" not in r.text
    app.dependency_overrides[get_db] = broken("55P03")
    with pytest.raises(OperationalError):
        client.get("/assets", headers=auth_headers)
