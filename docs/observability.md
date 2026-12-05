# Logs et supervision

[← Retour au README](../README.md)

Logs JSON collectés dans Loki, tableaux de bord et alertes Grafana, métriques Prometheus, traces Jaeger.

## Logs

Chaque service écrit une ligne JSON par événement sur stdout : `ts` (UTC), `level`, `service`, `environment` (`MAM_ENV`), `logger`, `message`, puis le contexte :
- API : `request_id` (repris de l'en-tête `X-Request-ID` s'il est valide, sinon généré, et renvoyé dans la réponse). Une ligne par requête, lisible : `GET /assets/{asset_id} → 404 en 3 ms`, avec `method`, `route` (modèle de chemin), `path` (sans la chaîne de requête : jamais de jeton), `status`, `duration_ms`. Niveau `error` pour une erreur du serveur (5xx) ; `debug` pour `/health`, `/ready` et les fichiers de l'interface servis sans erreur.
- Workers : `queue`, `task`, `asset_id`, `attempt` sur toutes les lignes d'un traitement.
- Erreurs : `error` (résumé d'une ligne) et `exception` (pile complète).

**Conventions** (`mam/logs.py`), pour que chaque log se comprenne seul :

| Champ | Contenu |
|---|---|
| `message` | Phrase en français : ce qui s'est passé, sur quoi, et la conséquence (« montage du stockage en échec : ses médias sont inaccessibles et il n'est plus scanné »). Les identifiants sont aussi dans des champs (`asset_id`, `storage_id`, `recording_id`, `job_id`, `queue`, `dependency`…). |
| `level` | `debug` ; `info` (fonctionnement normal) ; `warning` (anomalie gérée seule : nouvel essai, repli) ; `error` (échec à examiner : tâche abandonnée, montage impossible, 5xx) ; `critical` (service inutilisable). Une tentative intermédiaire est un `warning`, l'abandon après la dernière un `error`. |
| `event` | Code stable (`storage_mount_failed`, `derivative_abandoned`, `search_degraded`, `http_request`…) pour les recherches et les alertes ; métadonnée `event` dans Loki (`| event="…"`). |
| `action` | Ce qu'une personne doit faire, quand il faut agir (« relancer le job depuis la page Jobs après avoir corrigé la cause »). `action_required` vaut vrai si une action est indiquée ou si le niveau est `error`/`critical`. |

Bruit retiré : les bibliothèques Elasticsearch et urllib3 ne journalisent plus chaque requête (avertissements et erreurs conservés) ; plus de « Connection pool is full » (pool de connexions vers le lanceur FFmpeg dimensionné à 12, la limite absolue) ; un seul avertissement explicite au lieu d'une erreur à chaque démarrage pour l'instrumentation SQL des traces.

En local, `LOG_FORMAT=text` donne un format lisible. Aucun secret ni URL signée n'est journalisé.

### Consultation dans Grafana (Loki)

`docker-compose.logs.yml` (installé par défaut par `scripts/install.sh`) ajoute **Grafana Alloy**, qui collecte les logs des conteneurs du projet (et d'eux seuls) par l'API Docker, et **Loki**, qui les stocke. Les logs se consultent dans **Grafana** (`docker-compose.monitoring.yml`), à côté des métriques et des traces. Ils sont supprimés après `LOGS_RETENTION_DAYS` jours (7 par défaut, compacteur de Loki). Elasticsearch ne sert plus qu'à la recherche des médias.

- **Accès** : Grafana, tableau de bord **Theia — Logs** (`http://IP:3000/d/mam-logs`) : filtres Service, Niveau, Environnement et texte recherché (sans casse), période en haut à droite ; volume de logs par niveau, erreurs par service, puis les lignes, et le panneau **Journal d'audit** (`{category="audit"}`, conservé 90 jours). Requêtes libres : menu **Explore**, source « Logs Theia (Loki) », par ex. `{service="api", level=~"error|critical"}` ou `{service="api"} | json | status >= 500`.
- **Labels** (peu de valeurs, pour filtrer) : `service` (service Compose ou Swarm, `ffmpeg-job` pour les conteneurs FFmpeg dédiés), `level` (`debug`, `info`, `warning`, `error`, `critical`), `stream` (`stdout`/`stderr`), `environment` (`MAM_ENV`), `node` (nœud Swarm, `local` sous Compose), `category` (`audit` sur les seules lignes du journal d'audit, absent sinon : leur rétention est `AUDIT_RETENTION_DAYS`, 90 j, au lieu de `LOGS_RETENTION_DAYS`). **Métadonnées structurées** (filtrables sans index : `| trace_id="…"`) : `trace_id`, `request_id`, `logger`, `event`. La ligne JSON complète des services Theia est conservée : `| json` donne accès à tous ses champs (`action`, `action_required`, `route`, `status`, `asset_id`, `job_id`…).
- **Niveaux uniformes** pour tous les services : ceux de Theia (logs JSON reconnus à leur forme `{"ts": …}`), et ceux extraits des logs de PostgreSQL, cAdvisor, alembic/uvicorn, des composants en logfmt (Prometheus, Alertmanager, exporters, Loki) et en JSON (Elasticsearch, Grafana, Jaeger). Redis et MinIO n'ont pas de niveau reconnu.
- **Conteneurs FFmpeg dédiés** : `service="ffmpeg-job"` (et non `transcoder`, dont ils héritent les étiquettes Compose) ; leur sortie d'erreur est au niveau `error` ; leur sortie standard, le flux d'avancement lu par le lanceur (`frame=…`), n'est pas collectée. L'identifiant du job figure dans les logs du lanceur et du transcoder (`| json | job_id="…"`).
- **Liens** : un log ouvre sa trace dans Jaeger (`trace_id`), une trace ouvre ses logs ; les tableaux de bord ouvrent les logs et les erreurs d'un service ; les alertes portent une requête LogQL (annotation `logs`).
- **Sécurité** : Loki n'est publié sur aucun port (réseau interne : Alloy écrit, Grafana lit) et n'a donc pas de secret ; la consultation passe par la connexion à Grafana. ⚠ Alloy tourne en root et lit le socket Docker (en lecture seule) : accès étendu à l'hôte. Image officielle, collecte limitée aux conteneurs de Theia.
- **Ressources** : Loki `LOKI_MEMORY` (512 Mo), Alloy `ALLOY_MEMORY` (512 Mo : son exécutable, gardé en cache mémoire, compte ~150 Mo dans la mémoire du conteneur ; 256 Mo atteignait 85 % au repos) ; environ 800 Mo d'images (contre 2,3 Go pour Kibana et Filebeat).
- **Tests** : `tests/test_logs_stack.py` (configuration, et pipeline réel : Loki et Alloy en conteneurs, conteneurs Theia simulés, requêtes LogQL) ; `tests/test_logs_format.py` (format, niveaux, journal d'accès, aucun mot de passe).
- **Docker Swarm** : `deploy/swarm/stack.logs.yml` (Alloy sur chaque nœud, Loki sur un nœud fixe : `MAM_LOKI_NODE`) — docs/deployment.md.
- **Ancienne pile Elastic** (Kibana, Filebeat) : retirée. Ses comptes Elasticsearch sont supprimés par `observability-setup` ; ses **données** (anciens logs `logs-mam-*`, index `.kibana*`) restent dans Elasticsearch jusqu'à `scripts/elastic-logs-cleanup.sh --apply` (sans option : inventaire et taille, aucune suppression). L'index de recherche des médias n'est jamais touché.

## Supervision (Grafana)

`docker-compose.monitoring.yml` (Docker Compose) et `deploy/swarm/stack.monitoring.yml` (Docker Swarm : Prometheus découvre chaque réplica, cAdvisor et node-exporter sur chaque nœud) supervisent tous les services et conteneurs de Theia, avec les mêmes tableaux de bord et alertes.

| Composant | Rôle |
|---|---|
| **Prometheus** | métriques `mam_*` de l'API, de l'indexer, du transcoder, de search-sync et de l'ingest (`METRICS_PORT=9100`, jamais publié) ; règles d'alerte ; rétention `PROMETHEUS_RETENTION` (15 j) et `PROMETHEUS_RETENTION_SIZE` (2 Go) |
| **cAdvisor** (≥ 0.54, nécessaire avec le stockage containerd de Docker 29) | CPU, mémoire, limites, réseau, E/S et OOM de chaque conteneur du projet `mam` et des conteneurs FFmpeg dédiés (`pod="ffmpeg-job"`) |
| **node-exporter** | CPU, mémoire et disques de chaque hôte ; séries et alertes de disque nommées par nœud (`nodename` : nom d'hôte du nœud en Swarm, `hote-mam` en Compose), jamais par l'adresse interne de l'exporter (`10.0.x.y:9100` en Swarm) |
| exporters **Redis**, **Elasticsearch**, **PostgreSQL** ; métriques **MinIO** | dépendances, avec des comptes en lecture ou supervision seule (`mam-es-monitor`, `mam_monitor` membre de `pg_monitor`) |
| **Alertmanager** | aucune notification par défaut : les alertes s'affichent dans Grafana |
| **Jaeger** | traces OpenTelemetry (`OTEL_SAMPLE_RATIO`, 20 % par défaut), consultées dans Grafana |
| **Grafana** | 10 tableaux de bord provisionnés (dossier Theia, dont « Theia — Médiathèque » et « Theia — Logs »), sources Prometheus, Alertmanager, Loki (logs) et Jaeger |

```bash
# 1. .env : GRAFANA_ADMIN_USER, ES_MONITOR_PASSWORD, PG_MONITOR_PASSWORD (openssl rand -hex 24) ; mot de passe administrateur
#    Grafana dans secrets/grafana_admin_password (scripts/install.sh le demande : saisie masquée et confirmée) ;
#    COMPOSE_FILE=docker-compose.yml:docker-compose.logs.yml:docker-compose.monitoring.yml[:override]
docker compose --profile setup run --rm observability-setup   # comptes de supervision (idempotent)
docker compose up -d                                         # puis http://localhost:3000, compte « admin »
```

- **Accès** : Grafana est publié sur la boucle locale (`127.0.0.1:3000`). Pour un accès réseau, ajouter dans un override serveur `grafana: {ports: !override ["0.0.0.0:3000:3000"]}`, sans exposition à Internet (pas de TLS). Prometheus (`127.0.0.1:9090`), Alertmanager, Jaeger et les exporters restent internes. Administrateur : nom `GRAFANA_ADMIN_USER` et mot de passe choisis à l'installation (saisie masquée et confirmée ; `--grafana-password-file` sans terminal), le mot de passe étant stocké dans `secrets/grafana_admin_password` (non versionné, jamais dans `.env` ni dans l'environnement des conteneurs) ; changement : `scripts/install.sh --reset-grafana-credentials` ; créer des comptes nominatifs dans Grafana.
- **Tableaux de bord** : vue d'ensemble, conteneurs et hôte, API, files et workers, FFmpeg (proxys H.264, vignettes, pivot, conteneurs dédiés actifs et places réservées, 12 au plus), indexation, recherche et stockages, ingest (SRT et **MXL**), Redis/Elasticsearch/PostgreSQL/MinIO, logs, **médiathèque**.
- **Médiathèque** (`mam-catalog`, indicateurs métier) : nombre de médias (indexés, à indexer, en échec), volume et durée cumulés ; évolution du nombre de médias (historique Prometheus) et médias créés par jour sur 30 jours (d'après la base) ; répartition par **codec** (piste principale ; filtre Type de média), **format** de conteneur, type et statut, en nombre et en pourcentage ; classes de **résolution** (SD ≤ 576, HD 720, Full HD 1080, QHD 1440, UHD 2160) et tranches de **durée**. Métriques `mam_catalog_*` calculées par l'API depuis PostgreSQL (agrégation SQL) toutes les `METRICS_CATALOG_TTL` secondes (300) ; codecs limités aux 15 premiers par type et formats aux 12 premiers (reste : « autre »). Alertes `MamAssetsFailedRising` (plus de `mam:threshold:assets_failed_1h` nouveaux échecs en 1 h) et `MamCatalogStale` (indicateurs non recalculés depuis 15 min).
- **Conteneurs et nœuds** (`mam-containers`) : filtre **Service** ; indicateurs clés (conteneurs en marche, CPU et mémoire utilisés, conteneurs au-delà de 80 % de leur limite mémoire, démarrages récents, OOM sur 24 h) ; dix plus gros consommateurs (CPU, mémoire, part de la limite) ; tendances CPU, mémoire, réseau, disque ; nœuds : charge par cœur, CPU, mémoire, disque libre et prévision à 24 h. Ils sont générés par `deploy/monitoring/build_dashboards.py` : ne pas les modifier à la main.
- **Liens** : depuis un service, on ouvre ses logs (Grafana Explore ou tableau de bord « Theia — Logs ») et ses traces (Grafana Explore, source Jaeger) ; depuis un log, sa trace (`trace_id`) ; depuis une trace, ses logs.
- **MXL** (section du tableau Ingest, filtre Domaine MXL) : flux actifs, interrompus et arrêtés, aperçus « Regarder en direct » ouverts, âge des mesures du service d'ingest ; par flux : débit non compressé, écart de cadence mesurée / nominale (seuils ±2 / ±5 %), latence (mxl-info) et âge de la dernière écriture (rouge au-delà de 3 s). Métriques `mam_mxl_*` calculées par l'API à la collecte, à partir des définitions des flux et des mesures que le service d'ingest publie déjà toutes les 5 s (aucune mesure de plus) ; séries par flux seulement pour les flux qui ont un écrivain (64 au plus). Alertes `MamMxlFlowInterrupted` (flux interrompu depuis 1 min) et `MamMxlCadenceDeviation` (écart de cadence au-delà de `mam:threshold:mxl_cadence_deviation_ratio`, 5 %, pendant 2 min).
- **Organisation** : la vue d'ensemble suit l'ordre de lecture d'un incident — état et disponibilité, erreurs, performances et retards, ressources (CPU, mémoire, disque des nœuds, conteneurs proches de leur limite mémoire), activité, puis les dernières erreurs ; les autres tableaux détaillent chaque domaine. Chaque panneau a une description (survol du « i » : ce qu'il montre et quand s'inquiéter), une unité, et des seuils là où ils ont un sens (latence : orange 1 s, rouge 2,5 s ; CPU des nœuds : 85 / 95 % ; disque et mémoire libres : 20 / 10 % ; tas JVM : 75 / 90 %…).
- **Zéros** : les séries attendues (tâches par file et issue, jobs FFmpeg par type et issue, dérivés par type et statut, scans, finalisations d'ingest, états des stockages et des scans, retards par type de dérivé) sont publiées à 0 dès le démarrage, et les panneaux de comptes affichent 0 au lieu de « No data » tant que rien ne s'est produit. Les dérivés comptés (`mam_derivatives`) excluent les jobs retirés de la page Jobs (« Supprimer le job ») : les panneaux « Dérivés en échec » baissent dès la collecte suivante et retombent à 0. Restent vides par nature : « Ancienneté du dernier scan » sans stockage configuré, et les durées (p50/p95) tant qu'aucun traitement n'a eu lieu.
- **Validation sur la pile** : `python3 deploy/monitoring/build_dashboards.py --live http://127.0.0.1:9090` (sur le serveur) exécute chacune des requêtes : échec si Prometheus la refuse ou si une métrique d'exporter n'existe pas ; requêtes sans donnée et métriques de Theia pas encore émises signalées.
- **Limites connues** : les métriques réseau de node-exporter sont celles de son conteneur ; le trafic par conteneur vient de cAdvisor. Docker Compose ne compte pas les redémarrages : le tableau montre les conteneurs démarrés récemment. Les requêtes SQL n'apparaissent pas dans les traces (instrumentation SQLAlchemy incompatible avec SQLAlchemy 2.1 jusqu'à sa prochaine version publiée ; simple information au démarrage, `event=tracing_sql_disabled`, sans action requise). Jaeger garde au plus 20 000 traces, en mémoire (perdues à son redémarrage). Le lanceur FFmpeg et le service de montage n'exposent pas de métriques : leur état se lit dans « Conteneurs en marche » et dans leurs logs. MinIO n'a pas de compteur d'erreurs S3 global : le panneau montre les requêtes refusées. L'exporter Elasticsearch ne collecte pas les alias d'index (`--no-es.aliases`, inutiles aux tableaux de bord et non autorisés pour son compte).
- **Ressources** : environ 1 Go de mémoire au total (Prometheus 512 Mo, Grafana 384 Mo, Jaeger 384 Mo, cAdvisor 192 Mo, exporters 64 à 96 Mo), ajustable avec les variables `*_MEMORY`.
- ⚠ cAdvisor est privilégié et node-exporter lit le système de fichiers de l'hôte en lecture seule : ce sont des images officielles et aucun de leurs ports n'est publié.

<a id="supervision-alertes"></a>
### Alertes

28 alertes (`deploy/monitoring/rules/`, communes à Swarm et Compose) : service ou dépendance injoignable, conteneur arrêté, Elasticsearch rouge, erreurs 5xx et latence de l'API, tâches abandonnées, bloquées ou en retard, échecs FFmpeg, retards d'indexation, de transcodage, de pivot ou de synchronisation, stockage en erreur, CPU ou mémoire saturés, manque de mémoire (OOM), redémarrages en boucle, disque de l'hôte presque plein, Redis et tas JVM d'Elasticsearch, flux MXL interrompu ou de cadence anormale. Chaque alerte indique le tableau de bord concerné et une requête de logs.

- **Consultation** : Grafana → Alertes (liste filtrée par `component=mam`), annotations rouges « Alertes Theia » sur les tableaux de bord (désactivées par défaut : bouton en haut de chaque tableau pour les afficher), mise en sourdine depuis la source Alertmanager.
- **Seuils** : sur le serveur, `PROMETHEUS_RULES_DIR=~/mam-rules` (copie de `deploy/monitoring/rules`), modifier `mam-thresholds.yml`, puis `docker compose up -d prometheus`. Supprimer un seuil désactive l'alerte correspondante.
- **Notifications** : copier `deploy/monitoring/alertmanager.yml` hors du dépôt, y déclarer un récepteur (e-mail, webhook…), l'indiquer par `scripts/install.sh --set ALERTMANAGER_CONFIG=<fichier>` (Swarm : `MAM_ALERTMANAGER_CONFIG` dans `production.env`), puis `docker compose up -d alertmanager`. Les secrets des récepteurs ne vont jamais dans Git.
- **Tests** : `tests/test_monitoring.py` vérifie que les tableaux générés sont à jour, que les cibles Swarm et Compose portent les mêmes étiquettes et que chaque requête porte sur une métrique réellement exposée (liste relevée sur la pile déployée : `tests/fixtures/compose_exporter_metrics.txt`). Il vérifie aussi les cibles Prometheus, l'absence de secrets en clair et l'absence de port publié hors de la boucle locale.
