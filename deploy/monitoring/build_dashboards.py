#!/usr/bin/env python3
"""Génère les tableaux de bord Grafana de Theia (dashboards/*.json) à partir de cette description unique.

    python3 deploy/monitoring/build_dashboards.py          # régénère deploy/monitoring/grafana/dashboards/
    python3 deploy/monitoring/build_dashboards.py --check  # échoue s'ils ne sont pas à jour
    python3 deploy/monitoring/build_dashboards.py --live http://127.0.0.1:9090   # exécute chaque requête sur un
        # Prometheus réel : séries renvoyées, et métriques inconnues (absentes de toute la rétention) signalées

Communs à Docker Swarm et Docker Compose : Prometheus donne aux cibles les mêmes étiquettes dans les deux cas
(namespace="mam", app, pod = nom du service, container ; prometheus.swarm.yml et prometheus.yml). Conteneurs et
limites : cAdvisor ; hôtes : node-exporter. Les traces s'ouvrent dans Grafana (Explore, source Jaeger : interface
Jaeger non publiée). Logs : source Loki (uid mam-loki, requêtes LogQL sur les labels service, level, environment).

Chaque requête porte sur des métriques réellement exposées : mam_* (mam/metrics.py) et exporters déployés
(cAdvisor, node-exporter, redis_exporter, elasticsearch-exporter, postgres-exporter, MinIO, Jaeger) — noms
relevés sur la pile déployée (tests/fixtures/compose_exporter_metrics.txt, vérifié par tests/test_monitoring.py).
Liens contextuels : logs (Grafana Explore, tableau de bord « Theia — Logs ») et traces d'un service, depuis les
panneaux et l'en-tête.
"""
import json
import sys
from pathlib import Path
from urllib.parse import quote

OUT = Path(__file__).resolve().parent / "grafana" / "dashboards"
PROM = {"type": "prometheus", "uid": "${datasource}"}
LOGS = {"type": "loki", "uid": "mam-loki"}
PROBLEMS = 'level=~"warning|error|critical"'
NS = 'namespace="$namespace"'
SERVICES = "api|indexer|transcoder|search-sync"
TAGS = ["mam"]


# --- Liens -------------------------------------------------------------------------------------------------

def explore_logs(query: str) -> str:
    """URL Grafana Explore sur la source de logs Loki (requête LogQL)."""
    left = {"datasource": "mam-loki", "queries": [{"refId": "A", "datasource": LOGS, "expr": query, "queryType": "range"}],
            "range": {"from": "${__from}", "to": "${__to}"}}
    return "/explore?orgId=1&left=" + quote(json.dumps(left, separators=(",", ":")), safe="${}_.")


def explore_traces(service: str) -> str:
    """URL Grafana Explore sur la source Jaeger (recherche des traces d'un service)."""
    left = {"datasource": "jaeger", "queries": [{"refId": "A", "datasource": {"type": "jaeger", "uid": "jaeger"},
                                                 "queryType": "search", "service": service}],
            "range": {"from": "${__from}", "to": "${__to}"}}
    return "/explore?orgId=1&left=" + quote(json.dumps(left, separators=(",", ":")), safe="${}_.")


def explore_trace(trace_id: str) -> str:
    """URL Grafana Explore affichant une trace Jaeger par son identifiant."""
    left = {"datasource": "jaeger", "queries": [{"refId": "A", "datasource": {"type": "jaeger", "uid": "jaeger"}, "query": trace_id}],
            "range": {"from": "${__from}", "to": "${__to}"}}
    return "/explore?orgId=1&left=" + quote(json.dumps(left, separators=(",", ":")), safe="${}_.")


def traces_link(title: str, service: str | None) -> dict:
    """Lien vers les traces dans Grafana Explore (source Jaeger ; l'interface Jaeger n'est pas publiée)."""
    return {"title": title, "url": explore_traces(service or "")}


def service_links(label: str = "app") -> list:
    """Liens de panneau pour la série survolée : logs (Grafana Explore, tableau de bord des logs) et traces (Jaeger)."""
    svc = "${__field.labels.%s}" % label
    return [
        {"title": f"Logs de {svc}", "url": explore_logs('{service="%s"}' % svc)},
        {"title": f"Erreurs de {svc}", "url": explore_logs('{service="%s", level=~"error|critical"}' % svc)},
        {"title": f"Tableau de bord des logs ({svc})", "url": "/d/mam-logs?var-service=" + svc + "&${__url_time_range}"},
        traces_link(f"Traces de {svc} (Jaeger)", "mam-" + svc),
    ]


def dash_links() -> list:
    return [
        {"title": "Tableaux de bord Theia", "type": "dashboards", "tags": TAGS, "asDropdown": True, "includeVars": True, "keepTime": True},
        {"title": "Logs", "type": "link", "icon": "doc", "url": "/d/mam-logs", "keepTime": True},
        {"title": "Erreurs (Explore)", "type": "link", "icon": "bolt", "url": explore_logs('{service=~".+", level=~"error|critical"}')},
        {"title": "Jaeger", "type": "link", "icon": "external link", **traces_link("Jaeger", None)},
        {"title": "Alertes", "type": "link", "icon": "bolt", "url": "/alerting/list?search=component%3Dmam"},
    ]


# --- Descriptions des panneaux ----------------------------------------------------------------------------
# Une phrase par panneau : ce qu'il montre et quand s'inquiéter. Appliquées par Board.add aux panneaux sans
# description (les descriptions écrites sur place restent prioritaires) ; tests/test_monitoring.py exige qu'aucun
# panneau ne reste sans description.
DESCRIPTIONS = {
    # Theia — Traces et relations entre services
    "Graphe des services": "Qui appelle qui, d'après les traces : requêtes reçues (user → API), appels à Elasticsearch, tâches confiées aux workers par les files Redis (API → indexer → transcoder). Nœud : appels reçus sur la période ; survol d'un lien : appels et échecs.",
    "Liens entre services": "Chaque couple appelant → appelé sur la période : appels, échecs et durée p95 côté appelé. Un lien absent signale un service qui ne reçoit plus de travail (file bloquée, worker arrêté).",
    "Spans reçus par seconde, par service": "Requêtes HTTP et tâches reçues par service (traces échantillonnées) ; le lien ouvre les traces du service.",
    "Part de spans en erreur, par service": "Part des requêtes et tâches terminées en erreur, par service (traces échantillonnées) ; détail dans les logs ou en ouvrant une trace d'exemple.",
    "Opérations les plus lentes (p95 sur la période)": "Routes HTTP, tâches et jobs classés par durée p95 sur la période, avec leur nombre de spans échantillonnés.",
    "Traces d'exemple (cliquer sur un point)": "Durée p95 des requêtes et tâches par service (transcodages : plusieurs minutes normalement) ; chaque point est une trace réelle (exemplaire) : cliquer dessus puis sur le lien Jaeger l'ouvre dans Explore, avec ses spans et ses logs.",
    "Logs de la trace saisie": "Logs de tous les services portant l'identifiant saisi en haut (« Trace ») ; le lien du panneau ouvre la trace dans Explore.",
    # Vue d'ensemble
    "Dépendances": "Redis (file de tâches), PostgreSQL (données), Elasticsearch (recherche, rouge = indisponible), MinIO (fichiers), Jaeger (traces). INJOIGNABLE : le service dépendant est dégradé.",
    "Alertes Theia en cours": "Alertes Prometheus de Theia déclenchées en ce moment ; le lien ouvre leur détail.",
    "Part d'erreurs 5xx": "Part des requêtes de l'API terminées par une erreur du serveur ; au-delà de 5 %, consulter les logs de l'API.",
    "Latence API p95": "95 % des requêtes de l'API répondent en moins de cette durée ; orange au-delà de 1 s, rouge au-delà de 2,5 s.",
    "Tâches en attente": "Tâches qui attendent un worker, par file (index, derive, search) ; une hausse durable signale des workers saturés ou arrêtés.",
    "Tâches abandonnées (cumul)": "Tâches abandonnées après toutes leurs tentatives (liste des échecs de chaque file) ; à relancer après correction.",
    "Retards : plus ancien élément en attente": "Âge du plus ancien média non indexé, dérivé en attente (par type) et changement non synchronisé vers la recherche ; 0 = rien en attente.",
    "Dérivés en échec (total)": "Vignettes, proxys et pivots en échec définitif ; à relancer depuis la page Jobs.",
    "CPU des nœuds": "Utilisation CPU de chaque nœud (hors temps d'inactivité) ; orange au-delà de 85 %, rouge au-delà de 95 %.",
    "Mémoire disponible des nœuds": "Part de la mémoire encore disponible sur chaque nœud ; orange sous 20 %, rouge sous 10 %.",
    "Disque libre des nœuds": "Espace libre du système de fichiers racine de chaque nœud (images, volumes, médias en local) ; orange sous 20 %, rouge sous 10 %.",
    "Conteneurs proches de leur limite mémoire": "Nombre de conteneurs au-delà de 80 % de leur limite mémoire (risque d'arrêt pour mémoire épuisée).",
    "Requêtes API par seconde": "Trafic de l'API par code de réponse (2xx, 3xx, 4xx, 5xx).",
    "Tâches terminées par minute": "Débit des workers : tâches terminées avec succès par minute, par file.",
    "Jobs FFmpeg terminés par heure": "Vignettes, proxys, pivots et proxys en direct produits par heure (toutes issues confondues).",
    "Erreurs des services Theia": "Dernières erreurs (error, critical) de tous les services, avec leur message explicite et l'action conseillée (champ mam.action).",
    # API
    "Requêtes par seconde, par route": "Les 10 routes les plus sollicitées (modèle de chemin, ex. /assets/{asset_id}).",
    "Requêtes par code": "Toutes les requêtes par code de réponse, empilées.",
    "Requêtes en cours": "Requêtes en cours de traitement par l'API à cet instant.",
    "Erreurs 5xx par route": "Routes qui renvoient des erreurs du serveur ; 0 en fonctionnement normal. Le lien ouvre les logs d'erreur de l'API.",
    "Latence globale": "Médiane (p50), p95 et p99 de la durée des requêtes de l'API ; orange au-delà de 1 s, rouge au-delà de 2,5 s.",
    "Latence p95 par route": "Les 10 routes les plus lentes au 95e centile ; les téléchargements et dépôts de gros fichiers sont naturellement longs.",
    "Routes les plus lentes (p95 sur 1 h)": "Classement des routes les plus lentes sur la dernière heure, avec leur nombre de requêtes.",
    "Logs de l'API (avertissements et erreurs)": "Avertissements et erreurs de l'API (requêtes 5xx, dépendances injoignables…).",
    # Conteneurs
    "CPU par pod": "Cœurs CPU consommés par chaque service.",
    "CPU / limite": "CPU consommé rapporté à la limite du conteneur ; au-delà de 90 %, le conteneur est bridé.",
    "Mémoire (working set) par pod": "Mémoire réellement utilisée par chaque service (working set, comparée à la limite).",
    "Mémoire / limite": "Mémoire rapportée à la limite du conteneur ; à 100 %, le conteneur est arrêté (OOM) puis redémarré.",
    "Réseau reçu par pod": "Octets reçus par seconde par service (dépôts, flux SRT, lecture des stockages).",
    "Réseau émis par pod": "Octets émis par seconde par service (lecture des médias, envoi vers le stockage objet).",
    "Écritures disque par pod": "Octets écrits par seconde sur le disque du conteneur (fichiers temporaires FFmpeg, ingest).",
    # Dépendances
    "Redis": "Redis répond à l'exporter ; INJOIGNABLE : plus aucune tâche n'est distribuée.",
    "Commandes par seconde": "Activité de Redis (files de tâches, places FFmpeg, jetons média).",
    "Clients connectés": "Connexions ouvertes vers Redis par les services.",
    "Longueur des files (Redis)": "Taille brute des listes de tâches dans Redis (en attente, en cours, échecs).",
    "Clés par base": "Nombre de clés par base Redis.",
    "État du cluster": "Couleur de santé d'Elasticsearch : green (tout va bien), yellow (copies manquantes, normal avec un seul nœud), red (données indisponibles).",
    "Tas JVM utilisé": "Mémoire du tas Java d'Elasticsearch ; orange au-delà de 75 %, rouge au-delà de 90 % (ralentissements, refus).",
    "Documents par index": "Documents des index principaux (médias, logs).",
    "Indexation (docs/s)": "Documents écrits par seconde dans Elasticsearch (synchronisation des médias pour la recherche).",
    "Recherches (requêtes/s)": "Requêtes de recherche exécutées par Elasticsearch.",
    "Disque libre (données)": "Espace libre du volume de données d'Elasticsearch ; sous 15 %, Elasticsearch cesse d'écrire (seuils de disque).",
    "PostgreSQL": "PostgreSQL répond à l'exporter ; INJOIGNABLE : l'API et les workers sont arrêtés.",
    "Connexions par état": "Connexions à la base de Theia par état (active, idle…).",
    "Transactions par seconde": "Transactions validées et annulées par seconde sur la base de Theia.",
    "Taille de la base": "Taille de la base de données de Theia.",
    "Interblocages et conflits": "Interblocages détectés par PostgreSQL sur la dernière heure ; 0 attendu.",
    "Espace utilisé": "Espace occupé et espace libre du stockage objet (originaux, dérivés).",
    "Objets stockés": "Nombre d'objets dans le stockage objet.",
    "Requêtes S3 et refus": "Requêtes S3 reçues par MinIO, et requêtes refusées (authentification, en-têtes, signature, horodatage) ; des refus répétés signalent une configuration erronée.",
    # Indexation
    "Médias par statut": "Médias par statut d'indexation (pending, processing, indexed, failed).",
    "Plus ancien média non indexé": "Âge du plus ancien média en attente d'indexation ; rouge au-delà de 30 min.",
    "Indexations par issue": "Indexations terminées par issue : done (réussie), retry (nouvel essai), abandoned (abandon).",
    "Durée ffprobe (p50 / p95)": "Durée de lecture des métadonnées par ffprobe.",
    "Changements à synchroniser": "Changements de médias pas encore envoyés à Elasticsearch ; reste proche de 0 en fonctionnement normal.",
    "Plus ancien changement non synchronisé": "Retard de la recherche sur la base ; au-delà de quelques minutes, vérifier search-sync et Elasticsearch.",
    "Synchronisations par issue": "Synchronisations vers Elasticsearch par issue (done, retry, abandoned).",
    "Médias absents de leur stockage": "Médias indexés en place dont le fichier a disparu du stockage SMB/NFS au dernier scan.",
    "Scans en attente / en cours": "Scans de stockage demandés ou en cours.",
    "Scans par issue": "Scans terminés sur la dernière heure, par issue (completed, failed, cancelled).",
    "Ancienneté du dernier scan": "Temps écoulé depuis le dernier scan de chaque stockage actif (surveillance : quelques minutes au plus).",
    "Durée des scans (p95)": "Durée d'un scan complet d'un stockage.",
    "Logs de l'indexation et des stockages": "Avertissements et erreurs de l'indexer, de la synchronisation de la recherche et du service de montage.",
    # Ingest
    "Enregistrements par statut": "Enregistrements des flux SRT et RTMP par statut (receiving, finalizing, completed, failed), d'après la base.",
    "Proxys en direct par état": "Proxys de visionnage en direct par état, d'après la base.",
    "Réceptions en cours": "Flux SRT et RTMP en cours de réception par le service d'ingest.",
    "Réceptions terminées par raison": "Fins de réception sur la dernière heure, par raison (fin du flux, limite de durée ou de taille, arrêt…).",
    "Finalisations par issue": "Envois des enregistrements vers la médiathèque sur la dernière heure (completed, retry, failed).",
    "Logs de l'ingest": "Avertissements et erreurs du service d'ingest (réception SRT et MXL, finalisation, espace disque, lectures en direct MXL).",
    "Flux MXL actifs": "Flux MXL dont l'écrivain (application MXL) écrit normalement.",
    "Flux MXL interrompus": "Flux dont l'écrivain est présent mais n'écrit plus depuis plus de 3 s (application bloquée ou source coupée) ; 0 attendu.",
    "Flux MXL arrêtés": "Flux présents dans les domaines sans écrivain (application MXL arrêtée) ; normal hors exploitation.",
    "Aperçus MXL en direct": "Lectures « Regarder en direct » ouvertes (2 au plus en même temps) ; chacune encode un aperçu léger.",
    "Âge des mesures MXL": "Ancienneté des dernières mesures publiées par le service d'ingest (toutes les 5 s) ; au-delà de 30 s, le service d'ingest ne mesure plus.",
    "Flux MXL par état": "Évolution du nombre de flux MXL actifs, interrompus et arrêtés.",
    "Débit des flux MXL": "Débit non compressé mesuré de chaque flux qui a un écrivain (rythme des grains × taille d'un grain).",
    "Écart de cadence MXL": "Écart entre la cadence mesurée et la cadence nominale du flux ; au-delà de ±2 %, écrivain en retard ou horloge de la source décalée.",
    "Latence des flux MXL": "Délai entre l'écriture d'un grain et le moment où il peut être lu (borne haute donnée par mxl-info).",
    "Âge de la dernière écriture MXL": "Temps écoulé depuis la dernière écriture d'un flux vidéo au moment du relevé ; au-delà de 3 s, le flux est interrompu.",
    # Files
    "En attente": "Tâches en attente d'un worker, par file.",
    "En cours": "Tâches prises par un worker, par file.",
    "Abandonnées (liste des échecs)": "Tâches abandonnées après toutes leurs tentatives, par file.",
    "Tâches par type": "Tâches réussies par seconde, par file et type (index, thumbnail, proxy, pivot, live, sync).",
    "Durée des tâches (p95)": "Durée de traitement au 95e centile, par file et type.",
    "Tâches en cours par pod": "Tâches en cours dans chaque processus worker.",
    "Conteneurs des workers": "Conteneurs des workers en marche (indexer, transcoder, search-sync, ingest).",
    # Vidéo
    "Jobs FFmpeg par type et issue": "Jobs FFmpeg terminés par type (thumbnail, proxy, pivot, live) et issue (success, failed, timeout, error).",
    "Taux de réussite (1 h)": "Part des jobs FFmpeg réussis sur la dernière heure, par type ; une baisse signale des fichiers illisibles ou des ressources insuffisantes.",
    "Durée des jobs (p50 / p95)": "Durée des jobs FFmpeg par type (un proxy ou un pivot dure en proportion de la durée du média).",
    "Jobs en cours": "Jobs FFmpeg en cours dans le transcoder, par type.",
    "Dérivés par statut": "Dérivés par type et statut, d'après la base.",
    "Plus ancien dérivé en attente": "Âge du plus ancien dérivé en attente ou en cours, par type ; rouge au-delà d'une heure.",
    "Volume produit": "Octets de dérivés produits par seconde (vignettes, proxys, pivots).",
    "Dérivés en échec": "Dérivés en échec définitif par type ; le lien ouvre la page Jobs pour les relancer.",
    "Segments HLS publiés": "Segments du proxy en direct publiés par minute pendant une réception.",
    "Logs du transcodage": "Avertissements et erreurs du transcoder, du lanceur de conteneurs et des jobs FFmpeg (sortie d'erreur de FFmpeg).",
}
LATENCY = [{"color": "transparent", "value": None}, {"color": "orange", "value": 1}, {"color": "red", "value": 2.5}]
HIGH_USAGE = [{"color": "transparent", "value": None}, {"color": "orange", "value": 0.85}, {"color": "red", "value": 0.95}]
LOW_FREE = [{"color": "red", "value": None}, {"color": "orange", "value": 0.1}, {"color": "transparent", "value": 0.2}]


# --- Panneaux ----------------------------------------------------------------------------------------------

class Board:
    def __init__(self, uid: str, title: str, description: str):
        self.uid, self.title, self.description = uid, title, description
        self.panels: list = []
        self.y = 0
        self.x = 0
        self.row_h = 0
        self.next_id = 1
        self.variables: list = []          # variables propres au tableau de bord (après datasource et namespace)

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
        if not panel.get("description") and panel.get("title") in DESCRIPTIONS:
            panel["description"] = DESCRIPTIONS[panel["title"]]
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
                *self.variables,
            ]},
            "annotations": {"list": [{"name": "Alertes Theia", "datasource": PROM, "enable": False, "iconColor": "red",
                                      "expr": 'ALERTS{component="mam", alertstate="firing"}', "step": "60s",
                                      "titleFormat": "{{alertname}}", "textFormat": "{{summary}}", "useValueForTime": False}]},
        }


def by_node(expr: str) -> str:
    """Série par nœud nommée par son hôte (étiquette nodename de node_uname_info), pas par l'adresse de l'exporter :
    en Swarm, instance = adresse interne de la tâche node-exporter (10.0.x.y:9100), illisible et changeante. Regroupé
    par nodename : une tâche recréée (redémarrage de Docker, mise à jour) change d'adresse mais reste la même courbe."""
    return f"max by (nodename) (({expr}) * on (instance) group_left (nodename) node_uname_info)"


def target(expr: str, legend: str = "", ref: str = "A", instant: bool = False) -> dict:
    t = {"datasource": PROM, "expr": expr, "legendFormat": legend or "__auto", "refId": ref}
    if instant:
        t.update({"instant": True, "range": False, "format": "table"})
    return t


def ts(title: str, targets: list, unit: str = "short", desc: str = "", stack: bool = False, links=None,
       min0: bool = True, thresholds=None, legend_calcs=("mean", "max", "lastNotNull"), zero: bool = False) -> dict:
    """`zero` : compte d'événements, 0 affiché (au lieu de « No data ») tant que rien ne s'est produit."""
    defaults = {"unit": unit, "custom": {"lineWidth": 1, "fillOpacity": 15 if stack else 8, "showPoints": "never",
                                         "stacking": {"mode": "normal" if stack else "none"}, "spanNulls": True}}
    if min0:
        defaults["min"] = 0
    if thresholds:
        defaults["thresholds"] = {"mode": "absolute", "steps": thresholds}
        defaults["custom"]["thresholdsStyle"] = {"mode": "line+area"}
    if links:
        defaults["links"] = links
    if zero:
        defaults["noValue"] = "0"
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


def loki_target(expr: str, legend: str = "", ref: str = "A", query_type: str = "range") -> dict:
    return {"refId": ref, "datasource": LOGS, "expr": expr, "queryType": query_type, "legendFormat": legend}


def prom_var(name: str, label: str, query: str, all_value: str = ".*") -> dict:
    """Variable Prometheus à choix multiple (« All » par défaut)."""
    return {"name": name, "label": label, "type": "query", "datasource": PROM, "refresh": 2, "sort": 1,
            "query": {"query": query, "refId": f"var-{name}"}, "definition": query, "includeAll": True, "multi": True,
            "allValue": all_value, "current": {"text": ["All"], "value": ["$__all"]}, "hide": 0}


def pie(title: str, expr: str, legend: str, desc: str = "") -> dict:
    """Camembert (donut) d'une répartition, nombre et pourcentage dans la légende."""
    return {"type": "piechart", "title": title, "description": desc, "datasource": PROM,
            "targets": [target(expr, legend, instant=False) | {"instant": True, "range": False}],
            "fieldConfig": {"defaults": {"unit": "short", "color": {"mode": "palette-classic"}}, "overrides": []},
            "options": {"pieType": "donut", "displayLabels": ["percent"],
                        "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "legend": {"displayMode": "table", "placement": "right", "values": ["value", "percent"],
                                   "sortBy": "Value", "sortDesc": True},
                        "tooltip": {"mode": "single"}}}


def bars(title: str, expr: str, label: str, desc: str = "", ordered: bool = False, unit: str = "short") -> dict:
    """Barres par catégorie (requête instantanée) : triées par rang (`ordered`, label rank) ou par valeur."""
    sort = {"id": "sortBy", "options": {"sort": [{"field": "rank" if ordered else "Value", "desc": not ordered}]}}
    if ordered:   # rang numérique (le label est une chaîne : « 10 » avant « 2 » sinon)
        sort = [{"id": "convertFieldType", "options": {"conversions": [{"targetField": "rank", "destinationType": "number"}]}}, sort]
    else:
        sort = [sort]
    return {"type": "barchart", "title": title, "description": desc, "datasource": PROM,
            "targets": [target(expr, "", "A", True)],
            "transformations": [*sort, {"id": "organize", "options": {"includeByName": {label: True, "Value": True},
                                                                       "renameByName": {"Value": "Médias"}}}],
            "fieldConfig": {"defaults": {"unit": unit, "min": 0, "color": {"mode": "fixed", "fixedColor": "blue"},
                                         "custom": {"fillOpacity": 80, "lineWidth": 0}}, "overrides": []},
            "options": {"xField": label, "orientation": "auto", "showValue": "always", "barWidth": 0.7,
                        "legend": {"showLegend": False, "displayMode": "list", "placement": "bottom"},
                        "tooltip": {"mode": "single"}, "xTickLabelRotation": 0}}


def share_table(title: str, expr: str, label: str, header: str, desc: str = "", ordered: bool = False) -> dict:
    """Nombre et pourcentage par catégorie (deux requêtes instantanées fusionnées)."""
    t = table(title, [target(expr, "", "A", True), target(f"{expr} / scalar(sum({expr}))", "", "B", True)], desc=desc,
              rename={label: header, "Value #A": "Médias", "Value #B": "Part"}, units={"Part": "percentunit"})
    keep = {label: True, "Value #A": True, "Value #B": True}
    t["transformations"] = [{"id": "merge"},
                            {"id": "sortBy", "options": {"sort": [{"field": "Value #A", "desc": True}]}},
                            {"id": "organize", "options": {"includeByName": keep, "renameByName": {label: header, "Value #A": "Médias", "Value #B": "Part"},
                                                           "indexByName": {label: 0, "Value #A": 1, "Value #B": 2}}}]
    if ordered:
        t["transformations"][1] = {"id": "sortBy", "options": {"sort": [{"field": "rank"}]}}
        t["transformations"].insert(1, {"id": "convertFieldType", "options": {"conversions": [{"targetField": "rank", "destinationType": "number"}]}})
    t["fieldConfig"]["overrides"].append({"matcher": {"id": "byName", "options": "Part"}, "properties": [
        {"id": "custom.cellOptions", "value": {"type": "gauge", "mode": "basic"}}, {"id": "max", "value": 1}, {"id": "min", "value": 0}]})
    return t


def logs_panel(title: str, query: str, desc: str = "") -> dict:
    """Panneau de logs Loki : la ligne JSON des services Theia est conservée (détails : champs, trace_id → Jaeger)."""
    return {"type": "logs", "title": title, "description": desc or DESCRIPTIONS.get(title, ""), "datasource": LOGS,
            "targets": [loki_target(query)],
            "options": {"showTime": True, "showLabels": False, "showCommonLabels": False, "wrapLogMessage": True,
                        "sortOrder": "Descending", "enableLogDetails": True, "dedupStrategy": "none",
                        "prettifyLogMessage": False}}


def problems(services: str) -> str:
    """Avertissements et erreurs des services (expression régulière sur le label service)."""
    return '{service=~"%s", %s}' % (services, PROBLEMS)


UP_MAP = [{"type": "value", "options": {"0": {"text": "INJOIGNABLE", "color": "red"}, "1": {"text": "OK", "color": "green"}}}]
RED_GREEN = [{"color": "red", "value": None}, {"color": "green", "value": 1}]
ZERO_OK = [{"color": "green", "value": None}, {"color": "red", "value": 1}]


def pct(expr_num: str, expr_den: str) -> str:
    return f"({expr_num}) / clamp_min({expr_den}, 1e-9)"


def limit(resource: str) -> str:
    """Limite CPU (cœurs) ou mémoire (octets) par conteneur, lue par cAdvisor (deploy.resources.limits / mem_limit)."""
    if resource == "cpu":
        return f'(container_spec_cpu_quota{{{NS}, pod!=""}} > 0) / container_spec_cpu_period{{{NS}, pod!=""}}'
    return f'(container_spec_memory_limit_bytes{{{NS}, pod!=""}} > 0 < 1e15)'


# --- Tableaux de bord --------------------------------------------------------------------------------------

def overview() -> dict:
    b = Board("mam-overview", "Theia — Vue d'ensemble",
              "En un coup d'œil : disponibilité des services et dépendances, erreurs, performances et retards, ressources "
              "des nœuds et conteneurs, activité. Chaque panneau renvoie vers le tableau de bord détaillé ou les logs.")
    C = f'{NS}, container!="", container!="POD"'
    b.row("État et disponibilité")
    b.add(stat("Services Theia", [target(f'max by (app) (up{{{NS}, job="$namespace/mam-services"}})', "{{app}}")],
               desc="Services de Theia dont Prometheus lit les métriques (processus vivant) : api, indexer, transcoder, "
                    "search-sync, ingest. Le lanceur FFmpeg et le service de montage n'exposent pas de métriques : leur "
                    "conteneur apparaît dans « Conteneurs en marche ». Lien : logs et traces du service.",
               steps=RED_GREEN, mappings=UP_MAP, links=service_links()), 12, 4)
    b.add(stat("Dépendances", [
        target(f'max(redis_up{{{NS}}})', "Redis", "A"),
        target(f'max(pg_up{{{NS}}})', "PostgreSQL", "B"),
        target(f'max(elasticsearch_cluster_health_status{{{NS}, color="red"}} == bool 0)', "Elasticsearch (non rouge)", "C"),
        target(f'max(up{{{NS}, job="$namespace/mam-minio"}})', "MinIO", "D"),
        target(f'max(up{{{NS}, app="jaeger"}})', "Jaeger", "E"),
    ], steps=RED_GREEN, mappings=UP_MAP), 12, 4)
    b.add(stat("Conteneurs en marche", [
        target(f'count(container_start_time_seconds{{{NS}, pod!="", pod!="ffmpeg-job"}})', "services", "A"),
        target(f'count(container_start_time_seconds{{{NS}, pod="ffmpeg-job"}}) or vector(0)', "jobs FFmpeg", "B")], color="none",
        desc="Conteneurs de la pile vus par cAdvisor ; jobs FFmpeg : conteneurs de transcodage dédiés."), 6, 4)
    b.add(stat("Démarrés depuis moins d'1 h", [target(f'count((time() - container_start_time_seconds{{{NS}, pod!="", pod!="ffmpeg-job"}}) < 3600) or vector(0)', "conteneurs")],
               desc="Conteneurs (re)démarrés récemment : mise à jour, arrêt inattendu ou redémarrage en boucle (orange dès 1, rouge dès 5).",
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}, {"color": "red", "value": 5}], unit="none"), 6, 4)
    b.add(stat("Alertes Theia en cours", [target('count(ALERTS{component="mam", alertstate="firing"}) or vector(0)', "alertes")],
               steps=ZERO_OK, links=[{"title": "Voir les alertes", "url": "/alerting/list?search=component%3Dmam"}]), 6, 4)
    b.add(stat("État partagé lisible (API)", [target(f'min by (source) (mam_state_source_up{{{NS}}})', "{{source}}")],
               desc="L'API lit Redis et PostgreSQL pour les métriques d'état (files, retards) ; INJOIGNABLE : ces panneaux sont figés.",
               steps=RED_GREEN, mappings=UP_MAP), 6, 4)
    b.row("Erreurs")
    b.add(ts("Part d'erreurs 5xx", [target(pct(f'sum(rate(mam_http_requests_total{{{NS}, status=~"5.."}}[5m]))',
                                               f'sum(rate(mam_http_requests_total{{{NS}}}[5m]))') + " or vector(0)", "5xx")], "percentunit",
             thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 0.05}],
             links=[{"title": "Erreurs de l'API (Grafana)", "url": explore_logs('{service="api", level=~"error|critical"}')}]), 8, 7)
    b.add(ts("Tâches abandonnées (cumul)", [target(f'max by (queue) (mam_queue_tasks{{{NS}, state="failed"}})', "{{queue}}")], "short",
             thresholds=[{"color": "transparent", "value": None}, {"color": "orange", "value": 1}]), 8, 7)
    b.add(stat("Dérivés en échec (total)", [target(f'sum(mam_derivatives{{{NS}, status="failed"}}) or vector(0)', "en échec")],
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}], color="value",
               links=[{"title": "Page Jobs de Theia (relance)", "url": "/ui/#/jobs?status=failed"}]), 8, 7)
    b.row("Performances et retards")
    b.add(ts("Latence API p95", [target(f'histogram_quantile(0.95, sum by (le) (rate(mam_http_request_duration_seconds_bucket{{{NS}}}[5m])))', "p95")],
             "s", thresholds=LATENCY), 8, 7)
    b.add(ts("Tâches en attente", [target(f'max by (queue) (mam_queue_tasks{{{NS}, state="pending"}})', "{{queue}}")], "short"), 8, 7)
    b.add(ts("Retards : plus ancien élément en attente", [
        target(f'max(mam_asset_oldest_unindexed_seconds{{{NS}}})', "indexation", "A"),
        target(f'max by (kind) (mam_derivative_oldest_pending_seconds{{{NS}}})', "{{kind}}", "B"),
        target(f'max(mam_search_outbox_oldest_seconds{{{NS}}})', "synchro recherche", "C")], "s",
        thresholds=[{"color": "transparent", "value": None}, {"color": "orange", "value": 900}, {"color": "red", "value": 3600}]), 8, 7)
    b.row("Ressources")
    b.add(ts("CPU des nœuds", [target(by_node('1 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m]))'), "{{nodename}}")],
             "percentunit", thresholds=HIGH_USAGE), 6, 7)
    b.add(ts("Mémoire disponible des nœuds", [target(by_node('node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes'), "{{nodename}}")],
             "percentunit", thresholds=LOW_FREE), 6, 7)
    b.add(ts("Disque libre des nœuds", [target(by_node('min by (instance) (node_filesystem_avail_bytes{fstype!~"tmpfs|overlay|squashfs", mountpoint="/"} / '
                                               'node_filesystem_size_bytes{fstype!~"tmpfs|overlay|squashfs", mountpoint="/"})'), "{{nodename}}")],
             "percentunit", thresholds=LOW_FREE), 6, 7)
    b.add(stat("Conteneurs proches de leur limite mémoire", [target(
        f'count((sum by (pod, container) (container_memory_working_set_bytes{{{C}}}) / sum by (pod, container) ({limit("memory")})) > 0.8) or vector(0)',
        "conteneurs")], steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}], color="value", unit="none",
        links=[{"title": "Conteneurs et nœuds", "url": "/d/mam-containers"}]), 6, 7)
    b.row("Activité")
    b.add(ts("Requêtes API par seconde", [target(f'sum by (status) (rate(mam_http_requests_total{{{NS}}}[5m]))', "{{status}}")],
             "reqps", stack=True, zero=True), 8, 7)
    b.add(ts("Tâches terminées par minute", [target(f'sum by (queue) (rate(mam_tasks_total{{{NS}, outcome="done"}}[5m])) * 60', "{{queue}}")],
             "short", zero=True), 8, 7)
    b.add(ts("Jobs FFmpeg terminés par heure", [target(f'sum by (kind) (increase(mam_ffmpeg_jobs_total{{{NS}}}[1h]))', "{{kind}}")],
             "short", zero=True, links=[{"title": "FFmpeg, proxys et vignettes", "url": "/d/mam-video"}]), 8, 7)
    b.add(ts("Jobs de workflow terminés par heure",
             [target(f'sum by (outcome) (increase(mam_workflow_runs_finished_total{{{NS}}}[1h]))', "{{outcome}}")], "short", zero=True,
             desc="Exécutions de workflow terminées, par issue (réussi, en échec).",
             links=[{"title": "Files de tâches et workflows", "url": "/d/mam-queues"}]), 8, 7)
    b.add(ts("Travaux média des workflows par heure (worker)",
             [target(f'sum by (kind) (increase(mam_workflow_media_finished_total{{{NS}}}[1h]))', "{{kind}}")], "short", zero=True,
             desc="Transcodages, transcriptions Whisper, analyses, rewrap, timecode, conversions, incrustations, slates, PSE, "
                  "contrôles qualité, scripts, copies et dépôts exécutés sur le worker, par type.",
             links=[{"title": "FFmpeg, proxys et vignettes", "url": "/d/mam-video"}]), 8, 7)
    b.add(ts("Étapes de workflow actives",
             [target(f'sum by (state) (max by (brick, state) (mam_workflow_steps_active{{{NS}}}))', "{{state}}")], "short", stack=True,
             desc="Étapes prêtes, en action, en pause (attente d'un événement, d'une validation, d'un créneau) ou en jonction.",
             links=[{"title": "Files de tâches et workflows", "url": "/d/mam-queues"}]), 8, 7)
    b.row("Logs récents (Loki)")
    b.add(logs_panel("Erreurs des services Theia", '{service=~".+", level=~"error|critical"}'), 24, 9)
    return b.build()


def containers() -> dict:
    b = Board("mam-containers", "Theia — Conteneurs et nœuds",
              "État, ressources et limites des conteneurs du namespace (filtre Service), et des nœuds : indicateurs clés, "
              "plus gros consommateurs, tendances, redémarrages et mémoire épuisée.")
    b.variables.append(prom_var("pod", "Service", f'label_values(container_memory_working_set_bytes{{{NS}, pod!=""}}, pod)'))
    C = f'{NS}, container!="", container!="POD", pod=~"$pod"'
    mem_ratio = (f'sum by (pod) (container_memory_working_set_bytes{{{C}}}) / '
                 f'sum by (pod) ({limit("memory")})').replace('pod!=""}', 'pod!="", pod=~"$pod"}')
    cpu_ratio = (f'sum by (pod) (rate(container_cpu_usage_seconds_total{{{C}}}[5m])) / '
                 f'sum by (pod) ({limit("cpu")})').replace('pod!=""}', 'pod!="", pod=~"$pod"}')
    b.row("Indicateurs clés")
    b.add(stat("Conteneurs en marche", [target(f'count(container_last_seen{{{C}}} > time() - 60)', "en marche")],
               desc="Conteneurs du namespace (filtre Service) vus par cAdvisor dans la dernière minute.", color="none"), 4, 4)
    b.add(stat("CPU utilisé", [target(f'sum(rate(container_cpu_usage_seconds_total{{{C}}}[5m]))', "cœurs")], "cores",
               desc="Cœurs consommés par les conteneurs sélectionnés (moyenne sur 5 min).", color="none"), 4, 4)
    b.add(stat("Mémoire utilisée", [target(f'sum(container_memory_working_set_bytes{{{C}}})', "mémoire")], "bytes",
               desc="Mémoire de travail des conteneurs sélectionnés.", color="none"), 4, 4)
    b.add(stat("Proches de la limite mémoire", [target(f'count(({mem_ratio}) > 0.8) or vector(0)', "> 80 %")],
               desc="Conteneurs au-delà de 80 % de leur limite mémoire : risque d'arrêt (OOM).",
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 4, 4)
    b.add(stat("Démarrés depuis 1 h", [target(f'count((time() - max by (pod) (container_start_time_seconds{{{C}}})) < 3600) or vector(0)', "récents")],
               desc="Mise à jour, arrêt inattendu ou redémarrage dans l'heure (Swarm remplace une tâche arrêtée).",
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 4, 4)
    b.add(stat("Mémoire épuisée (24 h)", [target(f'sum(increase(container_oom_events_total{{{C}}}[24h])) or vector(0)', "OOM")],
               desc="Arrêts pour mémoire épuisée sur 24 h : augmenter la limite du service ou réduire la charge.",
               steps=ZERO_OK), 4, 4)
    b.row("Plus gros consommateurs")
    b.add(bars("CPU par service (maintenant)", f'topk(10, sum by (pod) (rate(container_cpu_usage_seconds_total{{{C}}}[5m])))', "pod",
               desc="Dix services les plus consommateurs de CPU (cœurs, moyenne sur 5 min).", unit="cores"), 8, 8)
    b.add(bars("Mémoire par service (maintenant)", f'topk(10, sum by (pod) (container_memory_working_set_bytes{{{C}}}))', "pod",
               desc="Dix services occupant le plus de mémoire.", unit="bytes"), 8, 8)
    b.add(bars("Mémoire / limite (maintenant)", f'topk(10, {mem_ratio})', "pod",
               desc="Part de la limite mémoire utilisée ; au-delà de 90 % (alerte MamContainerMemorySaturated), le service "
                    "risque l'arrêt.", unit="percentunit"), 8, 8)
    b.row("CPU")
    b.add(ts("CPU par service", [target(f'sum by (pod) (rate(container_cpu_usage_seconds_total{{{C}}}[5m]))', "{{pod}}")], "cores",
             desc="Tendance de la consommation CPU, par service."), 12, 8)
    b.add(ts("CPU / limite", [target(cpu_ratio, "{{pod}}")], "percentunit",
             desc="Part de la limite CPU utilisée ; orange 80 %, rouge 90 % (alerte MamContainerCpuSaturated).",
             thresholds=[{"color": "transparent", "value": None}, {"color": "orange", "value": 0.8}, {"color": "red", "value": 0.9}]), 12, 8)
    b.add(ts("Bridage CPU (throttling)", [target(f'sum by (pod) (rate(container_cpu_cfs_throttled_periods_total{{{C}}}[5m])) / '
                                                 f'clamp_min(sum by (pod) (rate(container_cpu_cfs_periods_total{{{C}}}[5m])), 1e-9)', "{{pod}}")],
             "percentunit", desc="Part des périodes où le conteneur a atteint sa limite CPU : traitements ralentis."), 24, 7)
    b.row("Mémoire")
    b.add(ts("Mémoire (working set) par service", [target(f'sum by (pod) (container_memory_working_set_bytes{{{C}}})', "{{pod}}")], "bytes",
             desc="Tendance de la mémoire de travail, par service."), 12, 8)
    b.add(ts("Mémoire / limite", [target(mem_ratio, "{{pod}}")], "percentunit",
             desc="Part de la limite mémoire utilisée ; orange 80 %, rouge 90 % (alerte MamContainerMemorySaturated).",
             thresholds=[{"color": "transparent", "value": None}, {"color": "orange", "value": 0.8}, {"color": "red", "value": 0.9}]), 12, 8)
    b.add(table("Limites des conteneurs", [
        target(f'max by (pod) ({limit("cpu")})'.replace('pod!=""}', 'pod!="", pod=~"$pod"}'), "", "A", True),
        target(f'max by (pod) ({limit("memory")})'.replace('pod!=""}', 'pod!="", pod=~"$pod"}'), "", "B", True)],
        desc="Limites des services (deploy.resources.limits en Swarm, cpus / mem_limit en Compose) lues par cAdvisor ; un service sans limite n'apparaît pas.",
        rename={"Value #A": "CPU limite", "Value #B": "Mémoire limite", "pod": "Service"},
        units={"CPU limite": "cores", "Mémoire limite": "bytes"}), 24, 8)
    b.row("Réseau et stockage")
    b.add(ts("Réseau reçu par service", [target(f'sum by (pod) (rate(container_network_receive_bytes_total{{{NS}, pod=~"$pod"}}[5m]))', "{{pod}}")], "Bps",
             desc="Débit réseau entrant, par service."), 12, 7)
    b.add(ts("Réseau émis par service", [target(f'sum by (pod) (rate(container_network_transmit_bytes_total{{{NS}, pod=~"$pod"}}[5m]))', "{{pod}}")], "Bps",
             desc="Débit réseau sortant, par service."), 12, 7)
    b.add(ts("Écritures disque par service", [target(f'sum by (pod) (rate(container_fs_writes_bytes_total{{{C}}}[5m]))', "{{pod}}")], "Bps",
             desc="Débit d'écriture disque des conteneurs (hors volumes réseau)."), 24, 7)
    b.row("Démarrages et mémoire épuisée")
    b.add(table("Conteneurs démarrés depuis moins de 24 h", [target(
        f'(time() - max by (pod) (container_start_time_seconds{{{C}}})) < 86400', "", "A", True)],
        rename={"pod": "Service", "Value": "Démarré il y a"}, units={"Démarré il y a": "s"},
        desc="Mise à jour, arrêt inattendu ou redémarrage (Swarm remplace une tâche arrêtée par un nouveau conteneur)."), 12, 7)
    b.add(ts("Mémoire épuisée (OOM, sur 1 h)", [target(f'sum by (pod) (increase(container_oom_events_total{{{C}}}[1h]))', "{{pod}}")],
             "none", desc="Événements OOM : le conteneur a atteint sa limite mémoire et a été arrêté ; augmenter la limite ou réduire la charge.",
             zero=True), 12, 7)
    b.row("Nœuds")
    b.add(stat("Nœuds", [target('count(count by (nodename) (node_uname_info))', "nœuds")], desc="Nœuds supervisés (node-exporter).", color="none"), 4, 6)
    b.add(stat("Charge (1 min / cœur)", [target('max(node_load1 / on (instance) count by (instance) (node_cpu_seconds_total{mode="idle"}))', "charge")],
               "percentunit", desc="Charge moyenne sur 1 minute rapportée au nombre de cœurs du nœud le plus chargé ; au-delà de 100 %, des "
               "processus attendent le CPU.", steps=[{"color": "green", "value": None}, {"color": "orange", "value": 0.8}, {"color": "red", "value": 1.2}]), 4, 6)
    b.add(ts("CPU des nœuds", [target(by_node('1 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m]))'), "{{nodename}}")], "percentunit",
             desc="Part du CPU utilisée par nœud ; orange 85 %, rouge 95 %.", thresholds=HIGH_USAGE), 8, 6)
    b.add(ts("Mémoire disponible des nœuds", [target(by_node('node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes'), "{{nodename}}")], "percentunit",
             desc="Part de la mémoire disponible ; orange sous 20 %, rouge sous 10 %.", thresholds=LOW_FREE), 8, 6)
    b.add(ts("Disque libre des nœuds", [target(by_node('min by (instance) (node_filesystem_avail_bytes{fstype!~"tmpfs|overlay|squashfs", mountpoint="/"} / '
                                               'node_filesystem_size_bytes{fstype!~"tmpfs|overlay|squashfs", mountpoint="/"})'), "{{nodename}}")],
             "percentunit", desc="Part du disque racine libre ; orange sous 20 %, rouge sous 10 % (alerte MamHostDiskFilling). Elasticsearch "
             "passe en lecture seule à 95 % d'occupation.", thresholds=LOW_FREE), 12, 7)
    b.add(ts("Disque : prévision à 24 h", [target(by_node('min by (instance) (predict_linear(node_filesystem_avail_bytes{fstype!~"tmpfs|overlay|squashfs", mountpoint="/"}[6h], 86400))'), "{{nodename}}")],
             "bytes", desc="Espace libre prévu dans 24 h d'après la tendance des 6 dernières heures ; sous 0, le disque sera plein.",
             min0=False, thresholds=[{"color": "red", "value": None}, {"color": "transparent", "value": 0}]), 12, 7)
    b.row("Carte graphique")
    gpu = lambda name: f"max by (node, gpu, model) (mam_gpu_{name}{{{NS}}})"          # noqa: E731
    none = " Vide sur un nœud sans carte NVIDIA."
    b.add(ts("Utilisation de la carte", [target(gpu("utilization_ratio"), "{{node}} · {{model}}")], "percentunit",
             desc="Part du temps où la carte calcule (filtres, OpenCL, transcription), mesurée toutes les 15 s. L'encodage et le "
                  "décodage vidéo utilisent des circuits à part : voir le panneau suivant." + none), 12, 7)
    b.add(ts("Encodeur et décodeur vidéo", [target(gpu("encoder_ratio"), "encodeur · {{node}}", "A"), target(gpu("decoder_ratio"), "décodeur · {{node}}", "B")],
             "percentunit", desc="Usage des circuits NVENC et NVDEC. Un encodeur proche de 100 % en continu : la carte limite les proxys, "
             "plus de places GPU n'y changera rien." + none), 12, 7)
    b.add(ts("Mémoire de la carte", [target(gpu("memory_used_bytes"), "utilisée · {{node}}", "A"), target(gpu("memory_total_bytes"), "totale · {{node}}", "B")],
             "bytes", desc="Mémoire utilisée et mémoire de la carte. Presque pleine : une transcription ou un encodage peut échouer ; "
             "réduire FFMPEG_MAX_GPU_CONTAINERS." + none), 12, 7)
    b.add(ts("Température de la carte", [target(gpu("temperature_celsius"), "{{node}} · {{model}}")], "celsius",
             desc="Température de la carte ; elle ralentit d'elle-même quand elle chauffe trop." + none), 12, 7)
    return b.build()


def catalog() -> dict:
    """Indicateurs métier de la médiathèque (mam_catalog_*, calculés depuis PostgreSQL par l'API, toutes les 5 min)."""
    b = Board("mam-catalog", "Theia — Médiathèque",
              "Contenu de la médiathèque : nombre de médias et évolution, codecs, formats, statuts, résolutions, durées "
              "et volumes. Données issues de la base (recalculées toutes les 5 minutes).")
    b.variables.append(prom_var("kind", "Type de média", f'label_values(mam_catalog_assets_by_codec{{{NS}}}, kind)'))
    A = f'mam_catalog_assets{{{NS}}}'
    b.row("Vue d'ensemble")
    b.add(stat("Médias", [target(f'sum(max by (kind, status) ({A}))', "médias")], desc="Nombre total de médias dans la médiathèque.", color="none"), 4, 4)
    b.add(stat("Indexés", [target(f'sum(max by (kind) ({A[:-1]}, status="indexed"}})) or vector(0)', "indexés")],
               desc="Médias indexés (métadonnées lues, consultables).", color="none"), 4, 4)
    b.add(stat("En attente ou en cours", [target(f'sum(max by (kind, status) ({A[:-1]}, status=~"pending|processing"}})) or vector(0)', "à indexer")],
               desc="Médias pas encore indexés.", steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 4, 4)
    b.add(stat("En échec", [target(f'sum(max by (kind) ({A[:-1]}, status="failed"}})) or vector(0)', "en échec")],
               desc="Médias dont l'indexation a échoué (fichier illisible ou non pris en charge) ; à relancer depuis la page Jobs.",
               steps=ZERO_OK, links=[{"title": "Page Jobs de Theia", "url": "/ui/#/jobs?status=failed", "targetBlank": True}]), 4, 4)
    b.add(stat("Volume des originaux", [target(f'sum(max by (kind) (mam_catalog_size_bytes{{{NS}}}))', "volume")], "bytes",
               desc="Taille cumulée des fichiers originaux (hors dérivés : vignettes, proxys, pivots).", color="none"), 4, 4)
    b.add(stat("Durée cumulée", [target(f'sum(max by (kind) (mam_catalog_duration_seconds{{{NS}}}))', "durée")], "dtdurations",
               desc="Durée totale des médias vidéo et audio.", color="none"), 4, 4)
    b.row("Évolution")
    b.add(ts("Nombre de médias", [target(f'sum(max by (status) (mam_assets{{{NS}}}))', "total", "A"),
                                  target(f'max by (status) (mam_assets{{{NS}}})', "{{status}}", "B")], "short",
             desc="Nombre de médias au fil du temps (historique conservé par Prometheus : PROMETHEUS_RETENTION, 15 j par défaut), "
                  "total et par statut.", legend_calcs=("lastNotNull", "max")), 14, 8)
    b.add(bars("Médias créés par jour (30 j)", f'max by (day) (mam_catalog_assets_created_daily{{{NS}}})', "day",
               desc="Médias ajoutés chaque jour (UTC) sur les 30 derniers jours, d'après la base ; un média supprimé depuis "
                    "n'est plus compté.", ordered=False) | {"transformations": [
                   {"id": "sortBy", "options": {"sort": [{"field": "day"}]}},
                   {"id": "organize", "options": {"includeByName": {"day": True, "Value": True}, "renameByName": {"Value": "Médias"}}}]},
          10, 8)
    b.row("Codecs (filtre Type de média)")
    C = f'max by (codec) (mam_catalog_assets_by_codec{{{NS}, kind=~"$kind"}})'
    b.add(pie("Répartition par codec", C, "{{codec}}",
              "Codec de la piste principale : vidéo pour un média vidéo ou image, audio pour un média audio. Nombre et "
              "pourcentage dans la légende."), 12, 9)
    b.add(share_table("Codecs : nombre et part", C, "codec", "Codec",
                      "Médias par codec et part du total (filtre Type de média) ; 15 codecs au plus par type, le reste dans « autre »."), 12, 9)
    b.row("Formats, types et statuts")
    b.add(pie("Répartition par format", f'max by (format) (mam_catalog_assets_by_format{{{NS}}})', "{{format}}",
              "Format de conteneur du fichier original (MP4 / MOV, MXF, MPEG-TS…) ; « inconnu » : média pas encore indexé ou illisible."), 8, 8)
    b.add(pie("Répartition par type", f'sum by (kind) (max by (kind, status) ({A}))', "{{kind}}",
              "Type détecté à l'indexation (video, audio, image ; unknown : illisible ; inconnu : pas encore indexé)."), 8, 8)
    b.add(pie("Répartition par statut", f'sum by (status) (max by (kind, status) ({A}))', "{{status}}",
              "Statut de traitement : pending (en attente), processing (en cours), indexed (indexé), failed (échec)."), 8, 8)
    b.add(share_table("Formats : nombre et part", f'max by (format) (mam_catalog_assets_by_format{{{NS}}})', "format", "Format",
                      "Médias par format de conteneur et part du total ; 12 formats au plus, le reste dans « autre »."), 24, 7)
    b.row("Résolutions et durées")
    R = f'max by (resolution, rank) (mam_catalog_assets_by_resolution{{{NS}}})'
    D = f'max by (range, rank) (mam_catalog_assets_by_duration{{{NS}}})'
    b.add(bars("Résolution des vidéos", R, "resolution", "Médias vidéo par classe de hauteur d'image (SD ≤ 576 lignes, HD 720, "
               "Full HD 1080, QHD 1440, UHD 2160) ; « inconnue » : hauteur non lue.", ordered=True), 12, 8)
    b.add(bars("Durée des médias", D, "range", "Médias vidéo et audio par tranche de durée ; « inconnue » : durée non lue.", ordered=True), 12, 8)
    b.add(share_table("Résolutions : nombre et part", R, "resolution", "Résolution", "Médias vidéo par classe de résolution et part du total.",
                      ordered=True), 12, 7)
    b.add(share_table("Durées : nombre et part", D, "range", "Durée", "Médias vidéo et audio par tranche de durée et part du total.",
                      ordered=True), 12, 7)
    b.row("Volumes et fraîcheur")
    b.add(pie("Volume par type", f'max by (kind) (mam_catalog_size_bytes{{{NS}}})', "{{kind}}", "Taille des originaux par type de média.")
          | {"fieldConfig": {"defaults": {"unit": "bytes", "color": {"mode": "palette-classic"}}, "overrides": []}}, 8, 7)
    b.add(ts("Volume des originaux", [target(f'sum(max by (kind) (mam_catalog_size_bytes{{{NS}}}))', "volume")], "bytes",
             desc="Évolution de la taille cumulée des originaux.", legend_calcs=("lastNotNull",)), 10, 7)
    b.add(stat("Indicateurs calculés il y a", [target(f'time() - max(mam_catalog_computed_timestamp_seconds{{{NS}}})', "âge")], "s",
               desc="Âge du dernier calcul (toutes les 5 min, METRICS_CATALOG_TTL) ; au-delà de 15 min, l'API ou PostgreSQL ne répond "
                    "pas (alerte MamCatalogStale).",
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 600}, {"color": "red", "value": 900}]), 6, 7)
    return b.build()


def api() -> dict:
    b = Board("mam-api", "Theia — API", "Requêtes, erreurs et latences de l'API, par route (modèle de chemin).")
    R = f"mam_http_requests_total{{{NS}}}"
    b.row("Volume")
    b.add(ts("Requêtes par seconde, par route", [target(f'topk(10, sum by (route) (rate({R}[5m])))', "{{route}}")], "reqps"), 12, 8)
    b.add(ts("Requêtes par code", [target(f'sum by (status) (rate({R}[5m]))', "{{status}}")], "reqps", stack=True), 12, 8)
    b.add(ts("Requêtes en cours", [target(f'sum(mam_http_requests_in_flight{{{NS}}})', "en cours")], "short"), 8, 6)
    b.add(ts("Refus d'accès et introuvables", [target(f'sum by (status) (rate(mam_http_requests_total{{{NS}, status=~"401|403|404|429"}}[5m]))', "{{status}}")],
             "reqps", desc="401 session expirée, 403 droits insuffisants, 404 introuvable ou sans droit, 429 limitation.", zero=True), 8, 6)
    b.add(ts("Erreurs 5xx par route", [target(f'sum by (route) (rate(mam_http_requests_total{{{NS}, status=~"5.."}}[5m]))', "{{route}}")],
             "reqps", zero=True, links=[{"title": "Erreurs de l'API (Grafana)", "url": explore_logs('{service="api", level=~"error|critical"}')}]), 8, 6)
    b.row("Latence")
    H = f"mam_http_request_duration_seconds_bucket{{{NS}}}"
    b.add(ts("Latence globale", [target(f'histogram_quantile({q}, sum by (le) (rate({H}[5m])))', f"p{int(q*100)}", chr(65 + i))
                                  for i, q in enumerate((0.5, 0.95, 0.99))], "s", thresholds=LATENCY), 12, 8)
    b.add(ts("Latence p95 par route", [target(f'topk(10, histogram_quantile(0.95, sum by (le, route) (rate({H}[5m]))))', "{{route}}")], "s",
             thresholds=LATENCY), 12, 8)
    b.add(table("Routes les plus lentes (p95 sur 1 h)", [
        target(f'topk(15, histogram_quantile(0.95, sum by (le, method, route) (rate({H}[1h]))))', "", "A", True),
        target(f'sum by (method, route) (increase(mam_http_requests_total{{{NS}}}[1h]))', "", "B", True)],
        rename={"Value #A": "p95", "Value #B": "Requêtes (1 h)", "method": "Méthode", "route": "Route"}, units={"p95": "s"}), 24, 9)
    b.add(logs_panel("Logs de l'API (avertissements et erreurs)", problems("api")), 24, 8)
    return b.build()


def queues() -> dict:
    b = Board("mam-queues", "Theia — Files de tâches et workers",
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
             "ops", desc="done : réussie ; retry : remise en file ; abandoned : abandon après toutes les tentatives.", zero=True), 12, 8)
    b.add(ts("Tâches par type", [target(f'sum by (queue, type) (rate(mam_tasks_total{{{NS}, outcome="done"}}[5m]))', "{{queue}}/{{type}}")], "ops",
             zero=True), 12, 8)
    b.row("Workers")
    b.add(ts("Durée des tâches (p95)", [target(f'histogram_quantile(0.95, sum by (le, queue, type) (rate(mam_task_duration_seconds_bucket{{{NS}}}[15m])))',
                                               "{{queue}}/{{type}}")], "s"), 12, 8)
    b.add(ts("Tâches en cours par pod", [target(f'sum by (pod, queue) (mam_tasks_in_progress{{{NS}}})', "{{pod}} {{queue}}")], "short",
             links=service_links()), 12, 8)
    b.add(stat("Conteneurs des workers", [target(f'count by (pod) (container_start_time_seconds{{{NS}, pod=~"indexer|transcoder|transcoder-extra|search-sync|ingest"}})',
                                                "{{pod}}")], steps=RED_GREEN, color="value"), 24, 4)
    workflow_rows(b)
    return b.build()


def workflow_rows(b: "Board") -> None:
    """Moteur de workflows : jobs, étapes par brique, retard, échecs. Les travaux média sur le worker : tableau mam-video."""
    b.row("Workflows")
    b.add(stat("Jobs de workflow en cours", [target(f'max(mam_workflow_runs{{{NS}, status=~"pending|running"}})', "jobs")], color="value",
               desc="Jobs démarrés et pas encore terminés (en attente, en action ou en pause)."), 8, 4)
    b.add(stat("Jobs en échec (à relancer)", [target(f'max(mam_workflow_runs{{{NS}, status="failed"}})', "jobs")], color="value",
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}],
               desc="Jobs en échec gardés jusqu'à la purge (Paramètres → Suppression des jobs) : « Relancer » sur la page Workflows."), 8, 4)
    b.add(stat("Retard du moteur", [target(f'max(mam_workflow_oldest_ready_seconds{{{NS}}})', "retard")], "s", color="value",
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 30}, {"color": "red", "value": 120}],
               desc="Âge de la plus ancienne étape prête à exécuter : monte si le moteur est saturé (WORKFLOW_CONCURRENCY) ou arrêté."), 8, 4)
    b.add(ts("Étapes actives par brique", [target(f'sum by (brick) (max by (brick, state) (mam_workflow_steps_active{{{NS}}}))', "{{brick}}")],
             "short", stack=True, desc="Jobs présents sur chaque brique (en attente, en action, en pause)."), 12, 8)
    b.add(ts("Étapes par état", [target(f'sum by (state) (max by (brick, state) (mam_workflow_steps_active{{{NS}}}))', "{{state}}")],
             "short", desc="ready : prête ; running : en action (travail média…) ; on_hold : en pause ; joining : jonction."), 12, 8)
    b.add(ts("Étapes exécutées par issue", [target(f'sum by (outcome) (rate(mam_workflow_steps_total{{{NS}}}[5m]))', "{{outcome}}")], "ops",
             desc="succeeded : réussie ; postponed : en attente (délai, travail média, validation) ; retry : nouvel essai ; failed : échec.",
             zero=True), 12, 8)
    b.add(ts("Jobs terminés", [target(f'sum by (outcome) (rate(mam_workflow_runs_finished_total{{{NS}}}[15m])) * 900', "{{outcome}}")],
             "short", desc="Par quart d'heure.", zero=True), 12, 8)
    b.add(ts("Durée des briques (p95)", [target(f'histogram_quantile(0.95, sum by (le, brick) (rate(mam_workflow_step_duration_seconds_bucket{{{NS}}}[15m])))',
                                               "{{brick}}")], "s", desc="Temps d'exécution d'une brique par le moteur, hors attentes.",
             links=[{"title": "Traitements des workflows sur le worker", "url": "/d/mam-video"}]), 24, 8)


def video() -> dict:
    b = Board("mam-video", "Theia — FFmpeg, proxys H.264, vignettes et workflows",
              "Jobs FFmpeg par type de dérivé (vignette JPEG, proxy H.264/MP4, format pivot, proxy en direct HLS H.264), "
              "travaux média des workflows sur le worker (transcodage, transcription, analyse, rewrap, incrustation, PSE…), "
              "issues, durées, dérivés par statut et retards.")
    b.row("Jobs FFmpeg")
    b.add(ts("Jobs FFmpeg par type et issue", [target(f'sum by (kind, outcome) (rate(mam_ffmpeg_jobs_total{{{NS}}}[5m]))', "{{kind}} {{outcome}}")],
             "ops", stack=True, zero=True), 12, 8)
    b.add(ts("Taux de réussite (1 h)", [target(pct(f'sum by (kind) (increase(mam_ffmpeg_jobs_total{{{NS}, outcome="success"}}[1h]))',
                                                   f'sum by (kind) (increase(mam_ffmpeg_jobs_total{{{NS}}}[1h]))'), "{{kind}}")],
             "percentunit", min0=True), 12, 8)
    b.add(ts("Durée des jobs (p50 / p95)", [
        target(f'histogram_quantile(0.5, sum by (le, kind) (rate(mam_ffmpeg_job_duration_seconds_bucket{{{NS}}}[30m])))', "p50 {{kind}}", "A"),
        target(f'histogram_quantile(0.95, sum by (le, kind) (rate(mam_ffmpeg_job_duration_seconds_bucket{{{NS}}}[30m])))', "p95 {{kind}}", "B")], "s"), 12, 8)
    b.add(ts("Jobs en cours", [target(f'sum by (kind) (mam_ffmpeg_jobs_running{{{NS}}})', "{{kind}}")], "short", stack=True,
             links=service_links()), 12, 8)
    b.add(ts("Conteneurs FFmpeg et places", [
        target(f'count(container_start_time_seconds{{{NS}, pod="ffmpeg-job"}}) or vector(0)', "conteneurs en marche", "A"),
        target(f'max(mam_ffmpeg_slots_active{{{NS}}})', "places réservées", "B")], "short",
        desc="Proxys, vignettes et workflows confondus : conteneurs jetables vus par cAdvisor, et places réservées par les workers "
             "(y compris les fils en attente de tâche). Limites : FFMPEG_MAX_CONTAINERS et FFMPEG_MAX_GPU_CONTAINERS."), 24, 6)
    b.row("Travaux média des workflows (worker)")
    done = "mam_workflow_media_finished_total"
    b.add(stat("Traitements en attente", [target(f'max(mam_workflow_media_jobs{{{NS}, kind="all", status="pending"}})', "en attente")],
               color="value", desc="Travaux confiés au worker par les briques de workflow et qui attendent une place."), 6, 4)
    b.add(stat("Traitements en cours", [target(f'sum(mam_workflow_media_running{{{NS}}})', "en cours")], color="value",
               desc="Travaux de workflow en exécution sur le worker."), 6, 4)
    b.add(stat("Traitements réussis (24 h)", [target(pct(f'sum(increase({done}{{{NS}, outcome="done"}}[24h]))',
                                                         f'sum(increase({done}{{{NS}, outcome=~"done|failed"}}[24h]))'), "réussis")],
               "percentunit", color="value", desc="Part des travaux terminés sans échec (annulés et nouveaux essais non comptés)."), 6, 4)
    b.add(stat("Traitements en échec (24 h)", [target(f'round(sum(increase({done}{{{NS}, outcome="failed"}}[24h])))', "échecs")],
               color="value", steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}],
               desc="Raison de chaque échec : page Workflows, détail du job.",
               links=[{"title": "Page Workflows de Theia", "url": "/ui/#/workflows"}]), 6, 4)
    b.add(ts("Travaux de workflow par type et issue",
             [target(f'(sum by (kind, outcome) (increase({done}{{{NS}}}[15m]))) and '
                     f'(sum by (kind, outcome) (increase({done}{{{NS}}}[24h])) > 0)', "{{kind}} {{outcome}}")],
             "short", stack=True, zero=True,
             desc="Par quart d'heure ; types vus sur 24 h. Issues : done (réussi), failed (échec), retry (nouvel essai), cancelled "
                  "(job annulé). Types : ceux du tableau « Bilan par type »."), 12, 8)
    b.add(ts("Durée des travaux de workflow (p50 / p95)", [
        target(f'histogram_quantile(0.5, sum by (le, kind) (rate(mam_workflow_media_duration_seconds_bucket{{{NS}}}[1h])))', "p50 {{kind}}", "A"),
        target(f'histogram_quantile(0.95, sum by (le, kind) (rate(mam_workflow_media_duration_seconds_bucket{{{NS}}}[1h])))', "p95 {{kind}}", "B")],
        "s", desc="Sur une heure glissante, attente d'une place FFmpeg comprise."), 12, 8)
    spent = "mam_workflow_media_time_seconds_total"
    b.add(table("Où passe le temps des briques (24 h)", [
        target(f'sum by (kind) (increase({spent}{{{NS}, phase="{p}"}}[24h])) and on (kind) (sum by (kind) (increase({spent}{{{NS}}}[24h])) > 1)', "", ref, True)
        for ref, p in (("A", "ffmpeg"), ("B", "wait"), ("C", "other"))],
        rename={"kind": "Type", "Value #A": "Travail", "Value #B": "Attente", "Value #C": "Copies et préparation"},
        units={k: "s" for k in ("Value #A", "Value #B", "Value #C", "Travail", "Attente", "Copies et préparation")},
        desc="Temps cumulé par type. Travail : le conteneur FFmpeg tourne ; c'est là qu'accélérer une brique est utile (il dure plus "
             "longtemps quand le processeur est partagé). Attente : aucune place libre ; il faut plus de cœurs ou un autre worker. "
             "Copies : lecture de la source et enregistrement du résultat."), 12, 9)
    b.add(ts("Attente et travail des briques", [target(f'sum by (phase) (rate({spent}{{{NS}}}[15m]))', "{{phase}}")], "short", stack=True, zero=True,
             desc="Nombre moyen de travaux dans chaque état : wait (attendent une place), ffmpeg (au travail), other (copies et "
                  "préparation)."), 12, 9)
    b.add(ts("Travaux de workflow en cours", [target(f'sum by (kind) (mam_workflow_media_running{{{NS}}}) > 0', "{{kind}}")], "short",
             stack=True, zero=True, desc="En exécution sur le worker, par type."), 12, 7)
    b.add(ts("Travaux de workflow en attente",
             [target(f'max by (kind) (mam_workflow_media_jobs{{{NS}, kind!="all", status="pending"}})', "{{kind}}")], "short",
             stack=True, zero=True, desc="En attente d'une place sur le worker (WORKFLOW_MEDIA_CONCURRENCY), par type."), 12, 7)
    dur = "mam_workflow_media_duration_seconds"
    seen = f'and on (kind) (sum by (kind) (increase({done}{{{NS}}}[24h])) > 0)'
    b.add(table("Bilan par type (24 h)", [
        target(f'round(sum by (kind) (increase({done}{{{NS}, outcome="{o}"}}[24h]))) {seen}', "", ref, True)
        for ref, o in (("A", "done"), ("B", "failed"), ("C", "cancelled"))] + [
        target(f'sum by (kind) (increase({dur}_sum{{{NS}}}[24h])) / (sum by (kind) (increase({dur}_count{{{NS}}}[24h])) > 0)', "", "D", True)],
        rename={"kind": "Type", "Value #A": "Réussis", "Value #B": "Échecs", "Value #C": "Annulés", "Value #D": "Durée moyenne"},
        units={"Value #D": "s", "Durée moyenne": "s"},
        desc="transcode, convert, upscale, downscale, rewrap, timecode, overlay (incrustation), slate, audiomap, pse, loudness (sonie), "
             "analyze, qc, conform, scenes, ocr, transcribe (Whisper), subtitles, script, checksum, sidecar, copy, deposit, deliver, "
             "archive, restore, unarchive, stat (attente d'un fichier), purge."), 24, 9)
    b.row("Dérivés (proxy H.264, vignettes, pivot)")
    b.add(ts("Dérivés par statut", [target(f'max by (kind, status) (mam_derivatives{{{NS}}})', "{{kind}} {{status}}")], "short"), 12, 8)
    b.add(ts("Plus ancien dérivé en attente", [target(f'max by (kind) (mam_derivative_oldest_pending_seconds{{{NS}}})', "{{kind}}")], "s",
             thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 3600}]), 12, 8)
    b.add(ts("Volume produit", [target(f'sum by (kind) (rate(mam_derivative_output_bytes_total{{{NS}}}[15m]))', "{{kind}}")], "Bps", zero=True), 12, 7)
    b.add(stat("Dérivés en échec", [target(f'max by (kind) (mam_derivatives{{{NS}, status="failed"}})', "{{kind}}")],
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}],
               links=[{"title": "Page Jobs de Theia (relance)", "url": "/ui/#/jobs?status=failed"}]), 12, 7)
    b.row("Proxy en direct (ingest)")
    b.add(ts("Segments HLS publiés", [target(f'sum(rate(mam_live_segments_published_total{{{NS}}}[5m])) * 60 or vector(0)', "segments / min")], "short"), 12, 6)
    b.add(ts("Proxys en direct par état", [target(f'max by (status) (mam_live_proxies{{{NS}}})', "{{status}}")], "short"), 12, 6)
    b.add(logs_panel("Logs du transcodage", problems("transcoder|ffmpeg-launcher|ffmpeg-job|workflow|script-proxy")), 24, 8)
    return b.build()


def indexing() -> dict:
    b = Board("mam-indexing", "Theia — Indexation, recherche et stockages",
              "Indexation ffprobe, synchronisation Elasticsearch, scans des stockages SMB/NFS (indexation en place).")
    b.row("Indexation")
    b.add(ts("Médias par statut", [target(f'max by (status) (mam_assets{{{NS}}})', "{{status}}")], "short"), 8, 7)
    b.add(ts("Plus ancien média non indexé", [target(f'max(mam_asset_oldest_unindexed_seconds{{{NS}}})', "attente")], "s",
             thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 1800}]), 8, 7)
    b.add(ts("Indexations par issue", [target(f'sum by (outcome) (rate(mam_tasks_total{{{NS}, queue="index"}}[5m]))', "{{outcome}}")], "ops", zero=True,
             links=[{"title": "Logs de l'indexer (Grafana)", "url": explore_logs('{service="indexer"}')}]), 8, 7)
    b.add(ts("Durée ffprobe (p50 / p95)", [
        target(f'histogram_quantile(0.5, sum by (le) (rate(mam_ffprobe_duration_seconds_bucket{{{NS}}}[15m])))', "p50", "A"),
        target(f'histogram_quantile(0.95, sum by (le) (rate(mam_ffprobe_duration_seconds_bucket{{{NS}}}[15m])))', "p95", "B")], "s"), 12, 7)
    b.add(ts("Durée d'indexation (p95)", [target(f'histogram_quantile(0.95, sum by (le) (rate(mam_task_duration_seconds_bucket{{{NS}, queue="index"}}[15m])))', "p95")],
             "s", desc="Téléchargement du fichier, ffprobe et enregistrement."), 12, 7)
    b.row("Recherche (Elasticsearch)")
    b.add(ts("Changements à synchroniser", [target(f'max(mam_search_outbox_pending{{{NS}}})', "en attente")], "short"), 8, 7)
    b.add(ts("Plus ancien changement non synchronisé", [target(f'max(mam_search_outbox_oldest_seconds{{{NS}}})', "retard")], "s"), 8, 7)
    b.add(ts("Synchronisations par issue", [target(f'sum by (outcome) (rate(mam_tasks_total{{{NS}, queue="search"}}[5m]))', "{{outcome}}")], "ops",
             zero=True), 8, 7)
    b.row("Stockages SMB/NFS (exploration et indexation en place)")
    b.add(stat("Stockages par état", [target(f'max by (state) (mam_storages{{{NS}}})', "{{state}}")], color="value",
               desc="mounted : monté ; error : montage impossible ; unmounted : désactivé ou en attente."), 8, 5)
    b.add(stat("Médias absents de leur stockage", [target(f'max(mam_assets_missing_from_storage{{{NS}}})', "absents")],
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 8, 5)
    b.add(stat("Scans en attente / en cours", [target(f'max by (status) (mam_storage_scans{{{NS}}})', "{{status}}")], color="value"), 8, 5)
    b.add(ts("Scans par issue", [target(f'sum by (outcome) (increase(mam_storage_scans_total{{{NS}}}[1h]))', "{{outcome}}")], "short", zero=True), 8, 7)
    b.add(ts("Fichiers vus par les scans", [target(f'sum by (result) (increase(mam_storage_scan_files_total{{{NS}}}[1h]))', "{{result}}")], "short",
             desc="seen : examinés ; added / updated / missing / restored ; pending : copie en cours (en attente de stabilité) ; "
                  "skipped : cachés, illisibles, chemin trop long.", zero=True), 8, 7)
    b.add(ts("Ancienneté du dernier scan", [target(f'max by (storage) (mam_storage_last_scan_age_seconds{{{NS}}})', "{{storage}}")], "s"), 8, 7)
    b.add(ts("Durée des scans (p95)", [target(f'histogram_quantile(0.95, sum by (le) (rate(mam_storage_scan_duration_seconds_bucket{{{NS}}}[1h])))', "p95")], "s"), 24, 6)
    b.add(logs_panel("Logs de l'indexation et des stockages", problems("indexer|search-sync|storage-mounter")), 24, 8)
    return b.build()


def ingest() -> dict:
    b = Board("mam-ingest", "Theia — Ingest", "Enregistrements des flux SRT, RTMP et MXL, proxys en direct, flux MXL du serveur, "
              "service d'enregistrement.")
    b.text("**Service d'ingest** : une instance sur le nœud média ; les panneaux du service (réceptions en cours, octets "
           "reçus, finalisations) se remplissent à chaque réception, ceux issus de la base (enregistrements, proxys en direct) "
           "reflètent l'historique. **MXL** : flux en mémoire partagée de ce serveur, mesurés toutes les 5 s par le service "
           "d'ingest (section vide si MXL n'est pas activé). Les stockages SMB/NFS surveillés sont dans « Indexation ».", h=3)
    b.row("Enregistrements (base de données)")
    b.add(ts("Enregistrements par statut", [target(f'max by (status) (mam_ingest_recordings{{{NS}}})', "{{status}}")], "short"), 12, 7)
    b.add(ts("Proxys en direct par état", [target(f'max by (status) (mam_live_proxies{{{NS}}})', "{{status}}")], "short"), 12, 7)
    b.row("Service d'enregistrement")
    b.add(stat("Battement de cœur du service", [target(f'max(mam_ingest_heartbeat_age_seconds{{{NS}}})', "âge")], unit="s",
               steps=[{"color": "green", "value": None}, {"color": "red", "value": 60}], color="value",
               desc="Âge du dernier battement de cœur (Redis) : au-delà de 60 s, le service ne reçoit plus."), 6, 5)
    b.add(stat("Réceptions en cours", [target(f'sum(mam_ingest_receiving{{{NS}}})', "en cours")], color="value"), 6, 5)
    b.add(ts("Débit reçu", [target(f'sum by (protocol) (rate(mam_ingest_received_bytes_total{{{NS}}}[5m])) * 8', "{{protocol}}")], "bps",
             desc="Débit moyen des flux SRT et RTMP, compté à la fin de chaque réception (0 entre deux réceptions).", zero=True), 12, 5)
    b.add(ts("Réceptions terminées par raison", [target(f'sum by (end_reason) (increase(mam_ingest_recordings_total{{{NS}}}[1h]))', "{{end_reason}}")],
             "short", zero=True), 12, 7)
    b.add(ts("Finalisations par issue", [target(f'sum by (outcome) (increase(mam_ingest_finalize_total{{{NS}}}[1h]))', "{{outcome}}")], "short",
             zero=True), 12, 7)
    mxl_flow(b)
    b.add(logs_panel("Logs de l'ingest", problems("ingest")), 24, 8)
    return b.build()


MXL = 'domain=~"$mxl_domain"'
FLOW = "{{name}} ({{domain}})"


def mxl_flow(b: "Board") -> None:
    """Section MXL du tableau Ingest : état des flux du serveur, débit, cadence, latence, aperçus en direct."""
    b.variables.append(prom_var("mxl_domain", "Domaine MXL", f'label_values(mam_mxl_flows{{{NS}}}, domain)'))
    b.row("MXL : flux en mémoire partagée")
    b.add(stat("Flux MXL actifs", [target(f'sum(mam_mxl_flows{{{NS}, {MXL}, state="active"}}) or vector(0)', "actifs")],
               color="value"), 5, 4)
    b.add(stat("Flux MXL interrompus", [target(f'sum(mam_mxl_flows{{{NS}, {MXL}, state="interrupted"}}) or vector(0)', "interrompus")],
               steps=[{"color": "green", "value": None}, {"color": "red", "value": 1}], color="background"), 5, 4)
    b.add(stat("Flux MXL arrêtés", [target(f'sum(mam_mxl_flows{{{NS}, {MXL}, state="stopped"}}) or vector(0)', "arrêtés")],
               color="none"), 5, 4)
    b.add(stat("Aperçus MXL en direct", [target(f'max(mam_mxl_live_previews{{{NS}}}) or vector(0)', "ouverts")], color="none"), 4, 4)
    b.add(stat("Âge des mesures MXL", [target(f'max(mam_mxl_measurements_age_seconds{{{NS}}})', "âge")], unit="s",
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 15}, {"color": "red", "value": 30}],
               color="value", mappings=[{"type": "special", "options": {"match": "null", "result": {"text": "aucune mesure"}}}]), 5, 4)
    b.add(ts("Flux MXL par état", [target(f'sum by (state) (mam_mxl_flows{{{NS}, {MXL}}})', "{{state}}")], "short", stack=True), 8, 8)
    b.add(ts("Débit des flux MXL", [target(f'max by (domain, name) (mam_mxl_flow_bytes_per_second{{{NS}, {MXL}}}) * 8', FLOW)],
             "bps", stack=True), 16, 8)
    b.add(ts("Écart de cadence MXL", [target(f'100 * (max by (domain, name) (mam_mxl_flow_grain_rate{{{NS}, {MXL}}}) / '
                                             f'max by (domain, name) (mam_mxl_flow_nominal_rate{{{NS}, {MXL}}}) - 1)', FLOW)],
             "percent", min0=False, thresholds=[{"color": "red", "value": None}, {"color": "orange", "value": -5},
                                                 {"color": "transparent", "value": -2}, {"color": "orange", "value": 2},
                                                 {"color": "red", "value": 5}]), 8, 8)
    b.add(ts("Latence des flux MXL", [target(f'max by (domain, name) (mam_mxl_flow_latency_milliseconds{{{NS}, {MXL}}})', FLOW)], "ms",
             thresholds=[{"color": "transparent", "value": None}, {"color": "orange", "value": 200}, {"color": "red", "value": 500}]), 8, 8)
    b.add(ts("Âge de la dernière écriture MXL", [target(f'max by (domain, name) (mam_mxl_flow_write_age_seconds{{{NS}, {MXL}}})', FLOW)], "s",
             thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 3}]), 8, 8)


def dependencies() -> dict:
    b = Board("mam-dependencies", "Theia — Redis, Elasticsearch, PostgreSQL, MinIO",
              "Dépendances déployées par Theia : file de tâches (Redis), recherche (Elasticsearch), "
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
             "percentunit", thresholds=[{"color": "transparent", "value": None}, {"color": "orange", "value": 0.75}, {"color": "red", "value": 0.9}]), 10, 5)
    b.add(ts("Documents par index", [target(f'topk(8, max by (index) (elasticsearch_indices_docs{{{NS}}}))', "{{index}}")], "short"), 10, 5)
    b.add(ts("Indexation (docs/s)", [target(f'sum(rate(elasticsearch_indices_indexing_index_total{{{NS}}}[5m]))', "indexés")], "ops"), 8, 6)
    b.add(ts("Recherches (requêtes/s)", [target(f'sum(rate(elasticsearch_indices_search_query_total{{{NS}}}[5m]))', "requêtes")], "ops"), 8, 6)
    b.add(ts("Disque libre (données)", [target(f'min(elasticsearch_filesystem_data_available_bytes{{{NS}}}) / min(elasticsearch_filesystem_data_size_bytes{{{NS}}})', "libre")],
             "percentunit", thresholds=[{"color": "red", "value": None}, {"color": "orange", "value": 0.15}, {"color": "transparent", "value": 0.25}]), 8, 6)
    b.row("PostgreSQL")
    b.add(stat("PostgreSQL", [target(f'max(pg_up{{{NS}}})', "joignable")], steps=RED_GREEN, mappings=UP_MAP), 4, 5)
    b.add(ts("Connexions par état", [target(f'sum by (state) (pg_stat_activity_count{{{NS}, datname="mam"}})', "{{state}}")], "short"), 10, 5)
    b.add(ts("Transactions par seconde", [target(f'sum(rate(pg_stat_database_xact_commit{{{NS}, datname="mam"}}[5m]))', "validées", "A"),
                                          target(f'sum(rate(pg_stat_database_xact_rollback{{{NS}, datname="mam"}}[5m]))', "annulées", "B")], "ops"), 10, 5)
    b.add(ts("Taille de la base", [target(f'max(pg_database_size_bytes{{{NS}, datname="mam"}})', "mam")], "bytes"), 12, 6)
    b.add(ts("Interblocages et conflits", [target(f'sum(increase(pg_stat_database_deadlocks{{{NS}, datname="mam"}}[1h]))', "interblocages (1 h)")], "short",
             thresholds=[{"color": "transparent", "value": None}, {"color": "orange", "value": 1}]), 12, 6)
    b.row("PostgreSQL : réplique et sauvegardes")
    on_off = [{"type": "value", "options": {"0": {"text": "NON", "color": "orange"}, "1": {"text": "OUI", "color": "green"}}}]
    b.add(stat("Réplique connectée", [target(f'min(mam_db_replica_connected{{{NS}}})', "réplique")], steps=RED_GREEN, mappings=UP_MAP,
               desc="La réplique du worker reçoit les écritures en continu ; vide sans réplique (Compose, ou POSTGRES_REPLICA=off)."), 6, 5)
    b.add(stat("Base principale", [target(f'max(mam_db_on_replica{{{NS}}})', "emplacement")],
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}],
               mappings=[{"type": "value", "options": {"0": {"text": "manager", "color": "green"},
                                                       "1": {"text": "worker (après bascule)", "color": "orange"}}}],
               desc="Nœud qui sert la base ; « worker » après une bascule. Retour sur le manager : scripts/swarm.sh db-switchover."), 6, 5)
    b.add(ts("Retard de la réplique", [target(f'max(mam_db_replica_lag_bytes{{{NS}}})', "retard")], "bytes",
             desc="Écritures pas encore reçues par la réplique, donc perdues si la base principale disparaît maintenant ; proche de 0 en temps normal."), 12, 5)
    b.add(stat("Sauvegardes planifiées", [target(f'max(mam_db_backup_enabled{{{NS}}})', "planifiées")],
               steps=[{"color": "orange", "value": None}, {"color": "green", "value": 1}], mappings=on_off,
               desc="Sauvegardes automatiques de la base actives avec une destination choisie (Paramètres, Sauvegardes de la base)."), 6, 5)
    b.add(stat("Dernière sauvegarde", [target(f'max(mam_db_backup_last_failed{{{NS}}})', "résultat")],
               steps=[{"color": "green", "value": None}, {"color": "red", "value": 1}],
               mappings=[{"type": "value", "options": {"0": {"text": "pas d'échec", "color": "green"}, "1": {"text": "ÉCHEC", "color": "red"}}}],
               desc="Résultat de la dernière sauvegarde terminée ; « pas d'échec » aussi quand aucune n'a encore été faite. Le détail est dans Paramètres."), 6, 5)
    b.add(ts("Retard de la sauvegarde planifiée", [target(f'max(mam_db_backup_late_seconds{{{NS}}})', "retard")], "s",
             desc="Temps écoulé depuis un créneau non honoré ; 0 : à jour. Alerte au-delà de 2 h.",
             thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 7200}]), 12, 5)
    b.row("MinIO (stockage objet)")
    b.add(ts("Espace des médias et limite", [
        target(f'max(mam_object_storage_used_bytes{{{NS}}})', "occupé", "A"),
        target(f'max(mam_object_storage_limit_bytes{{{NS}}}) > 0', "limite", "B")], "bytes",
             desc="Espace occupé par les médias, et limite MINIO_MAX_SIZE si elle est réglée (sans limite : une seule courbe). "
                  "Limite atteinte : les dépôts sont refusés. Alerte à 80 %."), 24, 5)
    b.add(ts("Espace utilisé", [target(f'max(minio_cluster_usage_total_bytes{{{NS}}})', "utilisé", "A"),
                                target(f'max(minio_cluster_capacity_usable_free_bytes{{{NS}}})', "libre", "B")], "bytes"), 8, 6)
    b.add(ts("Objets stockés", [target(f'max(minio_cluster_usage_object_total{{{NS}}})', "objets")], "short"), 8, 6)
    # MinIO n'expose pas de compteur d'erreurs S3 global : les refus (authentification, en-têtes, signature,
    # horodatage) sont les compteurs minio_s3_requests_rejected_*_total.
    b.add(ts("Requêtes S3 et refus", [target(f'sum(rate(minio_s3_requests_total{{{NS}}}[5m]))', "requêtes", "A"),
                                      target(" + ".join(f'sum(rate(minio_s3_requests_rejected_{k}_total{{{NS}}}[5m]))'
                                                        for k in ("auth", "header", "invalid", "timestamp")) + " or vector(0)",
                                             "refusées", "B")],
             "ops"), 8, 6)
    return b.build()


def logs() -> dict:
    """Consultation des logs (remplace le tableau de bord Kibana) : filtres service, niveau, environnement, texte."""
    sel = '{service=~"$service", level=~"$level", environment=~"$environment"} |~ "(?i)$search"'
    b = Board("mam-logs", "Theia — Logs", "Logs de tous les services Theia et de leurs dépendances (Loki) : filtrer par "
              "service, niveau, environnement, texte et période ; erreurs par service.")
    b.text("**Filtres** en haut de page (service, niveau, environnement, texte recherché, sans casse) ; période : sélecteur "
           "de temps. Une ligne s'ouvre pour voir ses champs ; **trace_id** ouvre la trace dans Jaeger. Requêtes libres : "
           "menu Explore, source « Logs Theia (Loki) », par ex. `{service=\"api\"} | json | status >= 500`.", h=3)
    b.add({"type": "timeseries", "title": "Volume de logs par niveau", "datasource": LOGS,
           "description": "Lignes par niveau sur la période (filtres appliqués) ; un pic d'erreurs se repère ici.",
           "targets": [loki_target(f'sum by (level) (count_over_time({sel} [$__auto]))', "{{level}}")],
           "fieldConfig": {"defaults": {"unit": "short", "min": 0, "custom": {"drawStyle": "bars", "fillOpacity": 60,
                                                                               "stacking": {"mode": "normal"}, "lineWidth": 0}},
                           "overrides": [{"matcher": {"id": "byName", "options": n}, "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": c}}]}
                                         for n, c in (("error", "red"), ("critical", "dark-red"), ("warning", "orange"), ("info", "green"), ("debug", "blue"))]},
           "options": {"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi", "sort": "desc"}}}, 16, 8)
    b.add({"type": "bargauge", "title": "Erreurs par service", "datasource": LOGS,
           "description": "Lignes de niveau error ou critical sur la période, par service (filtres service et environnement appliqués).",
           "targets": [loki_target('sum by (service) (count_over_time({service=~"$service", level=~"error|critical", environment=~"$environment"} [$__range]))',
                                   "{{service}}", query_type="instant")],
           "fieldConfig": {"defaults": {"unit": "short", "min": 0, "color": {"mode": "fixed", "fixedColor": "red"}}, "overrides": []},
           "options": {"orientation": "horizontal", "displayMode": "basic", "showUnfilled": True,
                       "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}}}, 8, 8)
    b.add(logs_panel("Logs", sel, "Lignes correspondant aux filtres, les plus récentes en premier (1 000 au plus ; "
                     "réduire la période ou préciser les filtres pour remonter plus loin)."), 24, 18)
    b.add(logs_panel("Journal d'audit", '{category="audit", service=~"$service", environment=~"$environment"} |~ "(?i)$search"',
                     "Connexions, changements de droits, dépôts, suppressions et refus d'accès (label category=\"audit\"), "
                     "conservés AUDIT_RETENTION_DAYS jours (90 par défaut) au lieu de LOGS_RETENTION_DAYS ; filtres service, environnement et texte "
                     "appliqué. Même journal que la page Activité de Theia. Ex. dans Explore : "
                     "{category=\"audit\"} | json | outcome=\"denied\"."), 24, 10)
    board = b.build()
    loki_var = lambda name, label, all_value: {                                          # noqa: E731
        "name": name, "label": label, "type": "query", "datasource": LOGS, "refresh": 2, "sort": 1,
        "query": {"qryType": 1, "query": f"label_values({name})", "refId": f"var-{name}"},
        "definition": f"label_values({name})", "includeAll": True, "multi": True, "allValue": all_value,
        "current": {"text": ["All"], "value": ["$__all"]}, "hide": 0}
    board["templating"]["list"] = [
        loki_var("service", "Service", ".+"),
        loki_var("level", "Niveau", ".*"),
        loki_var("environment", "Environnement", ".*"),
        {"name": "search", "label": "Texte", "type": "textbox", "query": "", "current": {"text": "", "value": ""}, "hide": 0},
    ]
    board["time"] = {"from": "now-1h", "to": "now"}
    board["annotations"] = {"list": []}
    return board


JAEGER = {"type": "jaeger", "uid": "jaeger"}
GRAPH = 'traces_service_graph_request_total{namespace="$namespace"}'
SPANS = 'traces_span_metrics_calls_total{namespace="$namespace"}'
ENTRY = 'span_kind=~"SPAN_KIND_SERVER|SPAN_KIND_CONSUMER"'      # travail reçu : requêtes HTTP et tâches des files


def node_graph_targets() -> list:
    """Nœuds et liens du graphe pour le panneau Node graph (champs id / title / mainstat, et id / source / target),
    construits par PromQL depuis les métriques du connecteur servicegraph d'Alloy, sur la période affichée."""
    req = f"round(sum by (client, server) (increase({GRAPH}[$__range])))"
    failed = ('round(sum by (client, server) (increase(traces_service_graph_request_failed_total{namespace="$namespace"}[$__range])))'
              " or (" + req + " * 0)")
    edge = lambda expr: ('label_join(label_replace(label_replace(' + expr + ', "source", "$1", "client", "(.*)"), '  # noqa: E731
                         '"target", "$1", "server", "(.*)"), "id", " → ", "client", "server")')
    nodes = ('round(sum by (id) (label_replace(sum by (server) (increase(' + GRAPH + '[$__range])), "id", "$1", "server", "(.*)"))) '
             'or sum by (id) (label_replace(sum by (client) (increase(' + GRAPH + '[$__range])), "id", "$1", "client", "(.*)") * 0)')
    nodes = 'label_replace(' + nodes + ', "title", "$1", "id", "(.*)")'
    return [{**target(nodes, ref="nodes", instant=True)},
            {**target(edge(req), ref="edges", instant=True)},
            {**target(edge(failed), ref="edges_failed", instant=True)}]


def traces() -> dict:
    """Traces et relations entre services : graphe calculé par Alloy (servicegraph), débit, erreurs et durées par
    service et par opération (spanmetrics), traces récentes et trace choisie (Jaeger), logs de la trace (Loki)."""
    b = Board("mam-traces", "Theia — Traces et relations entre services",
              "Relations entre les services de Theia (graphe calculé par Alloy à partir des traces OpenTelemetry), débit, "
              "erreurs et durées par service et par opération, traces récentes (Jaeger) et logs d'une trace (Loki).")
    b.variables.append({"name": "trace_id", "label": "Trace", "type": "textbox", "query": "",
                        "current": {"text": "", "value": ""}, "hide": 0})
    b.text("**Échantillonnage** : seule une partie des requêtes est tracée (`OTEL_SAMPLE_RATIO`, 20 % par défaut) ; les "
           "nombres de ce tableau de bord portent sur les traces échantillonnées, pas sur tout le trafic (trafic réel : "
           "« Theia — API »). **Graphe** : un lien par couple de services ; `user` = requêtes reçues de l'extérieur. "
           "**Ouvrir une trace** : cliquer sur un point de « Traces d'exemple » (trace réelle), ou coller son identifiant dans « Trace » en haut (champ trace_id des logs) : ses logs s'affichent en bas, et le lien du panneau ouvre la trace.", h=3)
    b.row("Relations entre services")
    # Deux requêtes de liens (appels, échecs) fusionnées en un seul cadre de liens ; le cadre des nœuds reste à part.
    # Le panneau cherche les champs par leur NOM (mainstat, secondarystat) : organize ne change que le nom affiché,
    # d'où calculateField, qui crée de vrais champs nommés.
    stat_field = lambda alias, src, refs: {"id": "calculateField", "filter": {"id": "byRefId", "options": refs},  # noqa: E731
                                           "options": {"mode": "reduceRow", "alias": alias, "replaceFields": False,
                                                       "reduce": {"reducer": "sum", "include": [src]}}}
    graph = {"type": "nodeGraph", "title": "Graphe des services", "datasource": PROM, "targets": node_graph_targets(),
             "transformations": [
                 {"id": "merge", "options": {}, "filter": {"id": "byRefId", "options": "/^edges/"}},
                 stat_field("mainstat", "Value #nodes", "nodes"),
                 stat_field("mainstat", "Value #edges", "/^edges/"),
                 stat_field("secondarystat", "Value #edges_failed", "/^edges/"),
                 {"id": "organize", "options": {"excludeByName": {"Time": True, "client": True, "server": True}}}],
             "fieldConfig": {"defaults": {"decimals": 0}, "overrides": [
                 {"matcher": {"id": "byName", "options": "mainstat"}, "properties": [{"id": "displayName", "value": "Appels"}]},
                 {"matcher": {"id": "byName", "options": "secondarystat"}, "properties": [{"id": "displayName", "value": "Échecs"}]}]},
             "options": {}}
    b.add(graph, 16, 14)
    b.add(table("Liens entre services", [
        target(f"round(sum by (client, server) (increase({GRAPH}[$__range])))", ref="A", instant=True),
        target('round(sum by (client, server) (increase(traces_service_graph_request_failed_total{namespace="$namespace"}[$__range])))',
               ref="B", instant=True),
        target('histogram_quantile(0.95, sum by (le, client, server) (rate(traces_service_graph_request_server_seconds_bucket'
               '{namespace="$namespace"}[$__range])))', ref="C", instant=True)],
        rename={"client": "Appelant", "server": "Appelé", "Value #A": "Appels", "Value #B": "Échecs", "Value #C": "Durée p95"},
        units={"Durée p95": "s"}), 8, 14)
    b.row("Débit, erreurs et durées (traces échantillonnées)")
    b.add(ts("Spans reçus par seconde, par service", [
        target(f"sum by (service_name) (rate({SPANS[:-1]}, {ENTRY}}}[$__rate_interval]))", "{{service_name}}")],
        "reqps", links=[{"title": "Traces de ${__field.labels.service_name}",
                         "url": explore_traces("${__field.labels.service_name}")}]), 12, 8)
    b.add(ts("Part de spans en erreur, par service", [
        target(pct(f'sum by (service_name) (rate({SPANS[:-1]}, {ENTRY}, status_code="STATUS_CODE_ERROR"}}[$__rate_interval]))',
                   f"sum by (service_name) (rate({SPANS[:-1]}, {ENTRY}}}[$__rate_interval]))"), "{{service_name}}")],
        "percentunit"), 12, 8)
    b.add(table("Opérations les plus lentes (p95 sur la période)", [
        target("topk(15, histogram_quantile(0.95, sum by (le, service_name, span_name) (rate("
               f'traces_span_metrics_duration_milliseconds_bucket{{namespace="$namespace"}}[$__range]))))',
               ref="A", instant=True),
        target(f"round(sum by (service_name, span_name) (increase({SPANS}[$__range])))", ref="B", instant=True)],
        rename={"service_name": "Service", "span_name": "Opération", "Value #A": "Durée p95", "Value #B": "Spans"},
        units={"Durée p95": "ms"}), 24, 9)
    b.row("Traces")
    # Recherche de traces impossible depuis Grafana avec Jaeger 2.x (anciennes routes /api/traces et /api/services
    # supprimées ; Grafana 12 les utilise encore pour la recherche) : les traces s'ouvrent par les exemplaires.
    ex = target("histogram_quantile(0.95, sum by (le, service_name) (rate(traces_span_metrics_duration_milliseconds_bucket"
                f'{{namespace="$namespace", {ENTRY}}}[$__rate_interval])))', "{{service_name}} p95")
    ex["exemplar"] = True
    b.add(ts("Traces d'exemple (cliquer sur un point)", [ex], "ms"), 24, 9)
    # Panneau « traces » non utilisé : la source Jaeger de Grafana 12 n'applique pas les variables à l'identifiant de
    # trace (« $trace_id » envoyé tel quel) ; la trace s'ouvre dans Explore (exemplaires, lien ci-dessous).
    trace_logs = logs_panel("Logs de la trace saisie", '{service=~".+"} | trace_id="$trace_id"')
    trace_logs["links"] = [{"title": "Ouvrir la trace saisie (Explore, Jaeger)", "url": explore_trace("${trace_id}")}]
    b.add(trace_logs, 24, 10)
    return b.build()


# --- Traefik (production : HTTPS, stack.prod.yml) ------------------------------------------------------------
TF = 'namespace="$namespace", job="traefik"'
TF_LOGS = '{service="traefik"}'


def traefik() -> dict:
    b = Board("mam-traefik", "Theia — Traefik (HTTPS, production)",
              "Point d'entrée HTTPS de la production (Docker Swarm, stack.prod.yml) : requêtes, codes, latence, connexions, "
              "certificat et services joints. Vide en mode local (pas de Traefik).")
    E = f"traefik_entrypoint_requests_total{{{TF}}}"
    S = f"traefik_service_requests_total{{{TF}}}"
    HE = f"traefik_entrypoint_request_duration_seconds_bucket{{{TF}}}"
    HS = f"traefik_service_request_duration_seconds_bucket{{{TF}}}"
    tf_logs = {"title": "Logs d'accès de Traefik", "url": explore_logs(TF_LOGS)}
    b.row("État")
    b.add(stat("Traefik", [target(f'max(up{{{TF}}}) or vector(0)', "Traefik")], steps=RED_GREEN, mappings=UP_MAP,
               desc="Prometheus lit les métriques de Traefik (seul point d'entrée en production). INJOIGNABLE : site inaccessible "
                    "ou Traefik en redémarrage.", links=[tf_logs]), 4, 4)
    b.add(stat("Certificat : expire dans", [target(f'min(traefik_tls_certs_not_after{{{TF}}}) - time()', "certificat")], "s",
               desc="Temps restant avant l'expiration du certificat servi. Auto-signé : renouvelé par « scripts/swarm.sh deploy prod » "
                    "sous 30 jours ; certificat fourni : « scripts/swarm.sh tls CERT CLÉ ».",
               steps=[{"color": "red", "value": None}, {"color": "orange", "value": 7 * 86400}, {"color": "green", "value": 30 * 86400}],
               text_mode="value"), 4, 4)
    b.add(stat("Requêtes par seconde", [target(f'sum(rate({E}[5m]))', "req/s")], "reqps", color="value",
               desc="Toutes les requêtes reçues par Traefik (HTTP redirigé compris)."), 4, 4)
    b.add(stat("Part d'erreurs 5xx", [target(pct(f'sum(rate(traefik_entrypoint_requests_total{{{TF}, code=~"5.."}}[5m]))',
                                                f'sum(rate({E}[5m]))'), "5xx")], "percentunit",
               desc="Réponses 5xx sur toutes les requêtes (5 min) : 502/504 = service Theia ou Grafana injoignable derrière Traefik.",
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 0.01}, {"color": "red", "value": 0.05}],
               links=[tf_logs]), 4, 4)
    b.add(stat("Connexions ouvertes", [target(f'sum(traefik_open_connections{{{TF}}})', "connexions")], color="value",
               desc="Connexions en cours, tous points d'entrée (dépôts volumineux : connexions longues)."), 4, 4)
    b.add(stat("Configuration", [target(f'max(traefik_config_last_reload_success{{{TF}}})', "configuration")], steps=RED_GREEN,
               mappings=[{"type": "value", "options": {"0": {"text": "ÉCHEC", "color": "red"}, "1": {"text": "OK", "color": "green"}}}],
               desc="Dernier chargement de la configuration (étiquettes des services, certificat) : ÉCHEC = règle ou certificat refusé, "
                    "voir les logs de Traefik."), 4, 4)
    b.row("Trafic")
    b.add(ts("Requêtes par seconde, par service", [target(f'sum by (service) (rate({S}[5m]))', "{{service}}")], "reqps",
             desc="Theia (mam), Grafana, tableau de bord (api@internal) : requêtes transmises par Traefik à chaque service."), 12, 8)
    b.add(ts("Requêtes par code", [target(f'sum by (code) (rate({E}[5m]))', "{{code}}")], "reqps", stack=True,
             desc="Codes HTTP renvoyés : 2xx/3xx normaux (308 : HTTP redirigé vers HTTPS), 401 tableau de bord sans mot de passe, "
                  "404 nom ou adresse sans route, 5xx service injoignable."), 12, 8)
    b.add(ts("Requêtes par point d'entrée", [target(f'sum by (entrypoint) (rate({E}[5m]))', "{{entrypoint}}")], "reqps",
             desc="web : HTTP (80, redirigé) ; websecure : HTTPS (443) ; grafana-ip / traefik-ip : accès par adresse IP (3000, 8443)."), 12, 8)
    b.add(ts("Erreurs par service (4xx et 5xx)", [target(f'sum by (service, code) (rate(traefik_service_requests_total{{{TF}, code=~"[45].."}}[5m]))',
                                                         "{{service}} {{code}}")], "reqps", zero=True, links=[tf_logs],
             desc="Erreurs renvoyées par les services derrière Traefik ; 401/403/404 de Theia sont normaux en petite quantité."), 12, 8)
    b.row("Latence")
    b.add(ts("Latence globale", [target(f'histogram_quantile({q}, sum by (le) (rate({HE}[5m])))', f"p{int(q*100)}", chr(65 + i))
                                 for i, q in enumerate((0.5, 0.95, 0.99))], "s", thresholds=LATENCY,
             desc="Durée des requêtes vue par Traefik, service compris (dépôts et téléchargements de médias : longues par nature)."), 12, 8)
    b.add(ts("Latence p95 par service", [target(f'histogram_quantile(0.95, sum by (le, service) (rate({HS}[5m])))', "{{service}}")], "s",
             thresholds=LATENCY, desc="Durée p95 par service derrière Traefik."), 12, 8)
    b.row("Volume et services joints")
    b.add(ts("Débit", [target(f'sum(rate(traefik_entrypoint_requests_bytes_total{{{TF}}}[5m]))', "reçu", "A"),
                       target(f'sum(rate(traefik_entrypoint_responses_bytes_total{{{TF}}}[5m]))', "envoyé", "B")], "Bps",
             desc="Octets reçus (dépôts de médias) et envoyés (lecture des proxys, téléchargements) par Traefik."), 12, 8)
    b.add(ts("Connexions ouvertes par point d'entrée", [target(f'sum by (entrypoint) (traefik_open_connections{{{TF}}})', "{{entrypoint}}")],
             "short", desc="Connexions en cours par point d'entrée."), 12, 8)
    b.add(table("Serveurs des services (contrôle de santé)", [target(f'max by (service, url) (traefik_service_server_up{{{TF}}})', "", "A", True)],
                desc="Chaque réplica joint par Traefik : 1 = sain (contrôle /ready de Theia), 0 = écarté du trafic.",
                rename={"service": "Service", "url": "Adresse", "Value": "Sain"}), 24, 7)
    b.add(logs_panel("Requêtes en erreur (logs d'accès 5xx)", TF_LOGS + ' | json | DownstreamStatus >= 500',
                     desc="Logs d'accès de Traefik dont la réponse est une erreur du serveur : route, service, durée, client."), 24, 8)
    return b.build()


def newsroom() -> dict:
    b = Board("mam-newsroom", "Theia — Rédaction et antenne", "Lien MOS avec les rédactions, conduites et vidéos attendues, "
              "passages à l'antenne lus dans les journaux du playout.")
    b.text("**Rédaction** : section vide tant que le lien MOS n'est pas activé (Paramètres → Échanges → Conduites). "
           "**Antenne** : vide tant qu'aucun journal de diffusion n'est lu (Paramètres → Échanges → Journal de diffusion).", h=2)
    b.row("Lien MOS")
    b.add(stat("Signal de la passerelle", [target(f'max(mam_mos_heartbeat_age_seconds{{{NS}}})', "âge")], unit="s", color="value",
               steps=[{"color": "green", "value": None}, {"color": "red", "value": 60}],
               desc="Âge du dernier signal du service mos-gateway : au-delà de 60 s, il est arrêté."), 6, 5)
    b.add(stat("Rédactions reliées", [target(f'max by (ncs) (mam_mos_connected{{{NS}}})', "{{ncs}}")], color="background",
               steps=[{"color": "red", "value": None}, {"color": "green", "value": 1}],
               mappings=[{"type": "value", "options": {"0": {"text": "hors ligne"}, "1": {"text": "reliée"}}}],
               desc="Une case par rédaction déclarée : une connexion MOS au moins est ouverte."), 9, 5)
    b.add(stat("Dernier échange", [target(f'max by (ncs) (mam_mos_last_exchange_age_seconds{{{NS}}})', "{{ncs}}")], unit="s", color="value",
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 90}, {"color": "red", "value": 300}],
               desc="Un signal passe au moins toutes les 30 s : au-delà de 90 s, la liaison est coupée."), 9, 5)
    b.add(ts("Messages en attente d'envoi", [target(f'max by (ncs) (mam_mos_pending_messages{{{NS}}})', "{{ncs}}")], "short",
             desc="Médias et états pas encore reçus par la rédaction. Monte si elle est arrêtée, puis redescend à son retour."), 12, 7)
    b.add(ts("Liaison dans le temps", [target(f'max by (ncs) (mam_mos_connected{{{NS}}})', "{{ncs}}")], "short",
             desc="1 : reliée ; 0 : hors ligne."), 12, 7)
    b.row("Conduites")
    b.add(stat("Conduites", [target(f'max(mam_rundowns{{{NS}}})', "conduites")], color="none", desc="Conduites tenues par la rédaction en ce moment."), 6, 5)
    b.add(stat("Vidéos pas encore prêtes", [target(f'sum(max by (state) (mam_rundown_videos{{{NS}, state!="ready"}}))', "vidéos")], color="value",
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}],
               desc="Vidéos placées dans une conduite et non prêtes : en traitement, archivées, absentes, attendues ou inconnues."), 9, 5)
    b.add(stat("Vidéos demandées sans média", [target(f'max(mam_rundown_wanted_videos{{{NS}}})', "vidéos")], color="value",
               steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}],
               desc="Demandées par un journaliste ; à associer à un média sur la page Conduites."), 9, 5)
    b.add(ts("Vidéos des conduites par état", [target(f'max by (state) (mam_rundown_videos{{{NS}}})', "{{state}}")], "short", stack=True,
             desc="ready : prête ; waiting : demandée, sans média ; unknown : identifiant que Theia ne connaît pas."), 24, 8)
    b.row("Antenne")
    b.add(ts("Passages à l'antenne sur 24 h", [target(f'max by (status) (mam_air_events_24h{{{NS}}})', "{{status}}")], "short",
             desc="aired : diffusé en entier ; partial : interrompu ; failed : raté. Lu dans les journaux du playout."), 24, 8)
    b.add(logs_panel("Logs de la passerelle MOS", problems("mos-gateway"), "Connexions refusées, messages refusés par la rédaction, erreurs."), 24, 8)
    return b.build()


BOARDS = {"mam-overview": overview, "mam-containers": containers, "mam-api": api, "mam-queues": queues,
          "mam-video": video, "mam-indexing": indexing, "mam-ingest": ingest, "mam-dependencies": dependencies,
          "mam-logs": logs, "mam-catalog": catalog, "mam-traces": traces, "mam-traefik": traefik, "mam-newsroom": newsroom}


def render() -> dict[str, str]:
    return {f"{name}.json": json.dumps(fn(), ensure_ascii=False, indent=2) + "\n" for name, fn in BOARDS.items()}


def queries() -> list[dict]:
    """Toutes les requêtes PromQL des tableaux de bord, variables remplacées par des valeurs de test."""
    out = []
    for name, fn in BOARDS.items():
        board = fn()
        for panel in board["panels"]:
            for t in panel.get("targets", []):
                if "expr" in t and t.get("datasource") == PROM:
                    expr = (t["expr"].replace("$namespace", "mam").replace("$__rate_interval", "5m")
                            .replace("$__interval", "1m").replace("$__range", "6h")
                            .replace("$pod", ".*").replace("$kind", ".*")
                            .replace("$mxl_domain", ".*"))
                    out.append({"board": board["title"], "panel": panel.get("title", ""), "expr": expr})
    return out


# Métriques d'exporter créées au premier événement seulement : « non émise » tant qu'il n'y en a pas eu (pas une erreur).
LAZY_METRICS = {"traces_service_graph_request_failed_total"}       # Alloy : premier échec entre deux services


def live_check(url: str) -> int:
    """Exécute chaque requête sur Prometheus. Échec si une requête est refusée, ou utilise une métrique d'exporter que
    Prometheus n'a jamais vue (métrique inexistante). Seulement signalé : une requête sans série (aucun événement
    récent), ou une métrique de Theia (mam_*) ou de LAZY_METRICS pas encore émise (ex. aucun stockage configuré)."""
    import re
    import urllib.parse
    import urllib.request

    def get(path: str, data: dict | None = None) -> dict:
        body = urllib.parse.urlencode(data).encode() if data else None
        with urllib.request.urlopen(url.rstrip("/") + path, body, timeout=20) as r:
            return json.load(r)
    known = set(get("/api/v1/label/__name__/values")["data"])
    failed = 0
    for q in queries():
        names = {n for n in re.findall(r"\b([a-z_][a-z0-9_]*)\s*(?:\{|\[)", q["expr"])
                 if n not in ("by", "without", "on", "ignoring", "group_left", "group_right", "sum", "max", "min", "count",
                              "avg", "rate", "increase", "topk", "histogram_quantile", "clamp_min", "vector", "time")}
        lazy = lambda n: n.startswith("mam_") or n in LAZY_METRICS                           # noqa: E731
        unknown = sorted(n for n in names if n not in known and not lazy(n))
        pending = sorted(n for n in names if n not in known and lazy(n))
        try:
            res = get("/api/v1/query", {"query": q["expr"]})
            series = len(res["data"]["result"]) if res.get("status") == "success" else -1
        except Exception as exc:                       # requête refusée par Prometheus (400, 422) ou injoignable
            series, unknown = -1, unknown + [str(exc)[:80]]
        status = ("ERREUR" if series < 0 or unknown else "non émise" if pending else "ok" if series else "vide")
        unknown = unknown or pending
        failed += status == "ERREUR"
        if status != "ok":
            print(f"{status:6} {q['board']} | {q['panel']} | {', '.join(unknown) or q['expr'][:110]}")
    print(f"{len(queries())} requêtes vérifiées, {failed} en erreur")
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    if "--live" in argv:
        return live_check(argv[argv.index("--live") + 1])
    files = render()
    if "--check" in argv:
        stale = [n for n, content in files.items() if not (OUT / n).exists() or (OUT / n).read_text() != content]
        if stale:
            print("tableaux de bord à régénérer :", ", ".join(stale))
            return 1
        return 0
    OUT.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (OUT / name).write_text(content)
    print(f"{len(files)} tableaux de bord écrits dans {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
