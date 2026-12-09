"""Collecte des logs (Grafana Alloy → Loki → Grafana) : vérifications statiques, et test d'intégration réel (Loki et
Alloy en conteneurs, conteneurs « Theia » simulés) quand Docker et les images sont disponibles."""
import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ALLOY = ROOT / "deploy/logs/alloy.alloy"
LOKI = ROOT / "deploy/logs/loki.yml"


def _compose(name):
    return yaml.safe_load((ROOT / name).read_text())


def _image(name, service):
    return _compose(name)["services"][service]["image"]


# --- Statique -----------------------------------------------------------------------------------------------

def test_elastic_log_stack_removed():
    logs = _compose("docker-compose.logs.yml")["services"]
    assert set(logs) == {"loki", "alloy"}
    for gone in ("deploy/logs/filebeat.yml", "deploy/logs/kibana-objects.ndjson", "scripts/logs-setup.sh"):
        assert not (ROOT / gone).exists(), gone
    for name in ("docker-compose.logs.yml", "docker-compose.monitoring.yml", "deploy/swarm/stack.logs.yml",
                 "deploy/swarm/stack.monitoring.yml", "deploy/swarm/stack.local.observability.yml",
                 "deploy/swarm/stack.prod.observability.yml", ".env.example", "scripts/swarm.sh"):
        text = (ROOT / name).read_text().lower()
        assert "kibana" not in text and "filebeat" not in text, name
    # Elasticsearch reste le moteur de recherche des médias.
    assert "elasticsearch" in _compose("docker-compose.yml")["services"]


def test_pinned_images_same_for_compose_and_swarm():
    for svc in ("loki", "alloy"):
        compose, swarm = _image("docker-compose.logs.yml", svc), _image("deploy/swarm/stack.logs.yml", svc)
        assert compose == swarm and re.search(r":v?\d+\.\d+\.\d+$", compose), (compose, swarm)


def test_loki_not_published_and_without_secrets():
    for name in ("docker-compose.logs.yml", "deploy/swarm/stack.logs.yml"):
        for svc_name, svc in _compose(name)["services"].items():
            assert "ports" not in svc, f"{name}:{svc_name} publié"
            assert "env_file" not in svc, f"{name}:{svc_name} recevrait tous les secrets de Theia"
            for key in svc.get("environment") or {}:
                assert not re.search(r"PASSWORD|SECRET|TOKEN|KEY", key), (name, key)


def test_loki_retention_and_storage():
    cfg = yaml.safe_load(LOKI.read_text())
    assert cfg["auth_enabled"] is False                       # réseau interne seulement (aucun port publié)
    assert cfg["limits_config"]["retention_period"] == "${LOGS_RETENTION_DAYS:-7}d"
    # Journal d'audit : rétention propre (label category="audit" posé par Alloy), même durée qu'en base.
    assert cfg["limits_config"]["retention_stream"] == [
        {"selector": '{category="audit"}', "priority": 1, "period": "${AUDIT_RETENTION_DAYS:-90}d"}]
    for f in ("docker-compose.logs.yml", "deploy/swarm/stack.logs.yml"):
        assert _compose(f)["services"]["loki"]["environment"]["AUDIT_RETENTION_DAYS"] == "${AUDIT_RETENTION_DAYS:-90}"
    assert cfg["compactor"]["retention_enabled"] is True and cfg["limits_config"]["allow_structured_metadata"] is True
    assert cfg["schema_config"]["configs"][0]["schema"] == "v13" and cfg["analytics"]["reporting_enabled"] is False
    logs = _compose("docker-compose.logs.yml")["services"]["loki"]
    assert "-config.expand-env=true" in logs["command"] and "lokidata:/loki" in logs["volumes"]


def test_alloy_scope_labels_and_target():
    text = ALLOY.read_text()
    assert "com_docker_compose_project" in text and "com_docker_stack_namespace" in text and "mam_ffmpeg_job" in text
    assert 'url = "http://loki:3100/loki/api/v1/push"' in text
    assert 'drop_counter_reason = "ffmpeg_progress"' in text
    assert text.count('drop_counter_reason = "loki_query_canceled"') == 2           # requêtes annulées par Grafana
    assert re.search(r'stage\.drop \{\s*older_than\s*= "167h"', text)                  # < reject_old_samples_max_age (168h)
    assert re.search(r"stage\.labels\s*\{\s*values\s*=\s*\{level = \"\"\}", text)
    assert "stage.structured_metadata" in text and "trace_id" in text
    # Aucune donnée à forte cardinalité en label (identifiants en métadonnées structurées).
    labels = set(re.findall(r'target_label\s*=\s*"([a-z_]+)"', text))
    assert labels == {"service", "stream"}, labels
    assert re.search(r'stage\.static_labels\s*\{\s*values\s*=\s*\{category = "audit"\}', text)   # une seule valeur


def test_alloy_matches_theia_json_log_lines():
    """La sélection des logs JSON de Theia (ligne commençant par {"ts": ) reconnaît la sortie réelle de mam/logs.py."""
    from mam.logs import JsonFormatter
    for service in ("storage-mounter", "ffmpeg-launcher", "api"):
        line = JsonFormatter(service).format(logging.LogRecord("x", logging.INFO, __file__, 1, "message", (), None))
        assert re.match(r'^\{"ts": ', line), line[:40]
    assert r'|~ \"^\\\\{\\\"ts\\\": \""' in ALLOY.read_text()


def test_env_example_lists_logs_variables():
    text = (ROOT / ".env.example").read_text()
    for var in ("LOGS_RETENTION_DAYS", "AUDIT_RETENTION_DAYS", "LOKI_MEMORY", "ALLOY_MEMORY"):
        assert f"\n{var}=" in text
    for gone in ("KIBANA_SYSTEM_PASSWORD", "FILEBEAT_PASSWORD", "KIBANA_USER_PASSWORD", "GRAFANA_ES_PASSWORD", "KIBANA_PUBLIC_URL"):
        assert gone not in text


def test_elastic_cleanup_script_is_dry_run_by_default_and_spares_search_index():
    script = ROOT / "scripts/elastic-logs-cleanup.sh"
    subprocess.run(["bash", "-n", str(script)], check=True)
    text = script.read_text()
    assert "APPLY=0" in text and '"$APPLY" = 0' in text                       # inventaire seul par défaut
    assert '"elastic:$ELASTIC_PASSWORD"' in text and "ES_PASSWORD=" not in text  # mot de passe lu dans le conteneur
    deletes = re.findall(r'es DELETE "([^"]+)"', text)
    allowed = ("/_data_stream/$ds", "/$idx", "/_index_template/logs-mam", "/_ilm/policy/mam-logs")
    assert deletes and all(d in allowed for d in deletes), deletes
    assert "mam-assets" in text                                                # index de recherche affiché, jamais supprimé


# --- Intégration réelle (Docker) ----------------------------------------------------------------------------

def _docker_ok() -> bool:
    if not shutil.which("docker"):
        return False
    images = [_image("docker-compose.logs.yml", s) for s in ("loki", "alloy")] + ["alpine:latest", "curlimages/curl:8.11.1"]
    return all(subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode == 0 for i in images)


@pytest.mark.skipif(not _docker_ok(), reason="Docker ou images Loki/Alloy/alpine/curl absents (pas de téléchargement en test)")
def test_pipeline_end_to_end_with_real_loki_and_alloy():
    tag = uuid.uuid4().hex[:6]
    net, names = f"mam-logtest-{tag}", []

    def run(*args, check=True):
        return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=120)

    def start(name, *args):
        names.append(name)
        run("run", "-d", "--name", name, *args)

    def query(expr):
        out = run("run", "--rm", "--network", net, "curlimages/curl:8.11.1", "-sG", "http://loki:3100/loki/api/v1/query_range",
                  "--data-urlencode", f"query={expr}", "--data-urlencode", "since=10m", "--data-urlencode", "limit=100").stdout
        return json.loads(out)["data"]["result"]

    run("network", "create", net)
    try:
        start(f"lt-loki-{tag}", "--network", net, "--network-alias", "loki", "-e", "LOGS_RETENTION_DAYS=3",
              "-v", f"{LOKI}:/etc/loki/loki.yml:ro", _image("docker-compose.logs.yml", "loki"),
              "-config.file=/etc/loki/loki.yml", "-config.expand-env=true")
        # Alloy porte lui-même les étiquettes Compose « mam/alloy » : il doit s'exclure.
        start(f"lt-alloy-{tag}", "--network", net, "-e", "MAM_ENV=test", "-v", f"{ALLOY}:/etc/alloy/config.alloy:ro",
              "-v", "/var/run/docker.sock:/var/run/docker.sock:ro", "--label", "com.docker.compose.project=mam",
              "--label", "com.docker.compose.service=alloy", _image("docker-compose.logs.yml", "alloy"),
              "run", "--storage.path=/var/lib/alloy/data", "/etc/alloy/config.alloy")
        time.sleep(12)
        api_line = json.dumps({"ts": "2026-11-30T20:00:00.000+00:00", "level": "error", "service": "api", "message": "boom",
                               "trace_id": f"trace{tag}", "request_id": "r1", "event": "test_event"})
        audit_line = json.dumps({"ts": "2026-11-30T20:00:01.000+00:00", "level": "info", "service": "api", "message": "login",
                                 "event": "audit", "action": "login", "outcome": "success"})
        start(f"lt-api-{tag}", "--label", "com.docker.compose.project=mam", "--label", "com.docker.compose.service=api",
              "alpine:latest", "sh", "-c", f"echo '{api_line}'; echo '{{\"ts\": \"x\", \"level\": \"info\", \"message\": \"ok\"}}'; "
              f"echo '{audit_line}'; sleep 40")
        start(f"lt-job-{tag}", "--label", "com.docker.compose.project=mam", "--label", "com.docker.compose.service=transcoder",
              "--label", "mam.ffmpeg-job=job42", "alpine:latest", "sh", "-c", "echo frame=1; echo out_time_ms=2; echo 'Error opening input' >&2; sleep 40")
        start(f"lt-prom-{tag}", "--label", "com.docker.stack.namespace=mam", "--label", "com.docker.swarm.service.name=mam_prometheus",
              "alpine:latest", "sh", "-c", "echo 'ts=1 caller=x level=warn msg=\"disque lent\"'; sleep 40")
        start(f"lt-foreign-{tag}", "alpine:latest", "sh", "-c", f"echo 'etranger {tag}'; sleep 40")
        # Loki : requêtes annulées par Grafana (sans conséquence) ignorées, une vraie erreur conservée.
        canceled = ('{"addr":"127.0.0.1:9096","caller":"scheduler_processor.go:111","component":"querier","err":"rpc error: code = '
                    'Canceled desc = context canceled","level":"error","msg":"error processing requests from scheduler","ts":"x"}')
        eof = ('{"addr":"127.0.0.1:9096","caller":"scheduler_processor.go:175","component":"querier","err":"EOF","level":"error",'
               '"msg":"error notifying scheduler about finished query","org_id":"fake","ts":"x"}')
        real = '{"caller":"x.go:1","level":"error","msg":"error querying store","err":"disk full","ts":"x"}'
        start(f"lt-lokilogs-{tag}", "--label", "com.docker.compose.project=mam", "--label", "com.docker.compose.service=loki",
              "alpine:latest", "sh", "-c", f"echo '{canceled}'; echo '{eof}'; echo '{real}'; sleep 40")

        deadline = time.time() + 60
        while time.time() < deadline and len({r["stream"]["service"] for r in query('{service=~".+"}')}) < 4:
            time.sleep(3)
        errors = query('{service="api", level="error"}')
        assert len(errors) == 1 and errors[0]["stream"]["environment"] == "test" and errors[0]["stream"]["stream"] == "stdout"
        assert query(f'{{service="api"}} | trace_id="trace{tag}"'), "trace_id non filtrable (métadonnée structurée)"
        assert sum(len(r["values"]) for r in query('{service="api", level="info"}')) == 2
        audit = query('{category="audit"}')                                         # rétention propre dans Loki
        assert [json.loads(v[1])["action"] for r in audit for v in r["values"]] == ["login"] and audit[0]["stream"]["service"] == "api"
        job = query('{service="ffmpeg-job"}')
        assert [v[1] for r in job for v in r["values"]] == ["Error opening input"] and job[0]["stream"]["level"] == "error"
        prom = query('{service="prometheus"}')
        assert prom and prom[0]["stream"]["level"] == "warning"                      # Swarm : préfixe « mam_ » retiré
        assert not query(f'{{service=~".+"}} |= "etranger {tag}"'), "conteneur étranger à Theia collecté"
        assert not query('{service="alloy"}'), "Alloy collecte ses propres logs"
        loki_lines = [json.loads(v[1])["msg"] for r in query('{service="loki"}') for v in r["values"]]
        assert loki_lines == ["error querying store"], loki_lines                    # requêtes annulées : ignorées
    finally:
        for n in names:
            run("rm", "-f", n, check=False)
        run("network", "rm", net, check=False)


# --- Traces : Alloy (graphe des services, métriques des spans) → Prometheus et Jaeger, en conteneurs réels -----

def _trace_images():
    mon = _compose("docker-compose.monitoring.yml")["services"]
    return {"alloy": _image("docker-compose.logs.yml", "alloy"), "prometheus": mon["prometheus"]["image"], "jaeger": mon["jaeger"]["image"]}


def _trace_docker_ok() -> bool:
    return bool(shutil.which("docker")) and all(
        subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode == 0
        for i in [*_trace_images().values(), "curlimages/curl:8.11.1"])


def _otlp(trace_id: str, service: str, spans: list) -> str:
    """Requête OTLP/JSON d'un service : spans (span_id, parent, nom, kind OTLP, attributs, début ms, fin ms, erreur)."""
    t0 = time.time_ns()
    out = []
    for sid, parent, name, kind, attrs, start, end, err in spans:
        sp = {"traceId": trace_id, "spanId": sid, "name": name, "kind": kind,
              "startTimeUnixNano": str(t0 + start * 1_000_000), "endTimeUnixNano": str(t0 + end * 1_000_000),
              "attributes": [{"key": k, "value": {"stringValue": v}} for k, v in attrs.items()]}
        if parent:
            sp["parentSpanId"] = parent
        if err:
            sp["status"] = {"code": 2}
        out.append(sp)
    return json.dumps({"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
                                          "scopeSpans": [{"scope": {"name": "mam"}, "spans": out}]}]})


@pytest.mark.skipif(not _trace_docker_ok(), reason="Docker ou images Alloy/Prometheus/Jaeger/curl absents (pas de téléchargement en test)")
def test_traces_service_graph_end_to_end_with_real_alloy_prometheus_jaeger(tmp_path):
    """Une trace envoyée par trois processus distincts (API, indexer, transcoder), comme en production : Alloy relie
    API → indexer → transcoder (spans PRODUCER/CONSUMER des files), user → API et API → elasticsearch (nœuds
    virtuels), compte l'échec du transcodage, écrit ces métriques et des exemplaires dans Prometheus, et transmet la
    trace complète à Jaeger."""
    tag = uuid.uuid4().hex[:6]
    net, names, img = f"mam-tracetest-{tag}", [], _trace_images()
    mon = ROOT / "deploy/monitoring"

    def run(*args, check=True):
        return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=120)

    def start(name, *args):
        names.append(name)
        run("run", "-d", "--name", name, *args)

    def curl(*args):
        return run("run", "--rm", "--network", net, "--user", f"{os.getuid()}", "-v", f"{tmp_path}:/d:ro",   # lecture de tmp_path
                   "curlimages/curl:8.11.1", "-s", *args).stdout

    def prom(expr):
        return json.loads(curl("-G", "http://prometheus:9090/api/v1/query", "--data-urlencode", f"query={expr}"))["data"]["result"]

    (tmp_path / "prom.yml").write_text("global: {scrape_interval: 15s}\n")
    prom_cmd = next(c for c in _compose("docker-compose.monitoring.yml")["services"]["prometheus"]["command"]
                    if c.startswith("--enable-feature"))
    run("network", "create", net)
    try:
        start(f"tt-prom-{tag}", "--network", net, "--network-alias", "prometheus", "-v", f"{tmp_path}/prom.yml:/etc/prometheus/p.yml:ro",
              img["prometheus"], "--config.file=/etc/prometheus/p.yml", "--web.enable-remote-write-receiver", prom_cmd)
        start(f"tt-jaeger-{tag}", "--network", net, "--network-alias", "jaeger", "-v", f"{mon}/jaeger.yml:/etc/jaeger/config.yaml:ro",
              img["jaeger"], "--config", "/etc/jaeger/config.yaml")
        start(f"tt-alloy-{tag}", "--network", net, "--network-alias", "alloy", "-v", f"{ALLOY}:/etc/alloy/config.alloy:ro",
              img["alloy"], "run", "--storage.path=/var/lib/alloy/data", "/etc/alloy/config.alloy")
        time.sleep(12)
        tid = uuid.uuid4().hex
        s = {k: uuid.uuid4().hex[:16] for k in ("http", "pub_index", "es", "index", "pub_derive", "proxy")}
        redis = lambda q: {"messaging.system": "redis", "messaging.destination.name": q}           # noqa: E731
        sends = {
            "api": _otlp(tid, "mam-api", [
                (s["http"], None, "POST /assets", 2, {"http.request.method": "POST"}, 0, 80, False),
                (s["pub_index"], s["http"], "index publish", 4, redis("index"), 10, 12, False),
                (s["es"], s["http"], "POST", 1, {"db.system": "elasticsearch", "server.address": "elasticsearch"}, 20, 40, False)]),
            "indexer": _otlp(tid, "mam-indexer", [
                (s["index"], s["pub_index"], "index index", 5, redis("index"), 100, 400, False),
                (s["pub_derive"], s["index"], "derive publish", 4, redis("derive"), 300, 302, False)]),
            "transcoder": _otlp(tid, "mam-transcoder", [
                (s["proxy"], s["pub_derive"], "derive proxy", 5, redis("derive"), 500, 2500, True)]),
        }
        for name, body in sends.items():                                       # envois séparés, comme trois processus
            (tmp_path / f"{name}.json").write_text(body)
            code = curl("-o", "/dev/null", "-w", "%{http_code}", "-H", "Content-Type: application/json",
                        "--data", f"@/d/{name}.json", "http://alloy:4318/v1/traces")
            assert code == "200", (name, code)

        want = {("mam-api", "mam-indexer"), ("mam-indexer", "mam-transcoder"), ("user", "mam-api"), ("mam-api", "elasticsearch")}
        edges: set = set()
        deadline = time.time() + 200                                           # nœuds virtuels : à l'expiration (2 min)
        while time.time() < deadline and not want <= edges:
            edges = {(r["metric"]["client"], r["metric"]["server"]) for r in prom("traces_service_graph_request_total")}
            time.sleep(5)
        assert want <= edges, edges
        failed = {(r["metric"]["client"], r["metric"]["server"]) for r in prom("traces_service_graph_request_failed_total")}
        assert failed == {("mam-indexer", "mam-transcoder")}
        kinds = {(r["metric"]["service_name"], r["metric"]["span_kind"]) for r in prom("traces_span_metrics_calls_total")}
        assert ("mam-api", "SPAN_KIND_CLIENT") in kinds                        # appel Elasticsearch : INTERNAL → CLIENT
        assert ("mam-indexer", "SPAN_KIND_CONSUMER") in kinds and ("mam-api", "SPAN_KIND_PRODUCER") in kinds
        now = int(time.time())
        ex = json.loads(curl("-G", "http://prometheus:9090/api/v1/query_exemplars", "--data-urlencode",
                             "query=traces_span_metrics_duration_milliseconds_bucket", "--data-urlencode", f"start={now - 900}",
                             "--data-urlencode", f"end={now}"))["data"]
        assert tid in {e["labels"].get("trace_id") for series in ex for e in series["exemplars"]}
        trace = json.loads(curl(f"http://jaeger:16686/api/v3/traces/{tid}"))
        names_in_jaeger = sorted(sp["name"] for rs in trace["result"]["resourceSpans"] for ss in rs["scopeSpans"] for sp in ss["spans"])
        assert names_in_jaeger == sorted(["POST /assets", "index publish", "POST", "index index", "derive publish", "derive proxy"])
    finally:
        for n in names:
            run("rm", "-f", n, check=False)
        run("network", "rm", net, check=False)
