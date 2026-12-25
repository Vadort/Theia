"""Métriques Prometheus et traces OpenTelemetry : compteurs des files et des jobs FFmpeg, état partagé
(Redis, PostgreSQL), requêtes HTTP par modèle de route, serveur /metrics, propagation de la trace d'une
requête à la tâche qui en découle, trace_id dans les logs."""
import json
import logging
import socket
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import fakeredis
import pytest
from prometheus_client import REGISTRY, CollectorRegistry
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from mam import metrics, tracing
from mam.db import Base
from mam.models import (Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, IngestRecording, SearchOutbox,
                        Storage)
from mam.permissions import create_folder
from mam.queue import TaskQueue


def value(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


# --- Files et workers ------------------------------------------------------------------------------------

def test_task_outcomes_counted_by_queue_and_type():
    q = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 2, 60, 3600)
    before = {o: value("mam_tasks_total", queue="index", type="index", outcome=o) for o in ("done", "retry", "abandoned")}
    for aid in ("a", "b"):
        q.enqueue("index", "index", aid)
    q.ack(q.reserve("index", 0.1))
    t = q.reserve("index", 0.1)
    q.fail(t, "x")                                  # 1re tentative : remise en file
    q.fail(q.reserve("index", 0.1), "x")            # 2e : abandon (max 2)
    after = {o: value("mam_tasks_total", queue="index", type="index", outcome=o) for o in before}
    assert {o: after[o] - before[o] for o in after} == {"done": 1, "retry": 1, "abandoned": 1}


def test_runner_measures_duration_and_in_progress():
    from mam.runner import run_workers
    q = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 2, 60, 3600)
    q.enqueue("search", "upsert", "x")
    seen, stop = [], threading.Event()
    count0 = value("mam_task_duration_seconds_count", queue="search", type="upsert")

    def handle(task):
        seen.append(value("mam_tasks_in_progress", queue="search"))
        time.sleep(0.05)
        q.ack(task)
        stop.set()
    import signal
    original = signal.signal
    signal.signal = lambda *a, **k: None
    try:
        run_workers(q, "search", handle, stop=stop)
    finally:
        signal.signal = original
    assert seen == [1.0] and value("mam_tasks_in_progress", queue="search") == 0
    assert value("mam_task_duration_seconds_count", queue="search", type="upsert") == count0 + 1


def test_ffmpeg_jobs_counted_by_kind_and_outcome(tmp_path):
    from mam.transcoder.ffmpeg import FFmpegError, FFmpegTimeout, Profile
    from mam.transcoder.worker import Transcoder
    from mam.transcoder.remote import LauncherBusy
    outcomes = iter([LauncherBusy("plein"), None, FFmpegError("x"), FFmpegTimeout("y")])

    def ffmpeg(args, timeout, **kw):
        err = next(outcomes)
        if err:
            raise err
    t = Transcoder(None, None, None, Profile(), ffmpeg=ffmpeg)
    before = {o: value("mam_ffmpeg_jobs_total", kind="proxy", outcome=o) for o in ("success", "failed", "timeout", "error")}
    t.sleep = lambda s: None
    t._ff("proxy", ["-i", "a", "b"], 5)
    for exc in (FFmpegError, FFmpegTimeout):
        with pytest.raises(exc):
            t._ff("proxy", ["-i", "a", "b"], 5)
    assert {o: value("mam_ffmpeg_jobs_total", kind="proxy", outcome=o) - before[o] for o in before} == \
        {"success": 1, "failed": 1, "timeout": 1, "error": 0}                 # attente d'une place : pas une erreur
    assert value("mam_ffmpeg_jobs_running", kind="proxy") == 0


def test_gpu_usage_published_and_never_frozen():
    from mam.transcoder import accel
    row = {"index": "0", "name": "P4000", "utilization": 50.0, "encoder": 25.0, "decoder": None, "memory_used": 1024.0,
           "memory_total": 4096.0, "temperature": 60.0, "power": None}
    labels = {"node": "worker", "gpu": "0", "model": "P4000"}
    accel.publish_gpu_usage([row], "worker")
    assert value("mam_gpu_utilization_ratio", **labels) == 0.5 and value("mam_gpu_memory_used_bytes", **labels) == 1024
    accel.publish_gpu_usage([], "worker")
    from prometheus_client import REGISTRY
    assert REGISTRY.get_sample_value("mam_gpu_utilization_ratio", labels) is None


# --- État partagé (API) -----------------------------------------------------------------------------------

@pytest.fixture
def state():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    r = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)   # données isolées des autres tests
    return Session, r


def samples(collector):
    reg = CollectorRegistry()
    reg.register(collector)
    return {(s.name, tuple(sorted(s.labels.items()))): s.value for m in reg.collect() for s in m.samples}


def test_state_collector_reports_queues_backlog_and_delays(state):
    Session, r = state
    now = time.time()
    q = TaskQueue(r, 3, 900, 3600)
    for aid in ("a", "b", "c"):
        q.enqueue("derive", "proxy", aid)
    q.reserve("derive", 0.1)
    r.hset("mam:q:derive:deadlines", "vieille", now - 30)          # échéance dépassée : tâche bloquée
    r.lpush("mam:q:index:failed", "{}")
    r.zadd("mam:ffmpeg:slots", {"bail": now + 60, "expiré": now - 1})
    r.set("mam:ingest:heartbeat", now - 7)
    old = datetime.now(timezone.utc) - timedelta(minutes=40)
    with Session() as s:
        folder = create_folder(s, "F", None)
        a1 = Asset(title="a", filename="a", mime_type="video/mp4", size_bytes=1, storage_key="k1", status=AssetStatus.INDEXED)
        a2 = Asset(title="b", filename="b", mime_type="video/mp4", size_bytes=1, storage_key="k2", status=AssetStatus.PENDING,
                   updated_at=old, missing_since=old)
        s.add_all([a1, a2])
        s.flush()
        s.add(Derivative(asset_id=a1.id, kind=DerivativeKind.PROXY, status=DerivativeStatus.PENDING, format="mp4",
                         storage_key="d", attempts=0, updated_at=old))
        s.add(IngestRecording(source_name="P", protocol="srt", status="receiving", live_status="live"))
        s.add(Storage(name="Archives", protocol="nfs", host="h", share="/s", folder_id=folder.id, state="mounted",
                      last_scan_at=old))
        s.add(SearchOutbox(asset_id=a1.id, created_at=old))
        s.commit()
    got = samples(metrics.StateCollector(Session, r, ttl=0, visibility_timeout=900))
    assert got[("mam_state_source_up", (("source", "redis"),))] == 1
    assert got[("mam_state_source_up", (("source", "postgres"),))] == 1
    assert got[("mam_queue_tasks", (("queue", "derive"), ("state", "pending")))] == 2
    assert got[("mam_queue_tasks", (("queue", "derive"), ("state", "processing")))] == 1
    assert got[("mam_queue_tasks", (("queue", "index"), ("state", "failed")))] == 1
    assert got[("mam_queue_stale_tasks", (("queue", "derive"),))] == 1
    assert got[("mam_queue_oldest_processing_seconds", (("queue", "derive"),))] >= 920
    assert got[("mam_ffmpeg_slots_active", ())] == 1
    assert 6 <= got[("mam_ingest_heartbeat_age_seconds", ())] <= 9
    assert got[("mam_assets", (("status", "pending"),))] == 1 and got[("mam_assets", (("status", "indexed"),))] == 1
    assert got[("mam_assets_missing_from_storage", ())] == 1
    assert 2390 <= got[("mam_asset_oldest_unindexed_seconds", ())] <= 2420
    assert got[("mam_derivatives", (("kind", "proxy"), ("status", "pending")))] == 1
    assert 2390 <= got[("mam_derivative_oldest_pending_seconds", (("kind", "proxy"),))] <= 2420
    assert got[("mam_ingest_recordings", (("status", "receiving"),))] == 1
    assert got[("mam_live_proxies", (("status", "live"),))] == 1
    assert got[("mam_storages", (("state", "mounted"),))] == 1
    assert 2390 <= got[("mam_storage_last_scan_age_seconds", (("storage", "Archives"),))] <= 2420
    assert got[("mam_search_outbox_pending", ())] >= 1 and got[("mam_search_outbox_oldest_seconds", ())] >= 2390


def test_derivative_metrics_drop_to_zero_when_failed_jobs_are_removed(state):
    """Supprimer un job en échec (page Jobs : removed_at) fait baisser mam_derivatives ; le dernier supprimé ramène
    la série à 0 au lieu de la faire disparaître (Grafana resterait figé sur la dernière valeur)."""
    Session, r = state
    with Session() as s:
        assets = [Asset(title=f"a{i}", filename=f"a{i}", mime_type="video/mp4", size_bytes=1, storage_key=f"k{i}",
                        status=AssetStatus.INDEXED) for i in range(2)]
        s.add_all(assets)
        s.flush()
        s.add_all([Derivative(asset_id=a.id, kind=DerivativeKind.PROXY, status=DerivativeStatus.FAILED, format="mp4",
                              storage_key=f"p{i}", attempts=1) for i, a in enumerate(assets)])
        s.commit()
        ids = [d.id for d in s.query(Derivative).all()]
    key = ("mam_derivatives", (("kind", "proxy"), ("status", "failed")))
    collector = metrics.StateCollector(Session, r, ttl=0, visibility_timeout=900)
    got = samples(collector)
    assert got[key] == 2
    assert got[("mam_derivatives", (("kind", "thumbnail"), ("status", "failed")))] == 0
    for remaining, job_id in zip((1, 0), ids):
        with Session() as s:
            s.get(Derivative, job_id).removed_at = datetime.now(timezone.utc)
            s.commit()
        assert samples(collector)[key] == remaining


def test_state_collector_survives_unreachable_sources_and_caches(state):
    Session, r = state

    class Broken:
        def pipeline(self):
            raise ConnectionError("redis down")
    calls = []

    def factory():
        calls.append(1)
        return Session()
    c = metrics.StateCollector(factory, Broken(), ttl=60)
    got = samples(c)
    assert got[("mam_state_source_up", (("source", "redis"),))] == 0
    assert got[("mam_state_source_up", (("source", "postgres"),))] == 1
    samples(c)
    assert len(calls) == 1                                  # en cache pendant `ttl` : PostgreSQL pas réinterrogé


# --- API HTTP et serveur /metrics ------------------------------------------------------------------------

def test_http_metrics_use_route_template_not_real_path(ctx, auth_headers):
    client = ctx[0]
    aid = uuid.uuid4()
    before = value("mam_http_requests_total", method="GET", route="/assets/{asset_id}", status="404")
    client.get(f"/assets/{aid}", headers=auth_headers)
    client.get("/route-inexistante")
    assert value("mam_http_requests_total", method="GET", route="/assets/{asset_id}", status="404") == before + 1
    assert value("mam_http_requests_total", method="GET", route="unmatched", status="404") >= 1
    assert REGISTRY.get_sample_value("mam_http_request_duration_seconds_count",
                                     {"method": "GET", "route": "/assets/{asset_id}"}) >= 1
    names = {s.labels.get("route") for m in REGISTRY.collect() if m.name == "mam_http_requests" for s in m.samples}
    assert not any(str(aid) in (n or "") for n in names)    # aucun identifiant réel en étiquette


def test_metrics_server_serves_exposition(monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setattr(metrics, "_server_started", False)
    monkeypatch.setenv("METRICS_ADDR", "127.0.0.1")
    assert metrics.start_metrics_server("test-service", port) == port
    assert metrics.start_metrics_server("test-service", port) is None          # une seule fois par processus
    body = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read().decode()
    assert 'mam_build_info{service="test-service"} 1.0' in body and "mam_tasks_total" in body


def test_metrics_disabled_without_port(monkeypatch):
    monkeypatch.delenv("METRICS_PORT", raising=False)
    monkeypatch.setattr(metrics, "_server_started", False)
    assert metrics.start_metrics_server("x") is None


# --- Traces ----------------------------------------------------------------------------------------------

@pytest.fixture
def spans(monkeypatch):
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "tracer", provider.get_tracer("test"))
    monkeypatch.setattr(tracing, "_enabled", True)
    monkeypatch.setattr(trace, "get_current_span", trace.get_current_span)
    return exporter, provider


def test_trace_follows_task_from_request_to_worker_and_logs(spans, caplog):
    exporter, provider = spans
    q = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 2, 60, 3600)
    tracer = provider.get_tracer("test")
    with tracer.start_as_current_span("POST /assets") as parent:
        q.enqueue("index", "index", "asset-1")
        parent_trace = parent.get_span_context().trace_id
    task = q.reserve("index", 0.1)
    assert task.trace and "traceparent" in task.trace
    formatter = __import__("mam.logs", fromlist=["JsonFormatter"]).JsonFormatter("indexer")
    with tracing.task_span("index", task.type, task.asset_id, 1, task.trace):
        record = logging.LogRecord("mam.indexer", logging.INFO, __file__, 1, "indexé", (), None)
        entry = json.loads(formatter.format(record))
        with tracing.span("ffmpeg proxy"):
            pass
    finished = {s.name: s for s in exporter.get_finished_spans()}
    assert finished["index index"].context.trace_id == parent_trace                # même trace que la requête
    assert finished["ffmpeg proxy"].parent.span_id == finished["index index"].context.span_id
    assert entry["trace_id"] == format(parent_trace, "032x") and len(entry["span_id"]) == 16
    q.fail(task, "x")                                                               # nouvelle tentative : même trace
    assert q.reserve("index", 0.1).trace == task.trace


def test_enqueue_creates_producer_parent_of_worker_consumer(spans):
    """Graphe des services (Alloy, servicegraph) : le span CONSUMER du worker a pour parent le span PRODUCER de la
    mise en file (même trace que la requête) ; une tâche refusée par l'anti-doublon est marquée."""
    from opentelemetry.trace import SpanKind
    exporter, provider = spans
    q = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 2, 60, 3600)
    with provider.get_tracer("test").start_as_current_span("POST /assets", kind=SpanKind.SERVER) as http:
        assert q.enqueue("index", "index", "asset-1") is True
        assert q.enqueue("index", "index", "asset-1") is False                      # déjà en file
    task = q.reserve("index", 0.1)
    with tracing.task_span("index", task.type, task.asset_id, 1, task.trace):
        pass
    done = exporter.get_finished_spans()
    producers = [x for x in done if x.kind is SpanKind.PRODUCER]
    consumer = next(x for x in done if x.kind is SpanKind.CONSUMER)
    assert [p.name for p in producers] == ["index publish", "index publish"]
    assert [p.attributes["mam.task.enqueued"] for p in producers] == [True, False]
    assert all(p.parent.span_id == http.get_span_context().span_id for p in producers)
    assert consumer.parent.span_id == producers[0].context.span_id                   # producteur → consommateur
    assert consumer.context.trace_id == http.get_span_context().trace_id
    assert producers[0].attributes["messaging.destination.name"] == "index"


def test_tracing_disabled_without_collector(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.setattr(tracing, "_enabled", False)
    assert tracing.setup_tracing("api") is False and tracing.inject() is None
    q = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 2, 60, 3600)
    q.enqueue("index", "index", "a")
    assert "trace" not in json.loads(q.r.lindex("mam:q:index", 0))                  # tâche inchangée
    with tracing.task_span("index", "index", "a", 1, None) as s:
        assert s is None


def test_known_series_published_at_zero_before_any_event():
    """Les séries attendues existent à 0 dès le démarrage : « 0 » sur les tableaux de bord, pas « No data »."""
    from prometheus_client import generate_latest
    metrics.prime("transcoder")
    metrics.prime("indexer")
    metrics.prime("ingest")
    text = generate_latest().decode()
    assert 'mam_ffmpeg_jobs_total{kind="proxy",outcome="success"}' in text
    assert 'mam_tasks_total{outcome="abandoned",queue="derive",type="pivot"}' in text
    assert 'mam_storage_scans_total{outcome="completed"}' in text and 'mam_storage_scan_files_total{result="pending"}' in text
    assert 'mam_ingest_finalize_total{outcome="failed"}' in text


def test_api_metrics_aggregated_across_worker_processes(tmp_path):
    """API lancée avec plusieurs processus (PROMETHEUS_MULTIPROC_DIR) : un seul sert /metrics (le port ne se partage
    pas), avec les compteurs de TOUS les processus additionnés ; les autres ne plantent pas sur le port pris."""
    import socket
    import subprocess
    import sys
    import urllib.request
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    env = {**__import__("os").environ, "PROMETHEUS_MULTIPROC_DIR": str(tmp_path), "METRICS_ADDR": "127.0.0.1"}
    code = ("import sys, time; from mam import metrics; "
            "metrics.HTTP_REQUESTS.labels('GET', '/assets', '200').inc(int(sys.argv[1])); "
            f"print(metrics.start_metrics_server('api', {port})); sys.stdout.flush(); time.sleep(float(sys.argv[2]))")
    first = subprocess.Popen([sys.executable, "-c", code, "3", "20"], env=env, stdout=subprocess.PIPE, text=True)
    try:
        assert first.stdout.readline().strip() == str(port)                    # sert /metrics
        second = subprocess.run([sys.executable, "-c", code, "4", "0"], env=env, capture_output=True, text=True, timeout=30)
        assert second.returncode == 0 and second.stdout.strip() == "None"       # port pris : rien à servir, pas d'erreur
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read().decode()
        line = next(l for l in body.splitlines() if l.startswith("mam_http_requests_total{") and 'route="/assets"' in l)
        assert float(line.rsplit(" ", 1)[1]) == 7.0                              # 3 + 4 : les deux processus
    finally:
        first.kill()
