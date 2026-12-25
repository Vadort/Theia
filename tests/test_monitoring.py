"""Supervision (Docker Swarm et Compose) : tableaux de bord générés et à jour, alertes complètes, requêtes portant
sur des métriques réellement exposées (mam_* par le code ; les autres relevées sur la pile déployée :
tests/fixtures/compose_exporter_metrics.txt), cibles Prometheus cohérentes (Compose : prometheus.yml ; Swarm :
prometheus.swarm.yml), aucun secret en clair, aucun port publié hors de la boucle locale (Compose)."""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
MON = ROOT / "deploy/monitoring"
COMPOSE = ROOT / "docker-compose.monitoring.yml"
FIXTURE = Path(__file__).resolve().parent / "fixtures/compose_exporter_metrics.txt"
MAM_SERVICES = {"api", "indexer", "transcoder", "search-sync", "ingest", "workflow"}
SWARM_ONLY_JOBS = {"traefik"}                                 # Traefik : production Swarm seulement (stack.prod.yml)
SWARM_SERVICES = MAM_SERVICES | {"transcoder-extra"}       # Swarm : transcodeurs des workers sans ingest
PROMQL_WORDS = {"sum", "max", "min", "avg", "count", "rate", "increase", "irate", "histogram_quantile", "topk", "bottomk",
                "by", "without", "on", "ignoring", "group_left", "group_right", "and", "or", "unless", "bool", "clamp_min",
                "clamp_max", "scalar", "vector", "label_values", "abs", "offset", "time", "absent"}


def metric_names(expr: str) -> set[str]:
    """Noms de métriques d'une expression PromQL (sélecteurs avec ou sans étiquettes)."""
    expr = re.sub(r'"(?:[^"\\]|\\.)*"', '""', expr)                     # valeurs d'étiquettes ignorées
    expr = re.sub(r"\{[^}]*\}", "{}", expr)                              # contenu des sélecteurs ignoré
    expr = re.sub(r"\b(by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)", "", expr)
    names = set()
    for m in re.finditer(r"(?<![\w:.$])([a-zA-Z_:][a-zA-Z0-9_:]*)(?=\s*(\{|\[|\)|$|\s|/|>|<|=|\*|-|\+|,))", expr):
        word = m.group(1)
        if word in PROMQL_WORDS or word.replace(".", "").isdigit() or re.fullmatch(r"\d+[smhd]", word):
            continue
        if expr[m.end():].lstrip().startswith("("):                       # appel de fonction
            continue
        names.add(word)
    return names


def mam_metric_names() -> set[str]:
    """Familles exposées par le code : compteurs de processus et état partagé (collecteur de l'API)."""
    import fakeredis
    from prometheus_client import REGISTRY, CollectorRegistry
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from mam import metrics
    from mam.db import Base
    names = set()
    for fam in REGISTRY.collect():
        for s in fam.samples:
            names.add(s.name)
        names.add(fam.name)
    for m in (metrics.TASKS, metrics.FFMPEG_JOBS, metrics.SCANS, metrics.SCAN_FILES, metrics.INGEST_RECORDINGS,
              metrics.INGEST_BYTES, metrics.INGEST_FINALIZE, metrics.HTTP_REQUESTS, metrics.DERIVATIVE_BYTES,
              metrics.WORKFLOW_STEPS, metrics.WORKFLOW_RUNS, metrics.WORKFLOW_MEDIA, metrics.WORKFLOW_MEDIA_TIME):
        names.add(m._name + "_total")
    for h in (metrics.TASK_DURATION, metrics.FFMPEG_DURATION, metrics.FFPROBE_DURATION, metrics.SCAN_DURATION, metrics.HTTP_DURATION,
              metrics.WORKFLOW_STEP_DURATION, metrics.WORKFLOW_MEDIA_DURATION):
        names |= {h._name + s for s in ("_bucket", "_sum", "_count")}
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    reg = CollectorRegistry()
    reg.register(metrics.StateCollector(sessionmaker(bind=engine), fakeredis.FakeRedis(decode_responses=True), ttl=0))
    names |= {fam.name for fam in reg.collect()}
    return names


def recording_rules() -> set[str]:
    return {r["record"] for r in rules() if "record" in r}


def boards() -> dict:
    return {p.stem: json.loads(p.read_text()) for p in sorted((MON / "grafana/dashboards").glob("*.json"))}


def rules() -> list[dict]:
    out = []
    for f in sorted((MON / "rules").glob("*.yml")):
        for g in yaml.safe_load(f.read_text())["groups"]:
            out += g["rules"]
    return out


def queries() -> list[tuple[str, str]]:
    out = []
    for uid, b in boards().items():
        for p in b["panels"]:
            out += [(f"tableau {uid}", t["expr"]) for t in p.get("targets", [])
                    if "expr" in t and (t.get("datasource") or {}).get("type") != "loki"]          # LogQL : pas de métrique
        out += [(f"tableau {uid}", a["expr"]) for a in b.get("annotations", {}).get("list", []) if "expr" in a]
    out += [(f"règle {r.get('alert') or r.get('record')}", r["expr"]) for r in rules()]
    return out


def test_generated_files_are_up_to_date():
    r = subprocess.run([sys.executable, str(MON / "build_dashboards.py"), "--check"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert set(boards()) == {"mam-overview", "mam-containers", "mam-api", "mam-queues", "mam-video", "mam-indexing",
                             "mam-ingest", "mam-dependencies", "mam-logs", "mam-catalog", "mam-traces", "mam-traefik", "mam-newsroom"}


def test_no_kubernetes_metric_and_mam_metrics_exist():
    exposed, records = mam_metric_names(), recording_rules()
    bad = []
    for where, expr in queries():
        for name in metric_names(expr):
            if name.startswith(("kube_", "kubelet_")):
                bad.append(f"{where} : {name} (Kubernetes)")
            elif name.startswith("mam_") and name not in exposed:
                bad.append(f"{where} : {name} (non exposée)")
            elif name.startswith("mam:") and name not in records:
                bad.append(f"{where} : {name} (règle absente)")
    assert not bad, "\n".join(sorted(set(bad)))


@pytest.mark.skipif(not FIXTURE.exists(), reason="métriques de la pile Compose pas encore relevées")
def test_infrastructure_metrics_really_exposed_by_the_compose_stack():
    seen = {line.strip() for line in FIXTURE.read_text().splitlines() if line.strip() and not line.startswith("#")}
    # Compteurs créés au premier événement seulement (absents tant qu'il n'y en a pas eu) : requêtes en « or vector(0) ».
    lazy = {"minio_s3_requests_errors_total"}
    missing = [f"{where} : {name}" for where, expr in queries() for name in metric_names(expr)
               if not name.startswith(("mam_", "mam:", "traefik_")) and name not in seen | lazy | {"up", "ALERTS"}]
    assert not missing, "métriques absentes :\n" + "\n".join(sorted(set(missing)))


def test_alerts_complete_with_thresholds_and_links():
    names = {b for b in boards()}
    alerts = [r for r in rules() if "alert" in r]
    assert len(alerts) >= 20
    records = {r["record"] for r in rules() if "record" in r}
    for a in alerts:
        assert a["labels"]["component"] == "mam" and a["annotations"]["dashboard"] in names, a["alert"]
        assert "kubernetes." not in a["annotations"]["logs"], a["alert"]
        for t in re.findall(r"mam:threshold:\w+", a["expr"]):
            assert t in records, f"{a['alert']} : seuil {t}"
    assert {"MamServiceDown", "MamContainerMissing", "MamContainerCpuSaturated", "MamContainerMemorySaturated",
            "MamContainerOOMKilled", "MamHostDiskFilling", "MamTasksStuck", "MamTranscodingDelayed"} <= {a["alert"] for a in alerts}


def test_prometheus_targets_match_queries_and_services():
    prom = yaml.safe_load((MON / "prometheus.yml").read_text())
    jobs = {j["job_name"]: j for j in prom["scrape_configs"]}
    for name in ("mam/mam-services", "mam/mam-exporters", "mam/mam-minio", "cadvisor", "node"):
        assert name in jobs, name
    services = {c["labels"]["app"]: c for c in jobs["mam/mam-services"]["static_configs"]}
    assert set(services) == MAM_SERVICES
    assert all(c["labels"]["namespace"] == "mam" and c["targets"] == [f"{app}:9100"] for app, c in services.items())
    compose = yaml.safe_load(COMPOSE.read_text())["services"]
    for svc in MAM_SERVICES:                                                   # METRICS_PORT activé partout
        assert compose[svc]["environment"]["METRICS_PORT"] == "9100", svc
    keep = [r for r in jobs["cadvisor"]["metric_relabel_configs"] if r.get("action") == "keep"]
    assert keep and keep[0]["source_labels"] == ["namespace"]                  # autres projets de l'hôte ignorés
    for where, expr in queries():
        for job in re.findall(r'job="([^"$]+)"', expr):
            assert job in jobs or job in SWARM_ONLY_JOBS, f"{where} : job {job}"


def test_swarm_prometheus_discovers_every_replica_with_the_same_labels():
    """Swarm : chaque réplica découvert par DNS (tasks.mam_<service>), mêmes jobs et étiquettes qu'en Compose."""
    compose_jobs = {j["job_name"] for j in yaml.safe_load((MON / "prometheus.yml").read_text())["scrape_configs"]}
    prom = yaml.safe_load((MON / "prometheus.swarm.yml").read_text())
    jobs = {j["job_name"]: j for j in prom["scrape_configs"]}
    assert set(jobs) == compose_jobs | SWARM_ONLY_JOBS
    assert jobs["traefik"]["dns_sd_configs"] == [{"names": ["tasks.mam_traefik"], "type": "A", "port": 8080}]
    names = jobs["mam/mam-services"]["dns_sd_configs"][0]["names"]
    assert {n.removeprefix("tasks.mam_") for n in names} == SWARM_SERVICES
    relabel = {r["target_label"]: r for r in jobs["mam/mam-services"]["relabel_configs"]}
    assert relabel["namespace"]["replacement"] == "mam" and relabel["app"]["regex"] == r"tasks\.mam_(.+)"
    cadvisor = jobs["cadvisor"]["metric_relabel_configs"]
    assert any(r.get("source_labels") == ["container_label_com_docker_stack_namespace"] for r in cadvisor)
    assert any(r.get("source_labels") == ["container_label_mam_ffmpeg_job"] and r.get("replacement") == "ffmpeg-job" for r in cadvisor)
    stack = yaml.safe_load((ROOT / "deploy/swarm/stack.monitoring.yml").read_text())["services"]
    for svc in SWARM_SERVICES:
        assert stack[svc]["environment"]["METRICS_PORT"] == "9100", svc
    flags = " ".join(stack["cadvisor"]["command"])
    assert "com.docker.swarm.service.name" in flags and "mam.ffmpeg-job" in flags


def test_no_secret_in_clear_and_nothing_published_outside_loopback():
    compose = yaml.safe_load(COMPOSE.read_text())["services"]
    for name, svc in compose.items():
        for port in svc.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), f"{name} : {port}"
        env = svc.get("environment") or {}
        for key, value in env.items():
            if key.endswith("__FILE"):                       # chemin d'un fichier secret, pas une valeur
                assert str(value).startswith("/run/secrets/"), f"{name} : {key}"
            elif re.search(r"PASS|SECRET|TOKEN", key):
                assert str(value).startswith("${"), f"{name} : {key} en clair"
    ds = yaml.safe_load((MON / "grafana/provisioning/datasources/datasources.yml").read_text())["datasources"]
    assert not any(d["type"] == "elasticsearch" for d in ds)                 # logs : Loki, sans secret
    assert not any("secureJsonData" in d for d in ds)
    grafana = yaml.safe_load(COMPOSE.read_text())
    assert grafana["services"]["grafana"]["secrets"] == ["grafana_admin_password"]
    assert grafana["secrets"]["grafana_admin_password"]["file"].endswith("secrets/grafana_admin_password}")
    assert {d["uid"] for d in ds} == {"prometheus", "alertmanager", "mam-loki", "jaeger"}


def test_dashboards_link_logs_and_traces_in_grafana():
    overview = boards()["mam-overview"]
    assert "kibana" not in json.dumps(boards()).lower()
    links = next(p for p in overview["panels"] if p.get("title") == "Services Theia")["fieldConfig"]["defaults"]["links"]
    logs = next(link for link in links if link["title"].startswith("Logs de"))
    assert logs["url"].startswith("/explore?") and "mam-loki" in logs["url"]
    assert any(link["url"].startswith("/d/mam-logs?var-service=") for link in links)
    traces = next(link for link in links if "Jaeger" in link["title"])
    assert traces["url"].startswith("/explore?") and "jaeger" in traces["url"]   # Jaeger non publié : Explore
    assert "jaeger_url" not in json.dumps(boards())


@pytest.mark.skipif(not shutil.which("promtool"), reason="promtool absent")
def test_rules_and_config_valid_for_promtool():
    r = subprocess.run(["promtool", "check", "rules", *map(str, (MON / "rules").glob("*.yml"))], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def _boards():
    import json as _json
    return {f.stem: _json.loads(f.read_text()) for f in sorted((ROOT / "deploy/monitoring/grafana/dashboards").glob("*.json"))}


def test_every_panel_has_title_description_and_unit():
    for uid, board in _boards().items():
        assert board["description"], uid
        for p in board["panels"]:
            if p["type"] in ("row", "text"):
                continue
            assert p.get("title") and p.get("description"), (uid, p.get("title"))
            if p["type"] in ("timeseries", "stat"):
                assert p["fieldConfig"]["defaults"].get("unit"), (uid, p["title"])


def test_overview_sections_and_meaningful_thresholds():
    boards = _boards()
    rows = [p["title"] for p in boards["mam-overview"]["panels"] if p["type"] == "row"]
    assert rows == ["État et disponibilité", "Erreurs", "Performances et retards", "Ressources", "Activité", "Logs récents (Loki)"]
    steps = lambda board, title: [s["value"] for s in next(p for p in boards[board]["panels"] if p.get("title") == title)  # noqa: E731
                                  ["fieldConfig"]["defaults"]["thresholds"]["steps"]]
    assert steps("mam-overview", "Latence API p95") == [None, 1, 2.5]
    assert steps("mam-api", "Latence globale") == [None, 1, 2.5]
    assert steps("mam-containers", "CPU des nœuds") == [None, 0.85, 0.95]
    assert steps("mam-containers", "Disque libre des nœuds") == [None, 0.1, 0.2]
    # compte d'événements : 0 affiché au lieu de « No data »
    jobs = next(p for p in boards["mam-video"]["panels"] if p.get("title") == "Jobs FFmpeg par type et issue")
    assert jobs["fieldConfig"]["defaults"]["noValue"] == "0"


def test_no_nonexistent_metric_and_logs_panels_cover_all_services():
    text = "".join((ROOT / "deploy/monitoring/grafana/dashboards" / f"{b}.json").read_text() for b in _boards())
    assert "minio_s3_requests_errors_total" not in text                  # n'existe pas dans MinIO
    assert "minio_s3_requests_rejected_auth_total" in text
    panels = [p for b in _boards().values() for p in b["panels"] if p["type"] == "logs"]
    assert all(p["datasource"] == {"type": "loki", "uid": "mam-loki"} for p in panels)
    queries = [p["targets"][0]["expr"] for p in panels]
    assert all(q.startswith("{") for q in queries), queries                 # LogQL (sélecteur de flux)
    assert any("ffmpeg-job" in q and "ffmpeg-launcher" in q for q in queries)
    assert any("storage-mounter" in q for q in queries) and any('"ingest"' in q for q in queries)


def test_logs_dashboard_filters_by_service_level_environment_and_text():
    board = _boards()["mam-logs"]
    names = [v["name"] for v in board["templating"]["list"]]
    assert names == ["service", "level", "environment", "search"]
    exprs = [t["expr"] for p in board["panels"] for t in p.get("targets", [])]
    assert all('service=~"$service"' in e for e in exprs)
    assert any('level=~"$level"' in e and 'environment=~"$environment"' in e and "$search" in e for e in exprs)
    assert {p["type"] for p in board["panels"]} >= {"logs", "timeseries", "bargauge"}


def test_live_check_reports_unknown_and_failed_queries(monkeypatch, capsys):
    """--live : requêtes refusées et métriques d'exporter inexistantes = échec ; métrique de Theia non émise = signalée."""
    import importlib.util
    import io
    import json as _json
    import urllib.error
    import urllib.request
    spec = importlib.util.spec_from_file_location("build_dashboards", ROOT / "deploy/monitoring/build_dashboards.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    known = {"up", "mam_http_requests_total"}

    def fake_urlopen(url, data=None, timeout=None):
        if url.endswith("/api/v1/label/__name__/values"):
            return io.BytesIO(_json.dumps({"data": sorted(known)}).encode())
        q = urllib.parse.parse_qs(data.decode())["query"][0]
        if "bad" in q:
            raise urllib.error.HTTPError(url, 422, "Unprocessable Entity", {}, None)
        return io.BytesIO(_json.dumps({"status": "success", "data": {"result": [1] if "up" in q else []}}).encode())
    import urllib.parse  # noqa: F401
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(mod, "queries", lambda: [
        {"board": "B", "panel": "ok", "expr": 'max(up{namespace="mam"})'},
        {"board": "B", "panel": "idle", "expr": 'sum(rate(mam_http_requests_total{namespace="mam"}[5m]))'},
        {"board": "B", "panel": "pending", "expr": 'max(mam_storage_scans{namespace="mam"})'},
        {"board": "B", "panel": "lazy", "expr": 'sum(traces_service_graph_request_failed_total{namespace="mam"})'},
        {"board": "B", "panel": "missing", "expr": 'sum(rate(minio_s3_requests_errors_total{namespace="mam"}[5m]))'},
        {"board": "B", "panel": "refused", "expr": 'bad(up)'}])
    assert mod.live_check("http://prom") == 1
    out = capsys.readouterr().out
    assert "vide   B | idle" in out and "non émise B | pending" in out
    assert "non émise B | lazy | traces_service_graph_request_failed_total" in out       # premier échec pas encore eu
    assert "ERREUR B | missing | minio_s3_requests_errors_total" in out and "ERREUR B | refused" in out
    assert "6 requêtes vérifiées, 2 en erreur" in out


def test_catalog_dashboard_covers_business_indicators():
    board = _boards()["mam-catalog"]
    exprs = " ".join(t["expr"] for p in board["panels"] for t in p.get("targets", []))
    for metric in ("mam_catalog_assets", "mam_catalog_assets_by_codec", "mam_catalog_assets_by_format",
                   "mam_catalog_assets_by_resolution", "mam_catalog_assets_by_duration", "mam_catalog_size_bytes",
                   "mam_catalog_duration_seconds", "mam_catalog_assets_created_daily", "mam_assets"):
        assert metric + "{" in exprs, metric
    titles = {p.get("title") for p in board["panels"]}
    assert {"Médias", "Nombre de médias", "Répartition par codec", "Codecs : nombre et part", "Répartition par format",
            "Répartition par statut", "Résolution des vidéos", "Durée des médias"} <= titles
    codec_table = next(p for p in board["panels"] if p.get("title") == "Codecs : nombre et part")
    assert "/ scalar(sum(" in codec_table["targets"][1]["expr"]                       # pourcentage
    assert 'kind=~"$kind"' in codec_table["targets"][0]["expr"]
    assert [v["name"] for v in board["templating"]["list"]] == ["datasource", "namespace", "kind"]
    pies = [p for p in board["panels"] if p["type"] == "piechart"]
    assert pies and all("percent" in p["options"]["legend"]["values"] for p in pies)


def test_catalog_metrics_exist_in_code():
    import re as _re
    code = (ROOT / "mam/catalog_metrics.py").read_text()
    used = set(_re.findall(r"\b(mam_catalog_[a-z_]+)\{", json.dumps(_boards())))
    assert used and all(f'"{m}"' in code for m in used), used


def test_containers_dashboard_has_kpis_service_filter_and_trends():
    board = _boards()["mam-containers"]
    assert [v["name"] for v in board["templating"]["list"]][-1] == "pod"
    rows = [p["title"] for p in board["panels"] if p["type"] == "row"]
    assert rows[:2] == ["Indicateurs clés", "Plus gros consommateurs"] and "Nœuds" in rows
    container_exprs = [t["expr"] for p in board["panels"] for t in p.get("targets", []) if "container_" in t["expr"]]
    assert container_exprs and all('pod=~"$pod"' in e for e in container_exprs), [e for e in container_exprs if '$pod' not in e]
    assert any("predict_linear" in t["expr"] for p in board["panels"] for t in p.get("targets", []))


def test_swarm_provisions_every_dashboard():
    text = (ROOT / "deploy/swarm/stack.monitoring.yml").read_text()
    for uid in _boards():
        assert f"/etc/mam-dashboards/{uid}.json" in text and f"grafana/dashboards/{uid}.json" in text, uid


def test_traces_dashboard_graph_metrics_and_trace_links():
    """« Theia — Traces » : graphe des services (Node graph construit par PromQL sur les métriques servicegraph d'Alloy :
    cadre des nœuds id/title/mainstat, cadre des liens id/source/target/mainstat/secondarystat), métriques des spans,
    exemplaires reliés à Jaeger, logs d'une trace et lien vers la trace dans Explore."""
    b = _boards()["mam-traces"]
    panels = {p.get("title"): p for p in b["panels"]}
    graph = panels["Graphe des services"]
    assert graph["type"] == "nodeGraph" and [t["refId"] for t in graph["targets"]] == ["nodes", "edges", "edges_failed"]
    assert all(t.get("instant") and t.get("format") == "table" for t in graph["targets"])
    nodes, edges = graph["targets"][0]["expr"], graph["targets"][1]["expr"]
    assert '"title"' in nodes and '"id"' in nodes and "traces_service_graph_request_total" in nodes
    assert all(f'"{f}"' in edges for f in ("source", "target", "id"))
    # Le panneau lit les champs par leur nom : créés par calculateField (organize ne change que le nom affiché).
    made = {t["options"]["alias"] for t in graph["transformations"] if t["id"] == "calculateField"}
    assert made == {"mainstat", "secondarystat"}
    assert graph["transformations"][0] == {"id": "merge", "options": {}, "filter": {"id": "byRefId", "options": "/^edges/"}}
    ex = panels["Traces d'exemple (cliquer sur un point)"]
    assert ex["targets"][0]["exemplar"] is True and "traces_span_metrics_duration_milliseconds_bucket" in ex["targets"][0]["expr"]
    logs = panels["Logs de la trace saisie"]
    assert '$trace_id' in logs["targets"][0]["expr"] and "jaeger" in logs["links"][0]["url"]
    assert not any(p["type"] == "traces" for p in b["panels"])     # variable non appliquée par la source Jaeger (Grafana 12)
    assert {v["name"] for v in b["templating"]["list"]} >= {"namespace", "trace_id"}
    ds = yaml.safe_load((MON / "grafana/provisioning/datasources/datasources.yml").read_text())["datasources"]
    prom = next(d for d in ds if d["uid"] == "prometheus")
    assert prom["jsonData"]["exemplarTraceIdDestinations"] == [{"name": "trace_id", "datasourceUid": "jaeger"}]


def test_traces_go_through_alloy_to_jaeger_and_prometheus():
    """Les services envoient leurs traces à Alloy (Compose et Swarm) ; Prometheus accepte l'écriture distante d'Alloy et
    garde les exemplaires ; sous Swarm, chaque Alloy route les traces par identifiant vers ses pairs (tasks.alloy)."""
    alloy = (ROOT / "deploy/logs/alloy.alloy").read_text()
    for needle in ('otelcol.receiver.otlp "apps"', '"0.0.0.0:4318"', 'otelcol.exporter.loadbalancing "by_trace"',
                   'routing_key = "traceID"', 'otelcol.connector.servicegraph "theia"', 'otelcol.connector.spanmetrics "theia"',
                   "send_exemplars = true", '"http://prometheus:9090/api/v1/write"', '"http://jaeger:4318"',
                   'sys.env("ALLOY_TRACE_PEERS")'):
        assert needle in alloy, needle
    for f in ("docker-compose.monitoring.yml", "deploy/swarm/stack.monitoring.yml"):
        doc = yaml.safe_load((ROOT / f).read_text())
        assert doc["x-otel"]["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://alloy:4318", f
        cmd = doc["services"]["prometheus"]["command"]
        assert "--web.enable-remote-write-receiver" in cmd and "--enable-feature=exemplar-storage" in cmd, f
        assert "ports" not in doc["services"].get("alloy", {}), f                       # OTLP non publié
    logs = yaml.safe_load((ROOT / "deploy/swarm/stack.logs.yml").read_text())
    assert logs["services"]["alloy"]["environment"]["ALLOY_TRACE_PEERS"] == "tasks.alloy"


def test_traefik_dashboard_metrics_and_alerts():
    """Production : Traefik expose ses métriques (réseau interne), Grafana les affiche, alertes Traefik et certificat."""
    prod = (ROOT / "deploy/swarm/stack.prod.yml").read_text()
    assert "--metrics.prometheus=true" in prod and "--metrics.prometheus.entryPoint" not in prod   # point « traefik » :8080
    board = _boards()["mam-traefik"]
    text = json.dumps(board)
    for metric in ("traefik_entrypoint_requests_total", "traefik_service_requests_total", "traefik_tls_certs_not_after",
                   "traefik_open_connections", "traefik_service_server_up", "traefik_config_last_reload_success"):
        assert metric in text, metric
    assert 'job=\\"traefik\\"' in text
    alerts = {r["alert"]: r for r in rules() if "alert" in r}
    assert alerts["MamTraefikDown"]["annotations"]["dashboard"] == "mam-traefik"
    assert "traefik_tls_certs_not_after" in alerts["MamTlsCertificateExpiring"]["expr"]


def test_trace_metrics_of_each_alloy_kept_apart():
    """Swarm : un Alloy par nœud calcule les métriques de ses traces ; séries distinctes par nœud (alloy_node), sinon
    compteurs mélangés et exemplaires rejetés « out-of-order » ; les tableaux de bord les additionnent."""
    alloy = (ROOT / "deploy/logs/alloy.alloy").read_text()
    block = alloy[alloy.index('prometheus.remote_write "traces"'):]
    block = block[:block.index("\n}\n") + 3]
    assert 'alloy_node = coalesce(sys.env("MAM_NODE")' in block
    for where, expr in queries():
        if "traces_" in expr:
            assert re.search(r"\b(sum|max|min|count) by \(", expr), f"{where} : séries par nœud non additionnées"


def test_every_workflow_treatment_has_its_own_metric_label():
    """Une brique ajoutée sans son type comptait comme « other » dans Grafana."""
    import inspect
    import re

    from mam import metrics
    from mam.workflows import media, media_ops
    kinds = set(re.findall(r'"(\w+)": self\._\w+', inspect.getsource(media.MediaRunner._process_job))) - {"op"}
    ops = set(re.findall(r'op == "(\w+)"', inspect.getsource(media_ops.clean_op))) | {"upscale", "downscale"}
    assert len(kinds) > 15 and len(ops) > 6
    assert kinds | ops <= set(metrics.WORKFLOW_MEDIA_KINDS), (kinds | ops) - set(metrics.WORKFLOW_MEDIA_KINDS)


def test_queues_and_video_boards_do_not_repeat_each_other():
    exprs = {b: {t["expr"] for p in _boards()[b]["panels"] for t in p.get("targets", [])} for b in ("mam-queues", "mam-video")}
    assert not exprs["mam-queues"] & exprs["mam-video"]
    assert not any("mam_workflow_media" in e or "mam_ffmpeg" in e for e in exprs["mam-queues"])


def test_waiting_treatments_are_counted_under_their_own_name(tmp_path):
    """Le travail « op » porte le nom de son traitement, comme dans les compteurs du transcoder."""
    import fakeredis
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from mam import metrics
    from mam.models import Base, WorkflowMediaJob
    engine = create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as s:
        for kind, params in (("op", {"op": "upscale"}), ("op", {"op": "upscale"}), ("op", {"op": "inconnu"}), ("qc", {})):
            s.add(WorkflowMediaJob(kind=kind, params=params, status="pending"))
        s.commit()
    c = metrics.StateCollector(Session, fakeredis.FakeRedis(decode_responses=True), ttl=0)
    got = {(x.labels["kind"], x.labels["status"]): x.value for m in c.collect() if m.name == "mam_workflow_media_jobs" for x in m.samples}
    assert got == {("upscale", "pending"): 2, ("other", "pending"): 1, ("qc", "pending"): 1, ("all", "pending"): 4, ("all", "processing"): 0}
