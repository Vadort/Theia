"""Supervision Kubernetes : les tableaux de bord et les alertes ne portent que sur des métriques réellement
exposées (mam_* par le code, les autres relevées sur un vrai cluster Minikube avec les exporters
déployés : tests/fixtures/exporter_metrics.txt), tableaux de bord à jour, alertes complètes, aucun secret
en clair dans les fichiers de supervision ; règles validées par promtool et rendu kustomize si disponibles."""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
GRAFANA = ROOT / "deploy/k8s/monitoring/grafana"
COMPONENT = ROOT / "deploy/k8s/components/observability"
FIXTURE = Path(__file__).resolve().parent / "fixtures/exporter_metrics.txt"
PROMQL_WORDS = {"sum", "max", "min", "avg", "count", "rate", "increase", "irate", "histogram_quantile", "topk", "bottomk",
                "by", "without", "on", "ignoring", "group_left", "group_right", "and", "or", "unless", "bool", "clamp_min",
                "clamp_max", "scalar", "vector", "label_values", "abs", "offset", "time", "absent"}


def dashboards() -> dict:
    return {p.stem: json.loads(p.read_text()) for p in sorted((GRAFANA / "dashboards").glob("*.json"))}


def panel_exprs(board: dict) -> list[str]:
    out = []
    for p in board["panels"]:
        for t in p.get("targets", []):
            if "expr" in t:
                out.append(t["expr"])
    out += [a["expr"] for a in board.get("annotations", {}).get("list", []) if "expr" in a]
    return out


def rules() -> list[dict]:
    out = []
    for name in ("alerts.yaml", "alert-thresholds.yaml"):
        doc = yaml.safe_load((COMPONENT / name).read_text())
        for g in doc["spec"]["groups"]:
            out += g["rules"]
    return out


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
              metrics.INGEST_BYTES, metrics.INGEST_FINALIZE, metrics.HTTP_REQUESTS, metrics.DERIVATIVE_BYTES):
        names.add(m._name + "_total")
    for h in (metrics.TASK_DURATION, metrics.FFMPEG_DURATION, metrics.FFPROBE_DURATION, metrics.SCAN_DURATION, metrics.HTTP_DURATION):
        names |= {h._name + s for s in ("_bucket", "_sum", "_count")}
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    reg = CollectorRegistry()
    reg.register(metrics.StateCollector(sessionmaker(bind=engine), fakeredis.FakeRedis(decode_responses=True), ttl=0))
    names |= {fam.name for fam in reg.collect()}
    return names


def recording_rules() -> set[str]:
    return {r["record"] for r in rules() if "record" in r}


def exporter_metric_names() -> set[str]:
    return {line.strip() for line in FIXTURE.read_text().splitlines() if line.strip() and not line.startswith("#")}


def all_queries() -> list[tuple[str, str]]:
    out = [(f"tableau {uid}", e) for uid, b in dashboards().items() for e in panel_exprs(b)]
    out += [(f"alerte {r['alert']}", r["expr"]) for r in rules() if "alert" in r]
    return out


def test_dashboards_are_generated_and_up_to_date():
    r = subprocess.run([sys.executable, str(GRAFANA / "build_dashboards.py"), "--check"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    kust = yaml.safe_load((GRAFANA / "kustomization.yaml").read_text())
    listed = {f.split("/")[-1] for g in kust["configMapGenerator"] for f in g["files"] if f.endswith(".json")}
    assert listed == {f"{uid}.json" for uid in dashboards()}                       # tous provisionnés


def test_every_queried_mam_metric_is_exposed_by_the_code():
    mam, records = mam_metric_names(), recording_rules()
    missing = [f"{where} : {name}" for where, expr in all_queries() for name in metric_names(expr)
               if (name.startswith("mam:") and name not in records) or (name.startswith("mam_") and name not in mam)]
    assert not missing, "métriques absentes :\n" + "\n".join(sorted(set(missing)))


@pytest.mark.skipif(not exporter_metric_names(), reason="liste des métriques Kubernetes/exporters pas encore relevée sur Minikube")
def test_every_queried_infrastructure_metric_is_really_exposed():
    exporters = exporter_metric_names()
    missing = []
    for where, expr in all_queries():
        for name in metric_names(expr):
            if name.startswith(("mam:", "mam_")):
                continue
            ok = name in exporters or name in ("up", "ALERTS")
            if not ok:
                missing.append(f"{where} : {name}")
    assert not missing, "métriques absentes :\n" + "\n".join(sorted(set(missing)))


def test_metric_name_parser():
    assert metric_names('sum by (app) (rate(mam_http_requests_total{status=~"5.."}[5m])) / clamp_min(sum(x_total), 1e-9)') == \
        {"mam_http_requests_total", "x_total"}
    assert metric_names('histogram_quantile(0.95, sum by (le) (rate(a_bucket{ns="$namespace"}[5m]))) > scalar(mam:threshold:x)') == \
        {"a_bucket", "mam:threshold:x"}
    assert metric_names("up{job=\"mam/x\"} == 0") == {"up"}


def test_alerts_are_complete_and_thresholds_configurable():
    boards = set(dashboards())
    records = recording_rules()
    alerts = [r for r in rules() if "alert" in r]
    assert len(alerts) >= 15
    for a in alerts:
        assert a["labels"]["component"] == "mam" and a["labels"]["severity"] in ("critical", "warning", "info"), a["alert"]
        ann = a["annotations"]
        assert ann["summary"] and ann["description"] and ann["logs"] and ann["runbook"], a["alert"]
        assert ann["dashboard"] in boards, f"{a['alert']} : tableau {ann['dashboard']} inconnu"
        for name in re.findall(r"mam:threshold:\w+", a["expr"]):
            assert name in records, f"{a['alert']} : seuil {name} non défini"
    # couverture demandée : pannes, erreurs répétées, saturation, tâches bloquées, retards
    names = {a["alert"] for a in alerts}
    assert {"MamServiceDown", "MamDependencyDown", "MamApiErrorRateHigh", "MamTasksAbandoned", "MamFfmpegFailures",
            "MamContainerCpuSaturated", "MamContainerMemorySaturated", "MamTasksStuck", "MamIndexingDelayed",
            "MamTranscodingDelayed"} <= names


def test_no_plaintext_secret_in_monitoring_files():
    files = [*COMPONENT.glob("*.y*ml"), *GRAFANA.glob("*.y*ml"), *(ROOT / "deploy/k8s/monitoring/kube-prometheus-stack").glob("*.yaml"),
             ROOT / "deploy/k8s/overlays/minikube-observability/kustomization.yaml"]
    for f in files:
        text = f.read_text()
        for m in re.finditer(r"(?im)^\s*[\w.-]*(password|passwd|secret|token|apikey)[\w.-]*\s*:\s*(\S.*)$", text):
            value = m.group(2).strip().strip("'\"")
            if re.match(r"\s*(existingSecret|envFromSecret|secretName|secretRef)\b", m.group(0)):
                continue                                                  # nom d'un secret Kubernetes, pas une valeur
            assert value.startswith(("$", "{", "[")) or value in ("", "true", "false") or "secretKeyRef" in value \
                or value.endswith(("_PASSWORD", "-password")) or m.group(0).strip().startswith("#"), f"{f.name} : {m.group(0).strip()}"
    ds = yaml.safe_load((GRAFANA / "datasources.yaml").read_text())
    es = next(d for d in ds["datasources"] if d["type"] == "elasticsearch")
    assert es["secureJsonData"]["basicAuthPassword"] == "$MAM_GRAFANA_ES_PASSWORD"


def test_links_between_logs_traces_and_services():
    ds = {d["uid"]: d for d in yaml.safe_load((GRAFANA / "datasources.yaml").read_text())["datasources"]}
    assert ds["mam-logs"]["jsonData"]["dataLinks"][0] == {"field": "trace.id", "datasourceUid": "jaeger", "url": "${__value.raw}"}
    assert ds["jaeger"]["jsonData"]["tracesToLogsV2"]["datasourceUid"] == "mam-logs"
    overview = dashboards()["mam-overview"]
    titles = {link["title"] for link in overview["links"]}
    assert {"Logs (Grafana)", "Kibana", "Jaeger", "Alertes"} <= titles
    services = next(p for p in overview["panels"] if p.get("title") == "Services MAM")
    links = services["fieldConfig"]["defaults"]["links"]
    assert any("Jaeger" in link["title"] for link in links) and any("Kibana" in link["title"] for link in links)


@pytest.mark.skipif(not shutil.which("promtool"), reason="promtool absent")
def test_rules_valid_for_promtool(tmp_path):
    groups = []
    for name in ("alerts.yaml", "alert-thresholds.yaml"):
        groups += yaml.safe_load((COMPONENT / name).read_text())["spec"]["groups"]
    f = tmp_path / "rules.yaml"
    f.write_text(yaml.safe_dump({"groups": groups}, allow_unicode=True))
    r = subprocess.run(["promtool", "check", "rules", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.skipif(not shutil.which("kubectl"), reason="kubectl absent")
def test_kustomize_renders_observability():
    for path in ("deploy/k8s/overlays/minikube-observability", "deploy/k8s/monitoring/grafana", "deploy/k8s/overlays/minikube"):
        r = subprocess.run(["kubectl", "kustomize", str(ROOT / path)], capture_output=True, text=True)
        assert r.returncode == 0, f"{path} : {r.stderr}"
