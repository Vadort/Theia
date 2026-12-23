"""Logs lisibles dans Kibana (mam/logs.py) : message explicite, champs structurés (niveau, service, event, action,
action_required, error, request_id), niveaux uniformes, pas de bruit de bibliothèque, aucun secret."""
import json
import logging

import pytest

from mam.logs import JsonFormatter, configure_logging, log_context


def fmt(level=logging.INFO, msg="message", exc=None, **extra):
    record = logging.LogRecord("mam.test", level, __file__, 1, msg, (), exc)
    for k, v in extra.items():
        setattr(record, k, v)
    return json.loads(JsonFormatter("api", "production").format(record))


def test_standard_fields_and_action_required():
    e = fmt(msg="montage du stockage en échec", event="storage_mount_failed", action="corriger la connexion", storage_id="s1")
    assert {k: e[k] for k in ("level", "service", "environment", "logger", "message", "event", "action", "storage_id")} == {
        "level": "info", "service": "api", "environment": "production", "logger": "mam.test",
        "message": "montage du stockage en échec", "event": "storage_mount_failed", "action": "corriger la connexion", "storage_id": "s1"}
    assert e["action_required"] is True and e["ts"].endswith("+00:00")                # horodatage UTC
    assert fmt()["action_required"] is False                                            # fonctionnement normal
    assert fmt(level=logging.ERROR)["action_required"] is True                          # erreur : à examiner
    assert fmt(level=logging.WARNING)["level"] == "warning" and fmt(level=logging.CRITICAL)["level"] == "critical"


def test_exception_summarized_in_one_line_and_stack_kept():
    try:
        raise ConnectionError("Redis\n  injoignable")
    except ConnectionError:
        import sys
        e = fmt(level=logging.ERROR, exc=sys.exc_info())
    assert e["error"] == "ConnectionError: Redis injoignable" and "Traceback" in e["exception"]


def test_context_and_correlation_ids():
    with log_context(request_id="req-1", asset_id="a-1"):
        e = fmt()
    assert e["request_id"] == "req-1" and e["asset_id"] == "a-1"


def test_noisy_libraries_quiet_but_warnings_kept(monkeypatch):
    monkeypatch.setenv("LOG_FORMAT", "json")
    configure_logging("api")
    for name in ("elastic_transport", "elasticsearch", "urllib3"):
        lg = logging.getLogger(name)
        assert not lg.isEnabledFor(logging.INFO) and lg.isEnabledFor(logging.WARNING), name


def access_records(caplog):
    return [r for r in caplog.records if getattr(r, "event", None) == "http_request"]


def test_access_log_readable_with_route_and_level(ctx, caplog):
    client = ctx[0]
    with caplog.at_level(logging.DEBUG, logger="mam.api.main"):
        client.get("/assets/00000000-0000-0000-0000-000000000000/proxy", params={"access": "mam_media_jeton-secret-de-test"})
        client.get("/ui/css/app.css")
        client.get("/health")
    proxy, css, health = access_records(caplog)
    assert proxy.getMessage().startswith("GET /assets/{asset_id}/proxy → 401 en ") and proxy.levelno == logging.INFO
    assert proxy.route == "/assets/{asset_id}/proxy" and proxy.status == 401 and "jeton-secret" not in json.dumps(vars(proxy), default=str)
    assert css.levelno == logging.DEBUG and health.levelno == logging.DEBUG             # bruit : fichiers statiques, sondes


def test_server_error_logged_as_error_with_action(ctx, caplog, monkeypatch):
    from mam.api.main import app

    @app.get("/__boom")
    def boom():
        raise RuntimeError("panne simulée")
    try:
        with caplog.at_level(logging.INFO, logger="mam.api.main"):
            with pytest.raises(RuntimeError):
                ctx[0].get("/__boom")
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) != "/__boom"]
    rec = access_records(caplog)[-1]
    assert rec.levelno == logging.ERROR and rec.status == 500 and "request_id" in rec.action


def test_login_never_logs_the_password(ctx, caplog):
    secret = "Mot-De-Passe-Tres-Secret-42"
    with caplog.at_level(logging.DEBUG):
        ctx[0].post("/auth/login", json={"email": "personne@example.org", "password": secret})
    dumped = json.dumps([vars(r) for r in caplog.records], default=str)
    assert secret not in dumped


def test_abandoned_derivative_logged_as_error_with_action(caplog):
    """Dernière tentative épuisée : error + action (relance depuis Jobs) ; tentative intermédiaire : warning."""
    from types import SimpleNamespace

    from mam.transcoder.worker import Transcoder

    class Queue:
        def __init__(self, result):
            self.result = result

        def fail(self, task, err, outage=False):
            return self.result
    for result, level, event in ((True, logging.WARNING, "derivative_attempt_failed"), (False, logging.ERROR, "derivative_abandoned")):
        t = Transcoder.__new__(Transcoder)
        t.queue = Queue(result)
        t.process = lambda *a, **k: (_ for _ in ()).throw(OSError("stockage injoignable"))
        t._set_status = lambda *a, **k: None
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="mam.transcoder"):
            t.handle(SimpleNamespace(type="proxy", asset_id="a-1", attempts=2))
        rec = next(r for r in caplog.records if getattr(r, "event", "").startswith("derivative_"))
        assert rec.levelno == level and rec.event == event and rec.asset_id == "a-1" and "OSError" in rec.error
        assert (getattr(rec, "action", None) is not None) == (result is False)
