"""État des workers (page Activité) : battement de cœur de mam.runner, vue des files, GET /system/workers."""
import json
import signal
import threading
import time

import fakeredis
import pytest
import redis

from mam.queue import TaskQueue, get_queue
from mam.runner import HEARTBEAT_TTL_SECONDS, WORKER_KEY_PREFIX, _Heartbeat, run_workers, service_for_queue


@pytest.fixture
def no_signals(monkeypatch):
    """run_workers installe des gestionnaires SIGTERM/SIGINT : interdit hors du fil principal des tests."""
    monkeypatch.setattr(signal, "signal", lambda *a, **k: None)


def beats(r):
    return {k: json.loads(r.get(k)) for k in r.scan_iter(f"{WORKER_KEY_PREFIX}*")}


# --- Battement de cœur ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("queue, service", [("index", "indexer"), ("derive", "transcoder"), ("derive-live", "transcoder"),
                                            ("search", "search-sync"), ("autre", "autre")])
def test_service_deduced_from_queue(queue, service):
    assert service_for_queue(queue) == service


def test_heartbeat_published_from_start_and_removed_on_stop(no_signals):
    r = fakeredis.FakeRedis(decode_responses=True)
    q = TaskQueue(r, 2, 60, 3600)
    q.enqueue("index", "index", "a1")
    stop, during = threading.Event(), []

    def handle(task):
        during.append(beats(r))
        q.ack(task)
        stop.set()
    run_workers(q, "index", handle, concurrency=2, stop=stop)
    (key, beat), = during[0].items()                              # publié avant la première tâche
    assert key.startswith(f"{WORKER_KEY_PREFIX}indexer:")
    assert (beat["service"], beat["threads"]) == ("indexer", 2)
    assert beats(r) == {}                                         # arrêt propre : clé retirée


def test_busy_counts_threads_handling_a_task():
    r = fakeredis.FakeRedis(decode_responses=True)
    hb = _Heartbeat(TaskQueue(r, 2, 60, 3600), "transcoder", 2)
    with hb.busy():
        with hb.busy():
            hb.beat()
            assert next(iter(beats(r).values()))["busy"] == 2
        hb.beat()
        assert next(iter(beats(r).values()))["busy"] == 1
    hb.beat()
    assert next(iter(beats(r).values()))["busy"] == 0


def test_heartbeat_key_expires_and_has_no_host():
    r = fakeredis.FakeRedis(decode_responses=True)
    hb = _Heartbeat(TaskQueue(r, 2, 60, 3600), "transcoder", 3)
    hb.beat()
    (key, beat), = beats(r).items()
    assert 0 < r.ttl(key) <= HEARTBEAT_TTL_SECONDS
    assert set(beat) == {"service", "started_at", "beat_at", "threads", "busy"}
    assert len(key.rsplit(":", 1)[1]) == 8                        # identifiant aléatoire, pas de nom d'hôte


def test_heartbeat_failure_does_not_stop_the_worker():
    class Down:
        def set(self, *a, **k):
            raise redis.ConnectionError("down")
    q = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 2, 60, 3600)
    q.r = Down()
    _Heartbeat(q, "indexer", 1).safe_beat()                       # journalise, ne lève pas


# --- Vue d'une file ------------------------------------------------------------------------------------------

def test_queue_overview_counts_and_stale_tasks():
    r = fakeredis.FakeRedis(decode_responses=True)
    q = TaskQueue(r, 1, 60, 3600)
    for a in ("a", "b", "c"):
        q.enqueue("derive", "proxy", a)
    task = q.reserve("derive", timeout=0)
    now = time.time()
    o = q.overview("derive", now)
    assert (o["pending"], o["processing"], o["failed"], o["stale"]) == (2, 1, 0, 0)
    late = q.overview("derive", now + 120)                        # échéance (60 s) dépassée : worker arrêté
    assert late["stale"] == 1 and late["oldest_processing_seconds"] >= 119
    q.fail(task, "erreur")
    assert q.overview("derive")["failed"] == 1
    assert q.overview("derive")["failed_recent"] == 1


def test_old_failures_are_no_longer_reported():
    """Un abandon de plus de 24 h reste dans la liste (Redis, Grafana) mais n'est plus signalé sur la page Activité."""
    r = fakeredis.FakeRedis(decode_responses=True)
    q = TaskQueue(r, 1, 60, 3600)
    now = time.time()
    r.rpush("mam:q:derive:failed", json.dumps({"type": "proxy", "asset_id": "old", "failed_at": now - 3 * 86400}))
    r.lpush("mam:q:derive:failed", json.dumps({"type": "proxy", "asset_id": "new", "failed_at": now - 60}))
    r.lpush("mam:q:derive:failed", "illisible")
    o = q.overview("derive", now)
    assert (o["failed"], o["failed_recent"]) == (3, 1)
    assert q.overview("derive", now + 2 * 86400)["failed_recent"] == 0


# --- API ----------------------------------------------------------------------------------------------------

@pytest.fixture
def api(ctx, auth_headers):
    client, _, _, queue = ctx
    client.headers.update(auth_headers)
    return client, queue


def put_beat(r, service, age, threads=2, busy=0, instance="0000abcd"):
    r.set(f"{WORKER_KEY_PREFIX}{service}:{instance}", json.dumps(
        {"service": service, "started_at": time.time() - 3600, "beat_at": time.time() - age, "threads": threads, "busy": busy}))


def test_requires_a_session(ctx):
    assert ctx[0].get("/system/workers").status_code == 401


def test_states_ok_late_down_and_totals(api):
    client, queue = api
    put_beat(queue.r, "indexer", 5, threads=1, busy=1)
    put_beat(queue.r, "transcoder", 3, threads=2, busy=1, instance="aaaa0001")
    put_beat(queue.r, "transcoder", 8, threads=2, busy=0, instance="aaaa0002")
    put_beat(queue.r, "search-sync", 90)
    queue.enqueue("index", "index", "x")
    body = client.get("/system/workers").json()
    w = {x["service"]: x for x in body["workers"]}
    assert w["indexer"]["state"] == "ok" and w["indexer"]["queues"][0] | {"oldest_processing_seconds": 0} == {
        "name": "index", "pending": 1, "processing": 0, "failed": 0, "failed_recent": 0, "stale": 0, "oldest_processing_seconds": 0}
    assert (w["transcoder"]["state"], w["transcoder"]["instances"], w["transcoder"]["threads"], w["transcoder"]["busy"]) == ("ok", 2, 4, 1)
    assert [q["name"] for q in w["transcoder"]["queues"]] == ["derive", "derive-live"]
    assert 2 <= w["transcoder"]["last_seen_seconds"] <= 4
    assert w["search-sync"]["state"] == "late"


def test_worker_without_heartbeat_is_down(api):
    client, _ = api
    w = {x["service"]: x for x in client.get("/system/workers").json()["workers"]}
    assert all(x["state"] == "down" and x["instances"] == 0 and x["last_seen_seconds"] is None for x in w.values())


def test_ffmpeg_slots_and_aux_services(api, monkeypatch):
    client, queue = api
    now = time.time()
    queue.r.zadd("mam:ffmpeg:slots", {"t1": now + 60, "t2": now + 60, "expired": now - 10})
    queue.r.set("mam:ingest:heartbeat", str(now))
    queue.r.set("mam:workflow:heartbeat", str(now - 30))            # moteur de workflows : battement récent
    monkeypatch.setenv("FFMPEG_MAX_CONTAINERS", "30")
    body = client.get("/system/workers").json()
    accel = body["ffmpeg"].pop("accel")
    assert body["ffmpeg"] == {"active": 2, "limit": 24, "absolute_max": 24}   # 30 configuré : jamais plus de 24
    assert accel == {"nodes": [], "gpu": None, "refresh": None, "nvenc": None, "opencl": None, "resources": None, "opencl_enabled": True}  # rien d'inventé
    assert {s["service"]: s["online"] for s in body["services"]} == {"ingest": True, "storage-mounter": False,
                                                                       "workflow": True}
    queue.r.set("mam:workflow:heartbeat", str(now - 600))           # plus de nouvelles depuis 10 min : arrêté
    assert {s["service"]: s["online"] for s in client.get("/system/workers").json()["services"]}["workflow"] is False


def test_redis_down_gives_503(ctx, auth_headers):
    from mam.api.main import app
    client = ctx[0]
    client.headers.update(auth_headers)

    class Down:
        def __getattr__(self, name):
            def fail(*a, **k):
                raise redis.ConnectionError("down")
            return fail
    down = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 1, 60, 3600)
    down.r = Down()
    app.dependency_overrides[get_queue] = lambda: down
    r = client.get("/system/workers")
    assert r.status_code == 503 and "Redis" in r.json()["detail"]
