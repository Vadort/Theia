#!/usr/bin/env python3
"""Génère les tableaux de bord Grafana du MAM (dashboards/*.json) à partir de cette description unique.

    python3 deploy/k8s/monitoring/grafana/build_dashboards.py          # régénère les fichiers
    python3 deploy/k8s/monitoring/grafana/build_dashboards.py --check  # échoue s'ils ne sont pas à jour

Deux variantes : Kubernetes (dashboards/ ici) et Docker Compose (deploy/monitoring/grafana/dashboards/). En
Compose, Prometheus ajoute les mêmes étiquettes (namespace, app, pod, container : deploy/monitoring/prometheus.yml)
pour que les requêtes mam_* soient identiques ; les panneaux propres à Kubernetes (réplicas, limites,
redémarrages, volumes) y sont remplacés par leurs équivalents cAdvisor, et les traces s'ouvrent dans Grafana
(Explore, source Jaeger) car l'interface Jaeger n'est pas publiée. L'adresse de Kibana y est un marqueur
(__KIBANA_URL__) remplacé au démarrage de Grafana (KIBANA_PUBLIC_URL).

Chaque requête porte sur des métriques réellement exposées : mam_* (mam/metrics.py, vérifié par
tests/test_monitoring.py), Kubernetes (kube-state-metrics, cAdvisor/kubelet, node-exporter) et exporters
déployés (redis_exporter, elasticsearch-exporter, postgres-exporter, MinIO) — noms relevés sur un vrai
cluster Minikube (tests/fixtures/exporter_metrics.txt). Liens contextuels : logs (Grafana Explore et
Kibana) et traces (Jaeger) d'un service, depuis les panneaux et l'en-tête de chaque tableau de bord.
"""
import json
import sys
from pathlib import Path
from urllib.parse import quote

OUT = Path(__file__).resolve().parent / "dashboards"
OUT_COMPOSE = Path(__file__).resolve().parents[3] / "monitoring" / "grafana" / "dashboards"
PLATFORM = "k8s"            # "k8s" ou "compose" (voir render)
PROM = {"type": "prometheus", "uid": "${datasource}"}
LOGS = {"type": "elasticsearch", "uid": "mam-logs"}
NS = 'namespace="$namespace"'
SERVICES = "api|indexer|transcoder|search-sync"
TAGS = ["mam"]


# --- Liens -------------------------------------------------------------------------------------------------

def explore_logs(query: str) -> str:
    """URL Grafana Explore sur la source de logs Elasticsearch (requête Lucene)."""
    left = {"datasource": "mam-logs", "queries": [{"refId": "A", "datasource": LOGS, "query": query,
                                                   "metrics": [{"type": "logs", "id": "1"}], "bucketAggs": [],
                                                   "timeField": "@timestamp"}],
            "range": {"from": "${__from}", "to": "${__to}"}}
    return "/explore?orgId=1&left=" + quote(json.dumps(left, separators=(",", ":")), safe="${}_.")


def explore_traces(service: str) -> str:
    """URL Grafana Explore sur la source Jaeger (recherche des traces d'un service)."""
    left = {"datasource": "jaeger", "queries": [{"refId": "A", "datasource": {"type": "jaeger", "uid": "jaeger"},
                                                 "queryType": "search", "service": service}],
            "range": {"from": "${__from}", "to": "${__to}"}}
    return "/explore?orgId=1&left=" + quote(json.dumps(left, separators=(",", ":")), safe="${}_.")


def traces_link(title: str, service: str | None) -> dict:
    """Lien vers les traces : interface Jaeger (Kubernetes) ou Grafana Explore (Compose, Jaeger non publié)."""
    if PLATFORM == "compose":
        return {"title": title, "url": explore_traces(service or "")}
    return {"title": title, "targetBlank": True, "url": "${jaeger_url}/search" + (f"?service={service}" if service else "")}


def service_links(label: str = "app") -> list:
    """Liens de panneau pour la série survolée : logs (Grafana, Kibana) et traces (Jaeger) du service."""
    svc = "${__field.labels.%s}" % label
    return [
        {"title": f"Logs de {svc} (Grafana)", "url": explore_logs(f'service.name:"{svc}"')},
        {"title": f"Erreurs de {svc} (Grafana)", "url": explore_logs(f'service.name:"{svc}" AND log.level:(error OR critical)')},
        {"title": f"Logs de {svc} (Kibana)", "targetBlank": True,
         "url": "${kibana_url}/app/discover#/?_g=(time:(from:now-1h,to:now))&_a=(query:(language:kuery,query:'service.name:%22" + svc + "%22'))"},
        traces_link(f"Traces de {svc} (Jaeger)", "mam-" + svc),
    ]


def dash_links() -> list:
    return [
        {"title": "Tableaux de bord MAM", "type": "dashboards", "tags": TAGS, "asDropdown": True, "includeVars": True, "keepTime": True},
        {"title": "Logs (Grafana)", "type": "link", "icon": "doc", "url": explore_logs("*"), "keepTime": False},
        {"title": "Erreurs (Grafana)", "type": "link", "icon": "bolt", "url": explore_logs("log.level:(error OR critical)")},
        {"title": "Kibana", "type": "link", "icon": "external link", "targetBlank": True, "url": "${kibana_url}/app/discover"},
        {"title": "Jaeger", "type": "link", "icon": "external link", **traces_link("Jaeger", None)},
        {"title": "Alertes", "type": "link", "icon": "bolt", "url": "/alerting/list?search=component%3Dmam"},
    ]


# --- Panneaux ----------------------------------------------------------------------------------------------

class Board:
    def __init__(self, uid: str, title: str, description: str):
        self.uid, self.title, self.description = uid, title, description
        self.panels: list = []
        self.y = 0
        self.x = 0
        self.row_h = 0
        self.next_id = 1

    def _place(self, w: int, h: int) -> dict:
        if self.x + w > 24:
            self.y += self.row_h
            self.x, self.row_h = 0, 0
        pos = {"x": self.x, "y": self.y, "w": w, "h": h}
        self.x += w
        self.row_h = max(self.row_h, h)
        return pos

    def row(self, title: str) -> None:
        if self.x:
            self.y += self.row_h
        self.x, self.row_h = 0, 0
        self.panels.append({"type": "row", "title": title, "id": self.next_id, "collapsed": False,
                            "gridPos": {"x": 0, "y": self.y, "w": 24, "h": 1}, "panels": []})
        self.next_id += 1
        self.y += 1

    def add(self, panel: dict, w: int, h: int) -> None:
        panel["id"] = self.next_id
        panel["gridPos"] = self._place(w, h)
        self.next_id += 1
        self.panels.append(panel)

    def text(self, content: str, w: int = 24, h: int = 3, title: str = "") -> None:
        self.add({"type": "text", "title": title, "options": {"mode": "markdown", "content": content}}, w, h)

    def build(self) -> dict:
        return {
            "uid": self.uid, "title": self.title, "description": self.description, "tags": TAGS,
            "editable": False, "graphTooltip": 1, "schemaVersion": 39, "version": 1,
            "time": {"from": "now-6h", "to": "now"}, "refresh": "30s", "timezone": "browser",
            "links": dash_links(), "panels": self.panels,
            "templating": {"list": [
                {"name": "datasource", "label": "Prometheus", "type": "datasource", "query": "prometheus",
                 "current": {"text": "Prometheus", "value": "prometheus"}, "hide": 0},
                {"name": "namespace", "label": "Namespace", "type": "query", "datasource": PROM,
                 "query": {"query": "label_values(mam_build_info, namespace)", "refId": "ns"},
                 "definition": "label_values(mam_build_info, namespace)", "refresh": 2,
                 "current": {"text": "mam", "value": "mam"}, "hide": 0},
                {"name": "kibana_url", "label": "Kibana", "type": "constant",
                 "query": "__KIBANA_URL__" if PLATFORM == "compose" else "http://localhost:5601", "hide": 2},
            ] + ([] if PLATFORM == "compose" else [
                {"name": "jaeger_url", "label": "Jaeger", "type": "constant", "query": "http://localhost:16686", "hide": 2}])},
            "annotations": {"list": [{"name": "Alertes MAM", "datasource": PROM, "enable": True, "iconColor": "red",
                                      "expr": 'ALERTS{component="mam", alertstate="firing"}', "step": "60s",
                                      "titleFormat": "{{alertname}}", "textFormat": "{{summary}}", "useValueForTime": False}]},
        }


def target(expr: str, legend: str = "", ref: str = "A", instant: bool = False) -> dict:
    t = {"datasource": PROM, "expr": expr, "legendFormat": legend or "__auto", "refId": ref}
    if instant:
        t.update({"instant": True, "range": False, "format": "table"})
    return t


def ts(title: str, targets: list, unit: str = "short", desc: str = "", stack: bool = False, links=None,
       min0: bool = True, thresholds=None, legend_calcs=("mean", "max", "lastNotNull")) -> dict:
    defaults = {"unit": unit, "custom": {"lineWidth": 1, "fillOpacity": 15 if stack else 8, "showPoints": "never",
                                         "stacking": {"mode": "normal" if stack else "none"}, "spanNulls": True}}
    if min0:
        defaults["min"] = 0
    if thresholds:
        defaults["thresholds"] = {"mode": "absolute", "steps": thresholds}
        defaults["custom"]["thresholdsStyle"] = {"mode": "line+area"}
    if links:
        defaults["links"] = links
    return {"type": "timeseries", "title": title, "description": desc, "datasource": PROM, "targets": targets,
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": {"legend": {"displayMode": "table", "placement": "bottom", "calcs": list(legend_calcs)},
                        "tooltip": {"mode": "multi", "sort": "desc"}}}


def stat(title: str, targets: list, unit: str = "short", desc: str = "", steps=None, mappings=None, links=None,
         text_mode: str = "value_and_name", reduce: str = "lastNotNull", color: str = "background") -> dict:
    defaults = {"unit": unit, "thresholds": {"mode": "absolute", "steps": steps or [{"color": "green", "value": None}]},
                "color": {"mode": "thresholds"}}
    if mappings:
        defaults["mappings"] = mappings
    if links:
        defaults["links"] = links
    return {"type": "stat", "title": title, "description": desc, "datasource": PROM, "targets": targets,
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": {"reduceOptions": {"calcs": [reduce], "fields": "", "values": False}, "colorMode": color,
                        "graphMode": "none", "textMode": text_mode, "justifyMode": "auto", "orientation": "auto"}}


def table(title: str, targets: list, desc: str = "", rename=None, links=None, units=None) -> dict:
    overrides = [{"matcher": {"id": "byName", "options": name}, "properties": [{"id": "unit", "value": unit}]}
                 for name, unit in (units or {}).items()]
    defaults = {"links": links} if links else {}
    return {"type": "table", "title": title, "description": desc, "datasource": PROM, "targets": targets,
            "fieldConfig": {"defaults": defaults, "overrides": overrides},
            "transformations": [{"id": "merge"}, {"id": "organize", "options": {
                "excludeByName": {"Time": True}, "renameByName": rename or {}}}],
            "options": {"showHeader": True, "cellHeight": "sm"}}


def logs_panel(title: str, query: str) -> dict:
    return {"type": "logs", "title": title, "datasource": LOGS,
            "targets": [{"refId": "A", "datasource": LOGS, "query": query, "metrics": [{"type": "logs", "id": "1"}],
                         "bucketAggs": [], "timeField": "@timestamp"}],
            "options": {"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending", "enableLogDetails": True,
                        "dedupStrategy": "none", "prettifyLogMessage": False}}


UP_MAP = [{"type": "value", "options": {"0": {"text": "INJOIGNABLE", "color": "red"}, "1": {"text": "OK", "color": "green"}}}]
RED_GREEN = [{"color": "red", "value": None}, {"color": "green", "value": 1}]
ZERO_OK = [{"color": "green", "value": None}, {"color": "red", "value": 1}]


def pct(expr_num: str, expr_den: str) -> str:
    return f"({expr_num}) / clamp_min({expr_den}, 1e-9)"


def limit(resource: str) -> str:
    """Limite CPU (cœurs) ou mémoire (octets) par conteneur : kube-state-metrics, ou cAdvisor en Compose."""
    if PLATFORM != "compose":
        return f'kube_pod_container_resource_limits{{{NS}, resource="{resource}"}}'
    if resource == "cpu":
        return f'(container_spec_cpu_quota{{{NS}, pod!=""}} > 0) / container_spec_cpu_period{{{NS}, pod!=""}}'
    return f'(container_spec_memory_limit_bytes{{{NS}, pod!=""}} > 0 < 1e15)'


# --- Tableaux de bord --------------------------------------------------------------------------------------

def overview() -> dict:
    b = Board("mam-overview", "MAM — Vue d'ensemble",
              "Santé des services et dépendances du MAM, trafic API, files et retards, alertes en cours.")
    b.row("Santé des services")
    b.add(stat("Services MAM", [target(f'max by (app) (up{{{NS}, job="$namespace/mam-services"}})', "{{app}}")],
               desc="Métriques lues par Prometheus (processus vivant). Lien : logs et traces du service.",
               steps=RED_GREEN, mappings=UP_MAP, links=service_links()), 12, 4)
    b.add(stat("Dépendances", [
        target(f'max(redis_up{{{NS}}})', "Redis", "A"),
        target(f'max(pg_up{{{NS}}})', "PostgreSQL", "B"),
        target(f'max(elasticsearch_cluster_health_status{{{NS}, color="red"}} == bool 0)', "Elasticsearch (non rouge)", "C"),
        target(f'max(up{{{NS}, job="$namespace/mam-minio"}})', "MinIO", "D"),
        target(f'max(up{{{NS}, app="jaeger"}})', "Jaeger", "E"),
    ], steps=RED_GREEN, mappings=UP_MAP), 12, 4)
    if PLATFORM == "compose":
        b.add(stat("Conteneurs en marche", [
            target(f'count(container_start_time_seconds{{{NS}, pod!="", pod!="ffmpeg-job"}})', "services", "A"),
            target(f'count(container_start_time_seconds{{{NS}, pod="ffmpeg-job"}}) or vector(0)', "jobs FFmpeg", "B")], color="none",
            desc="Conteneurs du projet Compose vus par cAdvisor ; jobs FFmpeg : conteneurs de transcodage dédiés (8 au plus)."), 6, 4)
        b.add(stat("Démarrés depuis moins d'1 h", [target(f'count((time() - container_start_time_seconds{{{NS}, pod!="", pod!="ffmpeg-job"}}) < 3600) or vector(0)', "conteneurs")],
                   desc="Conteneurs (re)démarrés récemment : mise à jour, arrêt inattendu ou redémarrage.",
                   steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}, {"color": "red", "value": 5}], unit="none"), 6, 4)
    else:
        b.add(stat("Pods prêts / attendus", [
            target(f'sum(kube_deployment_status_replicas_available{{{NS}}})', "disponibles", "A"),
            target(f'sum(kube_deployment_spec_replicas{{{NS}}})', "attendus", "B")], color="none"), 6, 4)
        b.add(stat("Redémarrages (1 h)", [target(f'sum(increase(kube_pod_container_status_restarts_total{{{NS}}}[1h]))', "redémarrages")],
                   steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}, {"color": "red", "value": 5}], unit="none"), 6, 4)
    b.add(stat("Alertes MAM en cours", [target('count(ALERTS{component="mam", alertstate="firing"}) or vector(0)', "alertes")],
               steps=ZERO_OK, links=[{"title": "Voir les alertes", "url": "/alerting/list?search=component%3Dmam"}]), 6, 4)
    b.add(stat("État partagé lisible (API)", [target(f'min by (source) (mam_state_source_up{{{NS}}})', "{{source}}")],
               desc="L'API lit Redis et PostgreSQL pour les métriques d'état (files, retards).", steps=RED_GREEN, mappings=UP_MAP), 6, 4)
    b.row("Trafic et erreurs de l'API")
    b.add(ts("Requêtes API par seconde", [target(f'sum by (status) (rate(mam_http_requests_total{{{NS}}}[5m]))', "{{status}}")],
             "reqps", stack=True), 8, 7)
    b.add(ts("Part d'erreurs 5xx", [target(pct(f'sum(rate(mam_http_requests_total{{{NS}, status=~"5.."}}[5m]))',
                                               f'sum(rate(mam_http_requests_total{{{NS}}}[5m]))'), "5xx")], "percentunit",
             thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 0.05}]), 8, 7)
    b.add(ts("Latence API p95", [target(f'histogram_quantile(0.95, sum by (le) (rate(mam_http_request_duration_seconds_bucket{{{NS}}}[5m])))', "p95")],
             "s"), 8, 7)
    b.row("Files et retards")
    b.add(ts("Tâches en attente", [target(f'max by (queue) (mam_queue_tasks{{{NS}, state="pending"}})', "{{queue}}")], "short"), 8, 7)
    b.add(ts("Tâches abandonnées (cumul)", [target(f'max by (queue) (mam_queue_tasks{{{NS}, state="failed"}})', "{{queue}}")], "short"), 8, 7)
    b.add(ts("Retards : plus ancien élément en attente", [
        target(f'max(mam_asset_oldest_unindexed_seconds{{{NS}}})', "indexation", "A"),
        target(f'max by (kind) (mam_derivative_oldest_pending_seconds{{{NS}}})', "{{kind}}", "B"),
        target(f'max(mam_search_outbox_oldest_seconds{{{NS}}})', "synchro recherche", "C")], "s"), 8, 7)
    b.row("Logs récents (Elasticsearch)")
    b.add(logs_panel("Erreurs des services MAM", "log.level:(error OR critical)"), 24, 9)
    return b.build()


def containers() -> dict:
    b = Board("mam-containers", "MAM — Conteneurs et nœuds",
              "CPU, mémoire, réseau, stockage, redémarrages et limites des conteneurs du namespace, et des nœuds.")
    C = f'{NS}, container!="", container!="POD"'
    b.row("CPU")
    b.add(ts("CPU par pod", [target(f'sum by (pod) (rate(container_cpu_usage_seconds_total{{{C}}}[5m]))', "{{pod}}")], "cores"), 12, 8)
    b.add(ts("CPU / limite", [target(f'sum by (pod, container) (rate(container_cpu_usage_seconds_total{{{C}}}[5m])) / '
                                     f'sum by (pod, container) ({limit("cpu")})',
                                     "{{pod}}/{{container}}")], "percentunit",
             thresholds=[{"color": "transparent", "value": None}, {"color": "orange", "value": 0.8}, {"color": "red", "value": 0.9}]), 12, 8)
    b.add(ts("Bridage CPU (throttling)", [target(f'sum by (pod) (rate(container_cpu_cfs_throttled_periods_total{{{C}}}[5m])) / '
                                                 f'clamp_min(sum by (pod) (rate(container_cpu_cfs_periods_total{{{C}}}[5m])), 1e-9)', "{{pod}}")],
             "percentunit", desc="Part des périodes où le conteneur a atteint sa limite CPU."), 24, 7)
    b.row("Mémoire")
    b.add(ts("Mémoire (working set) par pod", [target(f'sum by (pod) (container_memory_working_set_bytes{{{C}}})', "{{pod}}")], "bytes"), 12, 8)
    b.add(ts("Mémoire / limite", [target(f'sum by (pod, container) (container_memory_working_set_bytes{{{C}}}) / '
                                         f'sum by (pod, container) ({limit("memory")})',
                                         "{{pod}}/{{container}}")], "percentunit",
             thresholds=[{"color": "transparent", "value": None}, {"color": "orange", "value": 0.8}, {"color": "red", "value": 0.9}]), 12, 8)
    if PLATFORM == "compose":
        b.add(table("Limites des conteneurs", [
            target(f'max by (pod) ({limit("cpu")})', "", "A", True),
            target(f'max by (pod) ({limit("memory")})', "", "B", True)],
            desc="Limites Compose (cpus, mem_limit) lues par cAdvisor ; un service sans limite n'apparaît pas.",
            rename={"Value #A": "CPU limite", "Value #B": "Mémoire limite", "pod": "Service"},
            units={"CPU limite": "cores", "Mémoire limite": "bytes"}), 24, 8)
    else:
      b.add(table("Requêtes et limites des conteneurs", [
        target(f'sum by (pod, container) (kube_pod_container_resource_requests{{{NS}, resource="cpu"}})', "", "A", True),
        target(f'sum by (pod, container) (kube_pod_container_resource_limits{{{NS}, resource="cpu"}})', "", "B", True),
        target(f'sum by (pod, container) (kube_pod_container_resource_requests{{{NS}, resource="memory"}})', "", "C", True),
        target(f'sum by (pod, container) (kube_pod_container_resource_limits{{{NS}, resource="memory"}})', "", "D", True)],
        rename={"Value #A": "CPU demandé", "Value #B": "CPU limite", "Value #C": "Mémoire demandée", "Value #D": "Mémoire limite",
                "pod": "Pod", "container": "Conteneur"},
        units={"CPU demandé": "cores", "CPU limite": "cores", "Mémoire demandée": "bytes", "Mémoire limite": "bytes"}), 24, 8)
    b.row("Réseau et stockage")
    b.add(ts("Réseau reçu par pod", [target(f'sum by (pod) (rate(container_network_receive_bytes_total{{{NS}}}[5m]))', "{{pod}}")], "Bps"), 12, 7)
    b.add(ts("Réseau émis par pod", [target(f'sum by (pod) (rate(container_network_transmit_bytes_total{{{NS}}}[5m]))', "{{pod}}")], "Bps"), 12, 7)
    if PLATFORM != "compose":
      b.add(ts("Volumes persistants : espace utilisé", [target(
        f'max by (persistentvolumeclaim) (kubelet_volume_stats_used_bytes{{{NS}}}) / max by (persistentvolumeclaim) (kubelet_volume_stats_capacity_bytes{{{NS}}})',
        "{{persistentvolumeclaim}}")], "percentunit",
        desc="Selon le fournisseur de volumes (le provisionneur hostPath de Minikube ne publie pas ces statistiques).",
        thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 0.9}]), 12, 7)
    b.add(ts("Écritures disque par pod", [target(f'sum by (pod) (rate(container_fs_writes_bytes_total{{{C}}}[5m]))', "{{pod}}")], "Bps"), 12, 7)
    if PLATFORM == "compose":
        b.row("Démarrages et mémoire épuisée")
        b.add(table("Conteneurs démarrés depuis moins de 24 h", [target(
            f'(time() - max by (pod) (container_start_time_seconds{{{C}}})) < 86400', "", "A", True)],
            rename={"pod": "Service", "Value": "Démarré il y a"}, units={"Démarré il y a": "s"},
            desc="Mise à jour, arrêt inattendu ou redémarrage. Docker Compose ne compte pas les redémarrages."), 12, 7)
        b.add(ts("Mémoire épuisée (OOM, sur 1 h)", [target(f'sum by (pod) (increase(container_oom_events_total{{{C}}}[1h]))', "{{pod}}")],
                 "none", desc="Événements OOM : le conteneur a atteint sa limite mémoire (mem_limit)."), 12, 7)
    else:
      b.row("Redémarrages")
      b.add(ts("Redémarrages (sur 1 h)", [target(f'sum by (pod, container) (increase(kube_pod_container_status_restarts_total{{{NS}}}[1h]))',
                                               "{{pod}}/{{container}}")], "none"), 12, 7)
      b.add(table("Dernière cause d'arrêt", [target(f'max by (pod, container, reason) (kube_pod_container_status_last_terminated_reason{{{NS}}}) == 1',
                                                  "", "A", True)],
                rename={"pod": "Pod", "container": "Conteneur", "reason": "Raison", "Value": "Actif"}), 12, 7)
    b.row("Hôte" if PLATFORM == "compose" else "Nœuds")
    b.add(ts("CPU des nœuds", [target('1 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m]))', "{{instance}}")], "percentunit"), 8, 7)
    b.add(ts("Mémoire disponible des nœuds", [target('node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes', "{{instance}}")], "percentunit"), 8, 7)
    b.add(ts("Disque libre des nœuds", [target('min by (instance) (node_filesystem_avail_bytes{fstype!~"tmpfs|overlay|squashfs", mountpoint="/"} / '
                                               'node_filesystem_size_bytes{fstype!~"tmpfs|overlay|squashfs", mountpoint="/"})', "{{instance}}")],
             "percentunit"), 8, 7)
    return b.build()


def api() -> dict:
    b = Board("mam-api", "MAM — API", "Requêtes, erreurs et latences de l'API, par route (modèle de chemin).")
    R = f"mam_http_requests_total{{{NS}}}"
    b.row("Volume")
    b.add(ts("Requêtes par seconde, par route", [target(f'topk(10, sum by (route) (rate({R}[5m])))', "{{route}}")], "reqps"), 12, 8)
    b.add(ts("Requêtes par code", [target(f'sum by (status) (rate({R}[5m]))', "{{status}}")], "reqps", stack=True), 12, 8)
    b.add(ts("Requêtes en cours", [target(f'sum(mam_http_requests_in_flight{{{NS}}})', "en cours")], "short"), 8, 6)
    b.add(ts("Refus d'accès et introuvables", [target(f'sum by (status) (rate(mam_http_requests_total{{{NS}, status=~"401|403|404|429"}}[5m]))', "{{status}}")],
             "reqps", desc="401 session expirée, 403 droits insuffisants, 404 introuvable ou sans droit, 429 limitation."), 8, 6)
    b.add(ts("Erreurs 5xx par route", [target(f'sum by (route) (rate(mam_http_requests_total{{{NS}, status=~"5.."}}[5m]))', "{{route}}")],
             "reqps", links=[{"title": "Erreurs de l'API (Grafana)", "url": explore_logs('service.name:"api" AND log.level:(error OR critical)')}]), 8, 6)
    b.row("Latence")
    H = f"mam_http_request_duration_seconds_bucket{{{NS}}}"
    b.add(ts("Latence globale", [target(f'histogram_quantile({q}, sum by (le) (rate({H}[5m])))', f"p{int(q*100)}", chr(65 + i))
                                  for i, q in enumerate((0.5, 0.95, 0.99))], "s"), 12, 8)
    b.add(ts("Latence p95 par route", [target(f'topk(10, histogram_quantile(0.95, sum by (le, route) (rate({H}[5m]))))', "{{route}}")], "s"), 12, 8)
    b.add(table("Routes les plus lentes (p95 sur 1 h)", [
        target(f'topk(15, histogram_quantile(0.95, sum by (le, method, route) (rate({H}[1h]))))', "", "A", True),
        target(f'sum by (method, route) (increase(mam_http_requests_total{{{NS}}}[1h]))', "", "B", True)],
        rename={"Value #A": "p95", "Value #B": "Requêtes (1 h)", "method": "Méthode", "route": "Route"}, units={"p95": "s"}), 24, 9)
    b.add(logs_panel("Logs de l'API (avertissements et erreurs)", 'service.name:"api" AND log.level:(warning OR error OR critical)'), 24, 8)
    return b.build()


def queues() -> dict:
    b = Board("mam-queues", "MAM — Files de tâches et workers",
              "Files Redis (index, derive, search) : attente, en cours, abandons, tâches bloquées, débit, durées.")
    b.row("État des files")
    b.add(ts("En attente", [target(f'max by (queue) (mam_queue_tasks{{{NS}, state="pending"}})', "{{queue}}")], "short"), 8, 7)
    b.add(ts("En cours", [target(f'max by (queue) (mam_queue_tasks{{{NS}, state="processing"}})', "{{queue}}")], "short"), 8, 7)
    b.add(ts("Abandonnées (liste des échecs)", [target(f'max by (queue) (mam_queue_tasks{{{NS}, state="failed"}})', "{{queue}}")], "short"), 8, 7)
    b.add(ts("Tâches bloquées (échéance dépassée)", [target(f'max by (queue) (mam_queue_stale_tasks{{{NS}}})', "{{queue}}")], "short",
             desc="Tâches prises par un worker qui ne renouvelle plus son échéance (arrêté ou figé) ; reprises automatiquement.",
             thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 1}]), 12, 7)
    b.add(ts("Ancienneté de la plus vieille tâche en cours", [target(f'max by (queue) (mam_queue_oldest_processing_seconds{{{NS}}})', "{{queue}}")],
             "s", desc="Depuis sa prise ou le dernier renouvellement de son échéance (tâches longues : renouvelée régulièrement)."), 12, 7)
    b.row("Débit et issues")
    b.add(ts("Tâches terminées par issue", [target(f'sum by (queue, outcome) (rate(mam_tasks_total{{{NS}}}[5m]))', "{{queue}} {{outcome}}")],
             "ops", desc="done : réussie ; retry : remise en file ; abandoned : abandon après toutes les tentatives."), 12, 8)
    b.add(ts("Tâches par type", [target(f'sum by (queue, type) (rate(mam_tasks_total{{{NS}, outcome="done"}}[5m]))', "{{queue}}/{{type}}")], "ops"), 12, 8)
    b.row("Workers")
    b.add(ts("Durée des tâches (p95)", [target(f'histogram_quantile(0.95, sum by (le, queue, type) (rate(mam_task_duration_seconds_bucket{{{NS}}}[15m])))',
                                               "{{queue}}/{{type}}")], "s"), 12, 8)
    b.add(ts("Tâches en cours par pod", [target(f'sum by (pod, queue) (mam_tasks_in_progress{{{NS}}})', "{{pod}} {{queue}}")], "short",
             links=service_links()), 12, 8)
    if PLATFORM == "compose":
        b.add(stat("Conteneurs des workers", [target(f'count by (pod) (container_start_time_seconds{{{NS}, pod=~"indexer|transcoder|search-sync|ingest"}})',
                                                    "{{pod}}")], steps=RED_GREEN, color="value"), 12, 4)
    else:
        b.add(stat("Réplicas des workers", [target(f'max by (deployment) (kube_deployment_status_replicas_available{{{NS}, deployment=~"indexer|transcoder|search-sync"}})',
                                                   "{{deployment}}")], steps=RED_GREEN, color="value"), 12, 4)
    b.add(stat("Places FFmpeg réservées (Docker)", [target(f'max(mam_ffmpeg_slots_active{{{NS}}})', "places")], color="value",
               desc="Limite globale des conteneurs FFmpeg dédiés (pile Docker Compose, 8 au plus). Chaque fil du transcoder réserve "
                    "sa place avant de prendre une tâche : les fils en attente de tâche sont comptés. Sur Kubernetes, FFmpeg "
                    "tourne dans les pods transcoder : 0."), 12, 4)
    return b.build()


def video() -> dict:
    b = Board("mam-video", "MAM — FFmpeg, proxys H.264 et vignettes",
              "Jobs FFmpeg par type de dérivé (vignette JPEG, proxy H.264/MP4, format pivot, proxy en direct HLS H.264), "
              "issues, durées, dérivés par statut et retards.")
    b.row("Jobs FFmpeg")
    b.add(ts("Jobs FFmpeg par type et issue", [target(f'sum by (kind, outcome) (rate(mam_ffmpeg_jobs_total{{{NS}}}[5m]))', "{{kind}} {{outcome}}")],
             "ops", stack=True), 12, 8)
    b.add(ts("Taux de réussite (1 h)", [target(pct(f'sum by (kind) (increase(mam_ffmpeg_jobs_total{{{NS}, outcome="success"}}[1h]))',
                                                   f'sum by (kind) (increase(mam_ffmpeg_jobs_total{{{NS}}}[1h]))'), "{{kind}}")],
             "percentunit", min0=True), 12, 8)
    b.add(ts("Durée des jobs (p50 / p95)", [
        target(f'histogram_quantile(0.5, sum by (le, kind) (rate(mam_ffmpeg_job_duration_seconds_bucket{{{NS}}}[30m])))', "p50 {{kind}}", "A"),
        target(f'histogram_quantile(0.95, sum by (le, kind) (rate(mam_ffmpeg_job_duration_seconds_bucket{{{NS}}}[30m])))', "p95 {{kind}}", "B")], "s"), 12, 8)
    b.add(ts("Jobs en cours", [target(f'sum by (kind) (mam_ffmpeg_jobs_running{{{NS}}})', "{{kind}}")], "short", stack=True,
             links=service_links()), 12, 8)
    if PLATFORM == "compose":
        b.add(ts("Conteneurs FFmpeg dédiés actifs (8 au plus)", [
            target(f'count(container_start_time_seconds{{{NS}, pod="ffmpeg-job"}}) or vector(0)', "actifs", "A"),
            target(f'max(mam_ffmpeg_slots_active{{{NS}}})', "places réservées", "B")], "short",
            desc="Conteneurs de transcodage vus par cAdvisor, et places de la limite globale réservées par les workers "
                 "(y compris les fils en attente de tâche).",
            thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 8}]), 24, 6)
    b.row("Dérivés (proxy H.264, vignettes, pivot)")
    b.add(ts("Dérivés par statut", [target(f'max by (kind, status) (mam_derivatives{{{NS}}})', "{{kind}} {{status}}")], "short"), 12, 8)
    b.add(ts("Plus ancien dérivé en attente", [target(f'max by (kind) (mam_derivative_oldest_pending_seconds{{{NS}}})', "{{kind}}")], "s",
             thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 3600}]), 12, 8)
    b.add(ts("Volume produit", [target(f'sum by (kind) (rate(mam_derivative_output_bytes_total{{{NS}}}[15m]))', "{{kind}}")], "Bps"), 12, 7)
    b.add(stat("Dérivés en échec", [target(f'max by (kind) (mam_derivatives{{{NS}, status="failed"}})', "{{kind}}")],
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}],
               links=[{"title": "Page Jobs du MAM (relance)", "url": "/ui/#/jobs?status=failed"}]), 12, 7)
    b.row("Proxy en direct (ingest)")
    b.add(ts("Segments HLS publiés", [target(f'sum(rate(mam_live_segments_published_total{{{NS}}}[5m])) * 60', "segments / min")], "short"), 12, 6)
    b.add(ts("Proxys en direct par état", [target(f'max by (status) (mam_live_proxies{{{NS}}})', "{{status}}")], "short"), 12, 6)
    b.add(logs_panel("Logs du transcoder", 'service.name:"transcoder" AND log.level:(warning OR error OR critical)'), 24, 8)
    return b.build()


def indexing() -> dict:
    b = Board("mam-indexing", "MAM — Indexation, recherche et stockages",
              "Indexation ffprobe, synchronisation Elasticsearch, scans des stockages SMB/NFS (indexation en place).")
    b.row("Indexation")
    b.add(ts("Médias par statut", [target(f'max by (status) (mam_assets{{{NS}}})', "{{status}}")], "short"), 8, 7)
    b.add(ts("Plus ancien média non indexé", [target(f'max(mam_asset_oldest_unindexed_seconds{{{NS}}})', "attente")], "s",
             thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 1800}]), 8, 7)
    b.add(ts("Indexations par issue", [target(f'sum by (outcome) (rate(mam_tasks_total{{{NS}, queue="index"}}[5m]))', "{{outcome}}")], "ops",
             links=[{"title": "Logs de l'indexer (Grafana)", "url": explore_logs('service.name:"indexer"')}]), 8, 7)
    b.add(ts("Durée ffprobe (p50 / p95)", [
        target(f'histogram_quantile(0.5, sum by (le) (rate(mam_ffprobe_duration_seconds_bucket{{{NS}}}[15m])))', "p50", "A"),
        target(f'histogram_quantile(0.95, sum by (le) (rate(mam_ffprobe_duration_seconds_bucket{{{NS}}}[15m])))', "p95", "B")], "s"), 12, 7)
    b.add(ts("Durée d'indexation (p95)", [target(f'histogram_quantile(0.95, sum by (le) (rate(mam_task_duration_seconds_bucket{{{NS}, queue="index"}}[15m])))', "p95")],
             "s", desc="Téléchargement du fichier, ffprobe et enregistrement."), 12, 7)
    b.row("Recherche (Elasticsearch)")
    b.add(ts("Changements à synchroniser", [target(f'max(mam_search_outbox_pending{{{NS}}})', "en attente")], "short"), 8, 7)
    b.add(ts("Plus ancien changement non synchronisé", [target(f'max(mam_search_outbox_oldest_seconds{{{NS}}})', "retard")], "s"), 8, 7)
    b.add(ts("Synchronisations par issue", [target(f'sum by (outcome) (rate(mam_tasks_total{{{NS}, queue="search"}}[5m]))', "{{outcome}}")], "ops"), 8, 7)
    b.row("Stockages SMB/NFS (exploration et indexation en place)")
    b.add(stat("Stockages par état", [target(f'max by (state) (mam_storages{{{NS}}})', "{{state}}")], color="value",
               desc="mounted : monté ; error : montage impossible ; unmounted : désactivé ou en attente."), 8, 5)
    b.add(stat("Médias absents de leur stockage", [target(f'max(mam_assets_missing_from_storage{{{NS}}})', "absents")],
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 8, 5)
    b.add(stat("Scans en attente / en cours", [target(f'max by (status) (mam_storage_scans{{{NS}}})', "{{status}}")], color="value"), 8, 5)
    b.add(ts("Scans par issue", [target(f'sum by (outcome) (increase(mam_storage_scans_total{{{NS}}}[1h]))', "{{outcome}}")], "short"), 8, 7)
    b.add(ts("Fichiers vus par les scans", [target(f'sum by (result) (increase(mam_storage_scan_files_total{{{NS}}}[1h]))', "{{result}}")], "short",
             desc="seen : examinés ; added / updated / missing / restored ; skipped : en cours d'écriture, cachés, chemin trop long."), 8, 7)
    b.add(ts("Ancienneté du dernier scan", [target(f'max by (storage) (mam_storage_last_scan_age_seconds{{{NS}}})', "{{storage}}")], "s"), 8, 7)
    b.add(ts("Durée des scans (p95)", [target(f'histogram_quantile(0.95, sum by (le) (rate(mam_storage_scan_duration_seconds_bucket{{{NS}}}[1h])))', "p95")], "s"), 24, 6)
    return b.build()


def ingest() -> dict:
    b = Board("mam-ingest", "MAM — Ingest", "Enregistrements des flux SRT, proxys en direct, service d'enregistrement.")
    b.text("**Watchfolder** : non implémenté dans le MAM (aucune métrique). **Service d'ingest SRT** : fourni pour Docker Compose "
           "seulement (pas encore de Deployment Kubernetes) ; sur Kubernetes, les panneaux alimentés par le service "
           "(réceptions en cours, octets reçus, finalisations, battement de cœur) restent vides, ceux issus de la base "
           "(enregistrements, proxys en direct) reflètent l'historique.", h=3)
    b.row("Enregistrements (base de données)")
    b.add(ts("Enregistrements par statut", [target(f'max by (status) (mam_ingest_recordings{{{NS}}})', "{{status}}")], "short"), 12, 7)
    b.add(ts("Proxys en direct par état", [target(f'max by (status) (mam_live_proxies{{{NS}}})', "{{status}}")], "short"), 12, 7)
    b.row("Service d'enregistrement")
    b.add(stat("Battement de cœur du service", [target(f'max(mam_ingest_heartbeat_age_seconds{{{NS}}})', "âge")], unit="s",
               steps=[{"color": "green", "value": None}, {"color": "red", "value": 60}], color="value",
               desc="Âge du dernier battement de cœur (Redis) : au-delà de 60 s, le service ne reçoit plus."), 6, 5)
    b.add(stat("Réceptions en cours", [target(f'sum(mam_ingest_receiving{{{NS}}})', "en cours")], color="value"), 6, 5)
    b.add(ts("Débit reçu", [target(f'sum by (protocol) (rate(mam_ingest_received_bytes_total{{{NS}}}[5m])) * 8', "{{protocol}}")], "bps",
             desc="Compté à la fin de chaque réception."), 12, 5)
    b.add(ts("Réceptions terminées par raison", [target(f'sum by (end_reason) (increase(mam_ingest_recordings_total{{{NS}}}[1h]))', "{{end_reason}}")], "short"), 12, 7)
    b.add(ts("Finalisations par issue", [target(f'sum by (outcome) (increase(mam_ingest_finalize_total{{{NS}}}[1h]))', "{{outcome}}")], "short"), 12, 7)
    return b.build()


def dependencies() -> dict:
    b = Board("mam-dependencies", "MAM — Redis, Elasticsearch, PostgreSQL, MinIO",
              "Dépendances déployées par le MAM : file de tâches (Redis), recherche et logs (Elasticsearch), "
              "source de vérité (PostgreSQL), stockage objet (MinIO).")
    b.row("Redis")
    b.add(stat("Redis", [target(f'max(redis_up{{{NS}}})', "joignable")], steps=RED_GREEN, mappings=UP_MAP), 4, 5)
    b.add(ts("Mémoire / maxmemory", [target(f'max(redis_memory_used_bytes{{{NS}}}) / max(redis_memory_max_bytes{{{NS}}} > 0)', "utilisée")], "percentunit",
             desc="Politique noeviction : à 100 %, les nouvelles tâches sont refusées.",
             thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 0.85}]), 10, 5)
    b.add(ts("Commandes par seconde", [target(f'sum(rate(redis_commands_processed_total{{{NS}}}[5m]))', "commandes")], "ops"), 10, 5)
    b.add(ts("Clients connectés", [target(f'max(redis_connected_clients{{{NS}}})', "clients")], "short"), 8, 6)
    b.add(ts("Longueur des files (Redis)", [target(f'max by (key) (redis_key_size{{{NS}, key=~"mam:q:.*"}})', "{{key}}")], "short"), 8, 6)
    b.add(ts("Clés par base", [target(f'max by (db) (redis_db_keys{{{NS}}})', "{{db}}")], "short"), 8, 6)
    b.row("Elasticsearch")
    b.add(stat("État du cluster", [target(f'max by (color) (elasticsearch_cluster_health_status{{{NS}}}) == 1', "{{color}}")],
               mappings=[{"type": "value", "options": {"1": {"text": "actif"}}}], text_mode="name",
               steps=[{"color": "blue", "value": None}]), 4, 5)
    b.add(ts("Tas JVM utilisé", [target(f'max(elasticsearch_jvm_memory_used_bytes{{{NS}, area="heap"}}) / max(elasticsearch_jvm_memory_max_bytes{{{NS}, area="heap"}})', "tas")],
             "percentunit", thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 0.9}]), 10, 5)
    b.add(ts("Documents par index", [target(f'topk(8, max by (index) (elasticsearch_indices_docs{{{NS}}}))', "{{index}}")], "short"), 10, 5)
    b.add(ts("Indexation (docs/s)", [target(f'sum(rate(elasticsearch_indices_indexing_index_total{{{NS}}}[5m]))', "indexés")], "ops"), 8, 6)
    b.add(ts("Recherches (requêtes/s)", [target(f'sum(rate(elasticsearch_indices_search_query_total{{{NS}}}[5m]))', "requêtes")], "ops"), 8, 6)
    b.add(ts("Disque libre (données)", [target(f'min(elasticsearch_filesystem_data_available_bytes{{{NS}}}) / min(elasticsearch_filesystem_data_size_bytes{{{NS}}})', "libre")],
             "percentunit"), 8, 6)
    b.row("PostgreSQL")
    b.add(stat("PostgreSQL", [target(f'max(pg_up{{{NS}}})', "joignable")], steps=RED_GREEN, mappings=UP_MAP), 4, 5)
    b.add(ts("Connexions par état", [target(f'sum by (state) (pg_stat_activity_count{{{NS}, datname="mam"}})', "{{state}}")], "short"), 10, 5)
    b.add(ts("Transactions par seconde", [target(f'sum(rate(pg_stat_database_xact_commit{{{NS}, datname="mam"}}[5m]))', "validées", "A"),
                                          target(f'sum(rate(pg_stat_database_xact_rollback{{{NS}, datname="mam"}}[5m]))', "annulées", "B")], "ops"), 10, 5)
    b.add(ts("Taille de la base", [target(f'max(pg_database_size_bytes{{{NS}, datname="mam"}})', "mam")], "bytes"), 12, 6)
    b.add(ts("Interblocages et conflits", [target(f'sum(increase(pg_stat_database_deadlocks{{{NS}, datname="mam"}}[1h]))', "interblocages (1 h)")], "short"), 12, 6)
    b.row("MinIO (stockage objet)")
    b.add(ts("Espace utilisé", [target(f'max(minio_cluster_usage_total_bytes{{{NS}}})', "utilisé", "A"),
                                target(f'max(minio_cluster_capacity_usable_free_bytes{{{NS}}})', "libre", "B")], "bytes"), 8, 6)
    b.add(ts("Objets stockés", [target(f'max(minio_cluster_usage_object_total{{{NS}}})', "objets")], "short"), 8, 6)
    b.add(ts("Requêtes S3 et erreurs", [target(f'sum(rate(minio_s3_requests_total{{{NS}}}[5m]))', "requêtes", "A"),
                                        target(f'sum(rate(minio_s3_requests_errors_total{{{NS}}}[5m])) or vector(0)', "erreurs", "B")], "ops"), 8, 6)
    return b.build()


BOARDS = {"mam-overview": overview, "mam-containers": containers, "mam-api": api, "mam-queues": queues,
          "mam-video": video, "mam-indexing": indexing, "mam-ingest": ingest, "mam-dependencies": dependencies}


def render(platform: str = "k8s") -> dict[str, str]:
    global PLATFORM
    previous, PLATFORM = PLATFORM, platform
    try:
        return {f"{name}.json": json.dumps(fn(), ensure_ascii=False, indent=2) + "\n" for name, fn in BOARDS.items()}
    finally:
        PLATFORM = previous


def main(argv: list[str]) -> int:
    outputs = {OUT: render("k8s"), OUT_COMPOSE: render("compose")}
    if "--check" in argv:
        stale = [str(out / n) for out, files in outputs.items() for n, content in files.items()
                 if not (out / n).exists() or (out / n).read_text() != content]
        if stale:
            print("tableaux de bord à régénérer :", ", ".join(stale))
            return 1
        return 0
    for out, files in outputs.items():
        out.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            (out / name).write_text(content)
        print(f"{len(files)} tableaux de bord écrits dans {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
