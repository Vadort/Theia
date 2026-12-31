# Logs, supervision et alertes

[← Retour au README](../README.md)

Savoir ce que fait Theia, être prévenu quand quelque chose ne va pas, et retrouver la cause.

| Je veux… | Où |
|---|---|
| être prévenu d'un problème | [Alertes et notifications](#alertes) |
| voir l'état général | Grafana, tableau **Vue d'ensemble** ([Supervision](#supervision-grafana)) |
| lire les logs d'un service | Grafana, tableau **Theia — Logs** ([Logs](#logs)) |
| comprendre une lenteur | [Traces](#traces) |
| savoir si un fichier est abîmé | [Intégrité des médias](#intégrité-des-médias) |

Tout est installé par défaut par `scripts/install.sh`, en Compose comme en Swarm.

## Alertes

<a id="supervision-alertes"></a>
38 alertes sont fournies (`deploy/monitoring/rules/`) : service ou dépendance injoignable, erreurs et lenteurs de l'API, tâches
bloquées ou en retard, échecs FFmpeg, stockage en erreur, processeur, mémoire ou disque saturés, certificat bientôt expiré, flux
MXL anormal, rédaction (MOS) coupée. Elles se consultent dans **Grafana → Alertes** ; chacune indique son tableau de bord et une requête de logs.

### Recevoir les alertes

**Paramètres → Notifications → Alertes**, désactivées par défaut. L'envoi se fait par courriel ou Matrix, sur un canal déjà enregistré.

- **Administrateurs** : alertes graves seulement (ou toutes, au choix), regroupées. Elles ne sont pas répétées tant qu'elles
  durent, et un seul message annonce le retour à la normale. Une sourdine posée dans Grafana est respectée.
- **Utilisateur dont un traitement échoue** : une pop-up dans Theia, sans réglage. Elle donne le nom et l'ID du média et un lien vers
  le job. Plusieurs échecs donnent une seule pop-up. Un message en plus est possible, groupé, toutes les 15 min au plus.

### Si Theia lui-même s'arrête

Le service `guardian` vérifie Theia toutes les 30 s et prévient les administrateurs après 5 min sans réponse, puis une fois au
retour. En Swarm avec un worker, il tourne sur ce worker : il survit donc à la perte du manager. Il ne peut rien envoyer si le worker
est arrêté, ou s'il n'atteint plus le serveur de courriel.

### Intégrité des médias

**Paramètres → Intégrité des médias** (administrateurs), active par défaut. Theia garde l'empreinte SHA-256 de chaque original et
relit chaque fichier tous les 90 jours, lentement pour ne gêner personne.

Un fichier abîmé, disparu ou illisible est listé et signalé aux administrateurs. **Theia ne copie et ne répare rien** : remettre le
bon fichier depuis votre propre copie, puis **Relire**. Un stockage arrêté n'est jamais pris pour un fichier perdu, et un remplacement normal sur
SMB/NFS n'est pas signalé.

### Changer un seuil

1. Copier `deploy/monitoring/rules` sur le serveur, par exemple dans `~/mam-rules`.
2. Régler `PROMETHEUS_RULES_DIR=~/mam-rules` et modifier `mam-thresholds.yml`. Supprimer un seuil désactive son alerte.
3. `docker compose up -d prometheus`.

### Passer par Alertmanager

Pour un webhook ou un autre récepteur : copier `deploy/monitoring/alertmanager.yml` hors du dépôt, y déclarer le récepteur, puis
`scripts/install.sh --set ALERTMANAGER_CONFIG=<fichier>` (Swarm : `MAM_ALERTMANAGER_CONFIG` dans `production.env`). Ne jamais
mettre ses secrets dans Git.

## Logs

Chaque service écrit une ligne JSON par événement. **Grafana Alloy** les collecte, **Loki** les garde `LOGS_RETENTION_DAYS` jours
(7 par défaut) ; le journal d'audit est gardé `AUDIT_RETENTION_DAYS` jours (90).

### Consultation dans Grafana (Loki)

Tableau **Theia — Logs** (`http://IP:3000/d/mam-logs`) : filtres par service, niveau et texte, volume de logs, erreurs par service,
journal d'audit. Pour une recherche libre, menu **Explore**, source « Logs Theia (Loki) » :

```
{service="api", level=~"error|critical"}          erreurs de l'API
{service="api"} | json | status >= 500             réponses 5xx
{service="postgres"} |= "duration:"                requêtes SQL lentes (plus de 500 ms)
{service="transcoder"} | json | job_id="…"         un job précis
{service="api"} | json | target_type="ingest_agent"   postes d'ingest : connexions, coupures, cartes
```

| Étiquette | Valeurs |
|---|---|
| `service` | service Compose ou Swarm ; `ffmpeg-job` pour les conteneurs FFmpeg dédiés |
| `level` | `debug`, `info`, `warning`, `error`, `critical` |
| `category` | `audit` pour le journal d'audit |
| `environment`, `node`, `stream` | environnement, nœud, sortie |

`trace_id`, `request_id`, `logger` et `event` se filtrent aussi directement (`| event="…"`). Redis et MinIO n'ont pas de niveau.

### Lire une ligne de log

| Champ | Contenu |
|---|---|
| `message` | une phrase : ce qui s'est passé, sur quoi, avec quelle conséquence |
| `level` | `warning` : anomalie gérée seule ; `error` : échec à examiner ; `critical` : service inutilisable |
| `action` | ce qu'une personne doit faire, s'il faut agir |
| `event` | code stable, pour les recherches et les alertes |
| `error`, `exception` | résumé et pile complète |
| `asset_id`, `job_id`, `queue`, `attempt`… | contexte du traitement |
| `method`, `route`, `status`, `duration_ms` | requêtes de l'API |

Une tentative ratée est un `warning` ; l'abandon après la dernière est une `error`. Aucun secret, jeton ni adresse signée n'est
journalisé. En local, `LOG_FORMAT=text` donne un format plus lisible.

### Réglages et sécurité

- `POSTGRES_SLOW_QUERY_MS` : seuil des requêtes lentes (`-1` : désactivé).
- `LOKI_MEMORY` et `ALLOY_MEMORY` : 512 Mo chacun. En Swarm, `MAM_LOKI_NODE` fixe le nœud de Loki.
- Loki n'est publié sur aucun port : la consultation passe par la connexion à Grafana.
- ⚠ Alloy tourne en root et lit le socket Docker : c'est un accès étendu à l'hôte.
- Ancienne pile Kibana et Filebeat : `scripts/elastic-logs-cleanup.sh` liste ce qui en reste, `--apply` le supprime. L'index des médias
  n'est jamais touché.

## Supervision (Grafana)

### Accès

| Installation | Adresse |
|---|---|
| Compose | `http://localhost:3000` |
| Swarm, production | `https://GRAFANA_HOST` (`grafana.<nom>` par défaut), ou `https://IP_DU_MANAGER:3000` si l'accès par adresse IP est gardé |

Le compte administrateur est choisi à l'installation ; `scripts/install.sh --reset-grafana-credentials` le change. Prometheus,
Alertmanager et Jaeger restent internes. En Compose, un accès réseau à Grafana demande un fichier de surcharge, sans jamais l'exposer sur Internet.

### Tableaux de bord

| Tableau | Ce qu'il montre |
|---|---|
| Vue d'ensemble | état, erreurs, retards, ressources, activité et dernières erreurs, dans l'ordre utile pendant un incident |
| Conteneurs et nœuds | processeur, mémoire, disque, réseau ; conteneurs proches de leur limite ; carte graphique : utilisation, mémoire, encodeur, décodeur, température |
| API | trafic, erreurs, latence |
| Files et workers | tâches en attente et en retard ; workflows par brique et par état |
| FFmpeg | proxys, vignettes, pivots et travaux des workflows ; places occupées, durées, échecs ; pour chaque brique, attente et travail réel séparés |
| Indexation, recherche et stockages | retards et état de chaque stockage |
| Ingest | SRT et MXL : flux, débit, cadence, latence |
| Rédaction et antenne | lien MOS, conduites et vidéos attendues, passages à l'antenne |
| Dépendances | PostgreSQL et sa réplique, sauvegardes, Redis, Elasticsearch, MinIO |
| Médiathèque | nombre, volume, durée, codecs, formats et résolutions des médias |
| Traefik | certificat, trafic et erreurs (production HTTPS) |
| Traces | relations et lenteurs entre services |
| Logs | logs et journal d'audit |

Le « i » de chaque panneau explique ce qu'il montre et quand s'inquiéter. Un compteur à 0 veut dire que rien ne s'est produit ; seules les
durées restent vides tant qu'aucun traitement n'a eu lieu. Un job supprimé de la page Jobs disparaît aussi des panneaux.

### Composants

| Composant | Rôle |
|---|---|
| **Prometheus** | métriques et règles d'alerte ; gardées 15 jours et 2 Go au plus (`PROMETHEUS_RETENTION`, `PROMETHEUS_RETENTION_SIZE`) |
| **cAdvisor**, **node-exporter** | conteneurs et serveurs |
| **exporters** Redis, Elasticsearch, PostgreSQL | dépendances, avec des comptes de supervision seule |
| **Alertmanager** | regroupe les alertes ; n'envoie rien lui-même par défaut |
| **Jaeger** | traces, 20 000 au plus, en mémoire (perdues à son redémarrage) |
| **Grafana** | tableaux de bord, logs, traces et alertes |

Environ 1,6 Go de limites mémoire au total, ajustables (`PROMETHEUS_MEMORY`, `GRAFANA_MEMORY`, `JAEGER_MEMORY`, `CADVISOR_MEMORY`).
⚠ cAdvisor est privilégié et node-exporter lit le disque de l'hôte en lecture seule ; aucun de leurs ports n'est publié.

### Installation à la main (Compose)

Le script d'installation fait déjà ces étapes.

```bash
# .env : GRAFANA_ADMIN_USER, ES_MONITOR_PASSWORD, PG_MONITOR_PASSWORD (openssl rand -hex 24)
#        COMPOSE_FILE=docker-compose.yml:docker-compose.logs.yml:docker-compose.monitoring.yml
# secrets/grafana_admin_password : mot de passe administrateur de Grafana
docker compose --profile setup run --rm observability-setup   # comptes de supervision
docker compose up -d
```

## Traces

Une trace suit une demande de l'API jusqu'aux workers. Dans Grafana, un log ouvre sa trace, et une trace ouvre ses logs. Le tableau **Traces**
montre le graphe des services, les opérations les plus lentes et des exemples réels à ouvrir.

- Seule une partie des demandes est tracée : `OTEL_SAMPLE_RATIO`, 20 % par défaut.
- Ouvrir une trace par son identifiant fonctionne ; la **recherche** de traces de Grafana 12 ne fonctionne pas avec Jaeger 2.
- Les requêtes SQL n'apparaissent pas dans les traces.
- Une tâche restée plus de 2 min en file n'est pas comptée comme lien dans le graphe.

## Pour les développeurs

- Les tableaux de bord sont générés par `deploy/monitoring/build_dashboards.py` : **ne pas les modifier à la main**. L'option
  `--live http://127.0.0.1:9090` essaie chaque requête sur une pile en service.
- Les conventions des logs sont dans `mam/logs.py` ; les métriques `mam_*` sont servies sur le port interne 9100.
- Les services envoient leurs traces à Alloy (`alloy:4318`), qui calcule le graphe des services et les transmet à Jaeger. Toutes les
  parties d'une trace vont au même Alloy.
- En Swarm, Elasticsearch est joint directement (`endpoint_mode: dnsrr`) : une connexion inactive était coupée par l'adresse virtuelle.
- Tests : `test_monitoring.py`, `test_logs_stack.py`, `test_logs_format.py`.
