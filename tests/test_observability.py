import json
import logging

import pytest
import redis

from mam.logs import JsonFormatter, configure_logging, log_context


def record(msg="bonjour", **extra):
    rec = logging.LogRecord("mam.test", logging.INFO, __file__, 1, msg, (), None)
    rec.__dict__.update(extra)
    return rec


def test_json_formatter_fields_context_and_extra():
    fmt = JsonFormatter("indexer")
    with log_context(task="index", asset_id="a1"):
        line = fmt.format(record(attempt=2))
    entry = json.loads(line)
    assert entry["service"] == "indexer" and entry["level"] == "info" and entry["message"] == "bonjour"
    assert entry["task"] == "index" and entry["asset_id"] == "a1" and entry["attempt"] == 2
    assert entry["ts"].endswith("+00:00")


def test_context_is_removed_after_block():
    fmt = JsonFormatter("api")
    with log_context(request_id="r1"):
        pass
    assert "request_id" not in json.loads(fmt.format(record()))


def test_json_formatter_exception():
    fmt = JsonFormatter("api")
    try:
        raise ValueError("boom")
    except ValueError:
        import sys
        rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "échec", (), sys.exc_info())
    entry = json.loads(fmt.format(rec))
    assert "ValueError: boom" in entry["exception"]


def test_configure_logging_writes_json(capsys, monkeypatch):
    monkeypatch.setenv("LOG_FORMAT", "json")
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    try:
        configure_logging("transcoder")
        logging.getLogger("mam.x").info("prêt")
    finally:
        root.handlers, root.level = saved
    entry = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert entry["service"] == "transcoder" and entry["message"] == "prêt"


def test_health(ctx):
    client = ctx[0]
    r = client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_ready_ok(ctx):
    r = ctx[0].get("/ready")
    assert r.status_code == 200
    assert r.json() == {"status": "ready", "checks": {"postgres": "ok", "redis": "ok", "storage": "ok"}}


def test_ready_reports_failing_dependency(ctx, monkeypatch):
    client, storage, _, queue = ctx
    storage.fail = True

    def down():
        raise redis.ConnectionError("redis://secret@host")

    monkeypatch.setattr(queue, "ping", down)
    r = client.get("/ready")
    assert r.status_code == 503
    assert r.json()["checks"] == {"postgres": "ok", "redis": "error", "storage": "error"}
    assert "secret" not in r.text


def test_request_id_generated_and_echoed(ctx):
    client = ctx[0]
    generated = client.get("/health").headers["X-Request-ID"]
    assert len(generated) == 32
    assert client.get("/health", headers={"X-Request-ID": "abc-123"}).headers["X-Request-ID"] == "abc-123"
    replaced = client.get("/health", headers={"X-Request-ID": "bad id\n"}).headers["X-Request-ID"]
    assert replaced != "bad id\n" and len(replaced) == 32


def test_access_log_has_request_context(ctx, auth_headers, caplog):
    client = ctx[0]
    with caplog.at_level(logging.INFO, logger="mam.api.main"):
        client.get("/assets", params={"title": "x"}, headers={"X-Request-ID": "req-1", **auth_headers})
    [rec] = [r for r in caplog.records if r.getMessage() == "requête HTTP"]
    assert (rec.method, rec.path, rec.status) == ("GET", "/assets", 200)
    entry = json.loads(JsonFormatter("api").format(rec))
    assert entry["status"] == 200 and "duration_ms" in entry


def test_worker_runner_sets_task_context():
    import fakeredis

    import threading

    from mam import runner
    from mam.logs import _context
    from mam.queue import TaskQueue

    q = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 3, 60, 3600)
    q.enqueue("index", "index", "a1")
    seen = {}

    stop = threading.Event()

    def handle(task):
        seen.update(_context.get())
        stop.set()

    runner.run_workers(q, "index", handle, stop=stop)
    assert seen == {"queue": "index", "task": "index", "asset_id": "a1", "attempt": 1}


def test_json_formatter_environment(monkeypatch):
    """Champ environment exigé par CLAUDE.md : MAM_ENV, development par défaut."""
    import json
    import logging

    from mam.logs import JsonFormatter

    record = logging.LogRecord("mam.test", logging.INFO, __file__, 1, "x", (), None)
    monkeypatch.delenv("MAM_ENV", raising=False)
    assert json.loads(JsonFormatter("api").format(record))["environment"] == "development"
    monkeypatch.setenv("MAM_ENV", "production")
    assert json.loads(JsonFormatter("api").format(record))["environment"] == "production"
