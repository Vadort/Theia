"""Supervision Docker Compose (docker-compose.monitoring.yml) : tableaux de bord et règles générés et à jour,
sans métrique Kubernetes, portant sur des métriques réellement exposées (mam_* par le code ; les autres
relevées sur la pile Compose déployée : tests/fixtures/compose_exporter_metrics.txt), cibles Prometheus
cohérentes avec les requêtes, aucun secret en clair, aucun port publié hors de la boucle locale."""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from test_monitoring import mam_metric_names, metric_names, recording_rules

ROOT = Path(__file__).resolve().parent.parent
MON = ROOT / "deploy/monitoring"
COMPOSE = ROOT / "docker-compose.monitoring.yml"
FIXTURE = Path(__file__).resolve().parent / "fixtures/compose_exporter_metrics.txt"
MAM_SERVICES = {"api", "indexer", "transcoder", "search-sync", "ingest"}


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
            out += [(f"tableau {uid}", t["expr"]) for t in p.get("targets", []) if "expr" in t]
        out += [(f"tableau {uid}", a["expr"]) for a in b.get("annotations", {}).get("list", []) if "expr" in a]
    out += [(f"règle {r.get('alert') or r.get('record')}", r["expr"]) for r in rules()]
    return out


def test_generated_files_are_up_to_date():
    for script in (ROOT / "deploy/k8s/monitoring/grafana/build_dashboards.py", MON / "build_rules.py"):
        r = subprocess.run([sys.executable, str(script), "--check"], capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr
    assert set(boards()) == {"mam-overview", "mam-containers", "mam-api", "mam-queues", "mam-video", "mam-indexing",
                             "mam-ingest", "mam-dependencies"}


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
               if not name.startswith(("mam_", "mam:")) and name not in seen | lazy | {"up", "ALERTS"}]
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
            assert job in jobs, f"{where} : job {job}"


def test_no_secret_in_clear_and_nothing_published_outside_loopback():
    compose = yaml.safe_load(COMPOSE.read_text())["services"]
    for name, svc in compose.items():
        for port in svc.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), f"{name} : {port}"
        env = svc.get("environment") or {}
        for key, value in env.items():
            if re.search(r"PASS|SECRET|TOKEN", key):
                assert str(value).startswith("${"), f"{name} : {key} en clair"
    ds = yaml.safe_load((MON / "grafana/provisioning/datasources/datasources.yml").read_text())["datasources"]
    es = next(d for d in ds if d["type"] == "elasticsearch")
    assert es["secureJsonData"]["basicAuthPassword"] == "$MAM_GRAFANA_ES_PASSWORD"
    assert {d["uid"] for d in ds} == {"prometheus", "alertmanager", "mam-logs", "jaeger"}


def test_compose_dashboards_link_logs_traces_and_kibana():
    overview = boards()["mam-overview"]
    kibana = next(v for v in overview["templating"]["list"] if v["name"] == "kibana_url")
    assert kibana["query"] == "__KIBANA_URL__"                                # remplacé au démarrage de Grafana
    links = next(p for p in overview["panels"] if p.get("title") == "Services MAM")["fieldConfig"]["defaults"]["links"]
    traces = next(link for link in links if "Jaeger" in link["title"])
    assert traces["url"].startswith("/explore?") and "jaeger" in traces["url"]   # Jaeger non publié : Explore
    assert "jaeger_url" not in json.dumps(boards())


@pytest.mark.skipif(not shutil.which("promtool"), reason="promtool absent")
def test_rules_and_config_valid_for_promtool():
    r = subprocess.run(["promtool", "check", "rules", *map(str, (MON / "rules").glob("*.yml"))], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
