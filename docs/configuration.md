# Configuration

[← Retour au README](../README.md)

Toutes les variables d'environnement, rangées par thème. La plupart des réglages courants se font sans elles, dans l'interface (**Paramètres**).

## Changer une valeur

**Ne pas éditer `.env` à la main** : le script vérifie la valeur et redémarre ce qu'il faut.

```bash
scripts/install.sh --settings                          # réglages et valeurs actuelles
scripts/install.sh --set PROXY_MAX_HEIGHT=720          # changer une valeur
scripts/install.sh                                     # revoir les réglages courants, question par question
```

Les secrets ont leur propre procédure ([installation.md](installation.md#secrets)). Ils ne sont jamais versionnés.

## Variables d'environnement

### Adresses et environnement

| Variable | Défaut | Rôle |
|---|---|---|
| `MAM_PUBLIC_URL` | selon l'installation | adresse de Theia vue de l'extérieur (webhooks, rappels des workflows) |
| `MAM_ENV` | `development` | nom inscrit dans les logs ; `production` en production |
| `MAM_SECRET_KEY` | générée | clé qui chiffre les secrets enregistrés et signe les adresses. **À sauvegarder à part** ([installation.md](installation.md#cle-des-secrets)) |
| `API_DOCS_ENABLED` | `true` | `/docs` et `/openapi.json` |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Swarm : adresses dont l'API croit `X-Forwarded-For` ; en production, le réseau `MAM_BACKEND_SUBNET` |
| `LOG_LEVEL` | `INFO` | niveau de détail des logs |
| `LOG_FORMAT` | `json` | `text` : format lisible, en local |

### Comptes et sessions

| Variable | Défaut | Rôle |
|---|---|---|
| `SESSION_TTL_SECONDS` | `43200` | durée maximale d'une session (12 h) |
| `SESSION_IDLE_SECONDS` | `3600` | inactivité qui ferme la session |
| `MEDIA_TOKEN_TTL_SECONDS` | `3600` | durée d'un jeton de lecture dans le navigateur |
| `PASSWORD_MIN_LENGTH` | `12` | longueur minimale d'un mot de passe |
| `LOGIN_MAX_FAILURES_ACCOUNT` | `5` | échecs par compte depuis une même IP |
| `LOGIN_MAX_FAILURES_IP` | `20` | échecs par IP |
| `LOGIN_WINDOW_SECONDS` | `900` | durée du comptage et du blocage |
| `API_TOKEN_MAX_DAYS` | `365` | durée maximale d'un token d'API (réglable à la baisse) |
| `API_TOKEN_MAX_PER_USER` | `20` | tokens actifs par personne |
| `MAM_NEW_USER_PASSWORD` | — | mot de passe pour `create-user` sans terminal ; ne pas laisser dans `.env` |

### Espace et dépôts

| Variable | Défaut | Rôle |
|---|---|---|
| `MAX_UPLOAD_BYTES` | 2 Go | taille maximale d'un fichier envoyé (Déposer, nouvelle version, panneaux Adobe, API) ; sans effet sur les stockages et l'ingest |
| `MINIO_DATA_DIR` | volume Docker | dossier des médias, sur un disque séparé (appartient à l'utilisateur 65532) |
| `MINIO_MAX_SIZE` | `0` | espace maximal des médias, par exemple `500g` ; 0 : sans limite. À la limite, les nouveaux dépôts sont refusés (507) ; alerte à 80 % |
| `S3_ENDPOINT_URL`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_BUCKET`, `S3_REGION` | MinIO fourni | stockage objet |

### Conservation

0 veut dire « sans limite ».

| Variable | Défaut | Rôle |
|---|---|---|
| `JOBS_RETENTION_DAYS` | `30` | jobs terminés. **Paramètres → Suppression des jobs** l'emporte une fois enregistré |
| `AUDIT_RETENTION_DAYS` | `90` | journal d'audit, en base et dans Loki |
| `LOGS_RETENTION_DAYS` | `7` | autres logs dans Loki |

### API

| Variable | Défaut | Rôle |
|---|---|---|
| `API_WORKERS` | `2` | processus de l'API |
| `API_MAX_CONCURRENCY` | `0` | requêtes en même temps par processus ; 0 : autant que de connexions à la base |
| `API_QUEUE_TIMEOUT` | `10` | attente (s) avant de répondre 503 « service momentanément saturé » |

### Base de données

| Variable | Défaut | Rôle |
|---|---|---|
| `DATABASE_URL` | — | adresse de PostgreSQL |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | — | création de la base |
| `DB_POOL_SIZE` | `5` | connexions gardées ouvertes par processus |
| `DB_MAX_OVERFLOW` | `10` | connexions en plus pendant une pointe |
| `DB_POOL_TIMEOUT` | `10` | attente (s) d'une connexion libre |
| `POSTGRES_MAX_CONNECTIONS` | `200` | doit dépasser « processus × (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`) » ; l'installation Swarm le vérifie |
| `POSTGRES_SHARED_BUFFERS`, `POSTGRES_EFFECTIVE_CACHE_SIZE` | `128MB`, `4GB` | mémoire ; calculée par `scripts/install.sh --pg-memory` |
| `POSTGRES_WAL_KEEP` | `2GB` | Swarm : journaux gardés au plus pour une réplique coupée ; au-delà, elle est recopiée en entier |
| `POSTGRES_REPLICA` | `auto` | Swarm : réplique sur un worker ; `off` : sans ([deployment.md](deployment.md#réplique-de-postgresql)) |
| `DB_REPLICA_HOST` | — | posé par `scripts/swarm.sh deploy` : ne pas le régler |
| `DB_BACKUP_HOST_ROOT` | `/srv/DB_PGSQL` | dossier des sauvegardes locales (sous-dossier `BACKUP`) |

### Recherche

| Variable | Défaut | Rôle |
|---|---|---|
| `SEARCH_BACKEND` | `elasticsearch` | `postgres` : ne pas utiliser Elasticsearch |
| `ES_URL`, `ES_USERNAME`, `ES_PASSWORD` | — | accès à Elasticsearch |
| `ES_JAVA_OPTS`, `ES_MEMORY` | — | mémoire ; le tas Java ne dépasse pas la moitié de la limite |
| `ES_SEARCH_TIMEOUT_MS` | `2000` | délai avant de chercher dans PostgreSQL |
| `SEARCH_ES_RETRY_AFTER_SECONDS` | `30` | après une panne, attente avant de réessayer Elasticsearch |
| `ES_TIMEOUT_SECONDS` | `5` | délai des autres requêtes |
| `ES_INDEX_ALIAS` | `mam-assets` | nom de l'index |
| `ES_SHARDS`, `ES_REPLICAS` | `1`, `0` | à la création de l'index |
| `SYNC_BATCH_SIZE`, `SYNC_POLL_INTERVAL_SECONDS` | `200`, `2` | rythme de la synchronisation |

### File de tâches

| Variable | Défaut | Rôle |
|---|---|---|
| `REDIS_URL` | — | adresse de Valkey ou Redis |
| `REDIS_MAXMEMORY` | `256mb` | mémoire maximale |
| `TASK_MAX_RETRIES` | `3` | essais avant abandon |
| `TASK_VISIBILITY_TIMEOUT` | `180` | délai (s) avant de reprendre la tâche d'un worker muet |
| `TASK_DEDUP_TTL` | `86400` | durée du verrou anti-doublon |
| `RECONCILE_INTERVAL_SECONDS` | `60` | rythme du rattrapage des tâches perdues |
| `RECONCILE_STALE_SECONDS` | `180` | ancienneté à partir de laquelle un élément est rattrapé |

### Conteneurs FFmpeg

Explications : [media-processing.md](media-processing.md#jobs-ffmpeg-en-conteneurs-dédiés).

| Variable | Défaut | Rôle |
|---|---|---|
| `FFMPEG_MAX_CONTAINERS` | `4` | places sur le processeur ; 24 au plus par serveur, places GPU comprises ; total des workers en Swarm |
| `FFMPEG_MAX_GPU_CONTAINERS` | `0` | places en plus pour la carte NVIDIA ; 6 par l'installation s'il y en a une, 10 au plus, par worker ; réduites si la mémoire ne suffit pas ([détail](media-processing.md#conteneur-cpu-ou-conteneur-gpu--la-différence)) |
| `FFMPEG_CONTAINER_CPUS` | `1` | cœurs par conteneur ; calculé à l'installation |
| `FFMPEG_CONTAINER_CPUS_BURST` | `2` | cœurs qu'un job peut prendre s'ils sont libres |
| `FFMPEG_CONTAINER_MEMORY` | `768m` | mémoire par conteneur |
| `FFMPEG_CONTAINER_MEMORY_GPU` | `1536m` | mémoire d'une transcription |
| `FFMPEG_CONTAINER_CPUS_LARGE`, `FFMPEG_CONTAINER_MEMORY_LARGE` | `2`, `3g` | grand conteneur (4K sur processeur) |
| `FFMPEG_CONTAINER_PIDS` | `128` | processus par conteneur |
| `FFMPEG_TIMEOUT_SECONDS` | `600` | durée maximale d'une vignette |
| `FFMPEG_IDLE_TIMEOUT_SECONDS` | `300` | un job long est arrêté s'il n'avance plus pendant ce temps |
| `FFMPEG_MAX_JOB_SECONDS` | `86400` | plafond de sécurité d'un job long (24 h) |
| `FFPROBE_TIMEOUT_SECONDS` | `60` | durée maximale d'une analyse |
| `FFMPEG_THREADS`, `FFMPEG_CONCURRENCY` | `2`, `1` | fils par processus ; jobs par transcoder sans conteneurs dédiés |
| `FFMPEG_LIVE_MAX` | — | places au plus pour les directs |
| `FFMPEG_RUNNER` | `docker` | `local` : sans conteneurs dédiés |
| `LAUNCHER_TOKEN`, `DOCKER_GID` | générés | accès au lanceur et au socket Docker |
| `FFMPEG_JOB_LABEL` | `mam.ffmpeg-job` | à changer pour une seconde pile Theia sur la même machine |

### Carte NVIDIA

`auto` : utilisée seulement si un essai réel réussit. `off` : jamais.

| Variable | Défaut | Rôle |
|---|---|---|
| `FFMPEG_NVENC` | `auto` | encodage et décodage vidéo |
| `FFMPEG_OPENCL` | `auto` | analyse EBU R 103 |
| `FFMPEG_WHISPER_GPU` | `auto` | transcription ; sans carte, la brique échoue |
| `FFMPEG_NVENC_CHECK_SECONDS`, `FFMPEG_OPENCL_CHECK_SECONDS`, `FFMPEG_WHISPER_GPU_CHECK_SECONDS` | `300` | durée de validité d'un essai |

### Proxys, vignettes, pivot et envois

| Variable | Défaut | Rôle |
|---|---|---|
| `PROXY_MAX_HEIGHT` | `576` | hauteur du proxy, de 144 à 1080 |
| `PROXY_PRESET` | `ultrafast` | `veryfast` ou `medium` : meilleure image, plus lent. Les proxys existants ne changent pas |
| `PROXY_CRF` | `28` | qualité ; plus bas : meilleure |
| `PROXY_AUDIO_BITRATE` | `128k` | son |
| `PROXY_VIDEO_CODEC` | `libx264` | seule valeur permise |
| `PROXY_MIN_FREE_BYTES` | 1 Go | espace toujours gardé libre |
| `THUMBNAIL_WIDTH` | `320` | largeur de la vignette |
| `MAX_DERIVATIVE_BYTES` | 200 Mo | taille maximale d'une vignette |
| `PIVOT_MAX_BYTES`, `PIVOT_MIN_FREE_BYTES` | 20 Gio, 5 Gio | taille maximale d'un pivot, espace à préserver |
| `SEND_CONCURRENCY` | `2` | envois « Send to » en même temps |
| `PAD_QC_FPS` | `1` | images analysées par seconde ; **Paramètres → Contrôle PAD** l'emporte |

### Workflows

Voir [workflows.md](workflows.md#réglages).

### Ingest

| Variable | Défaut | Rôle |
|---|---|---|
| `INGEST_PORT_MIN`, `INGEST_PORT_MAX` | `9000`, `9003` | ports UDP d'écoute (SRT) |
| `INGEST_RTMP_PORT_MIN`, `INGEST_RTMP_PORT_MAX` | `1935`, `1938` | ports TCP d'écoute (RTMP et RTMPS) |
| `INGEST_TLS_CERT`, `INGEST_TLS_KEY` | secrets du Swarm en HTTPS | certificat et clé PEM pour RTMPS, chemins dans le conteneur `ingest` |
| `INGEST_BIND` | `127.0.0.1` | adresse publiée ; `0.0.0.0` pour recevoir du réseau |
| `MOS_BIND` | `127.0.0.1` | Compose : adresse publiée pour la rédaction (MOS, ports 10540 et 10541) ; `0.0.0.0` pour recevoir du réseau |
| `INGEST_PUBLIC_HOST` | — | adresse montrée aux émetteurs |
| `INGEST_MAX_DURATION_SECONDS` | `43200` | durée maximale d'un enregistrement (12 h) |
| `INGEST_MAX_BYTES` | `0` | taille maximale ; 0 : sans limite |
| `INGEST_MIN_FREE_BYTES` | 2 Gio | espace à préserver |
| `LIVE_PROXY_ENABLED` | `true` | proxy pendant la réception |
| `LIVE_PROXY_IDLE_SECONDS` | `20` | silence qui termine ce proxy |
| `MXL_DOMAIN` | `/dev/shm/mxl` | racine MXL sur l'hôte (`--mxl-domain`) |
| `ASPERA_DIR` | — | dossier du client IBM Aspera sur l'hôte, pour [livrer par Aspera](workflows.md#aspera) |

### Stockages SMB/NFS

| Variable | Défaut | Rôle |
|---|---|---|
| `MOUNTER_TOKEN` | généré | accès au service de montage |
| `STORAGE_HOST_ROOT` | `./storages` | dossier des montages sur l'hôte |
| `STORAGE_STABLE_SECONDS` | `60` | un fichier est indexé s'il n'a pas changé pendant ce temps |
| `STORAGE_MEDIA_EXTENSIONS` | — | extensions indexées |
| `STORAGE_SCAN_MAX_FILES` | `100000` | fichiers par scan |
| `STORAGE_SCAN_WORKERS` | `8` | dossiers lus en parallèle |
| `STORAGE_MAX_STORAGES` | `20` | nombre de stockages |

### Limites de processeur et de mémoire

`<SERVICE>_CPUS` et `<SERVICE>_MEMORY` limitent chaque service.

| Variable | Défaut | Rôle |
|---|---|---|
| `TRANSCODER_CPUS`, `TRANSCODER_MEMORY` | 2 (Swarm : 1), 1536M | ne pas descendre la mémoire sous cette valeur |
| `INGEST_CPUS`, `INGEST_MEMORY` | `1`, `512M` ; avec MXL : `4`, `2G` | réception des directs |
| `INDEXER_CPUS`, `INDEXER_MEMORY` | `0.5`, `256m` |  |
| `WORKFLOW_CPUS`, `WORKFLOW_MEMORY` | `0.25`, `384M` |  |
| `DB_BACKUP_CPUS`, `DB_BACKUP_MEMORY` | `0.5`, `256M` |  |
| `GUARDIAN_CPUS`, `GUARDIAN_MEMORY` | `0.5`, `256M` |  |
| `POSTGRES_CPUS`, `MINIO_CPUS`, `ES_CPUS` | `1` | Swarm |
| `SEARCH_SYNC_CPUS`, `API_MEMORY`, `POSTGRES_MEMORY`, `MINIO_MEMORY`, `REDIS_MEMORY`, `SEARCH_SYNC_MEMORY` | — | mémoire des autres services |

### Supervision

| Variable | Défaut | Rôle |
|---|---|---|
| `ALERTMANAGER_URL` | `http://alertmanager:9093` | lue par les alertes de Paramètres → Notifications |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | posée par la supervision | envoi des traces ; vide : pas de traces |
| `OTEL_SAMPLE_RATIO` | `0.2` | part des demandes tracées |
| `METRICS_ADDR`, `METRICS_PORT` | `0.0.0.0`, 9100 | écoute des métriques (port jamais publié) |

### Réglages rarement utiles

Les valeurs par défaut conviennent presque toujours.

| Variable | Défaut | Rôle |
|---|---|---|
| `LDAP_POLL_SECONDS`, `LDAP_TIMEOUT_SECONDS` | `30`, `10` | recherche d'une synchronisation à lancer ; délai de réponse de l'annuaire |
| `STORAGE_POLL_SECONDS` | `10` | vérification des montages SMB/NFS |
| `INGEST_POLL_SECONDS` | `3` | prise en compte d'un enregistrement demandé |
| `MXL_X264_PRESET`, `MXL_X264_QUANTIZER` | `veryfast`, `20` | vitesse et qualité des enregistrements MXL |
| `HTTPS_ROUTER_RULE` | posée par l'installation en production | rend possible **Paramètres → Connexions → HTTPS** |
| `GRAFANA_PUBLIC_URL`, `TRAEFIK_PUBLIC_URL` | posées par l'installation | adresses des liens de **Paramètres → Outils** |
| `GRAFANA_PORT`, `GRAFANA_IP_PORT`, `TRAEFIK_IP_PORT` | posées par l'installation | les mêmes liens quand Theia est ouvert par adresse IP |

### Variables internes

Posées par les fichiers de déploiement : **ne pas les modifier**.

| Variable | Défaut | Rôle |
|---|---|---|
| `LAUNCHER_URL`, `LAUNCHER_SOCKET`, `LAUNCHER_EAGER` | — | lien entre transcoder et lanceur |
| `MAM_NODE`, `TRANSCODER_LIVE` | — | rôle de chaque nœud FFmpeg |
| `MOUNTER_PRIMARY`, `MOUNTER_NODE`, `MOUNTER_ROLE`, `MOUNTER_PEER_URL`, `MOUNTER_PEER_TOKEN`, `MOUNTER_EAGER` | — | montage sur plusieurs nœuds |
| `MXL_DOMAINS`, `MXL_CATALOG` | — | lecture des flux MXL |
| `INGEST_WORK_ROOT` | `/ingest` | dossier de réception |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `OTEL_SERVICE_NAME` | — | variantes standard d'OpenTelemetry |
| `BMX_BIN_DIR` | — | outils bmx, en développement hors image |

## Lancer en local (Docker Compose)

```bash
cp .env.example .env            # puis changer les mots de passe
docker compose up --build
docker compose logs -f indexer transcoder
```

L'interface est sur `http://localhost:8000/`, la console MinIO sur `http://localhost:9001`. Pour un vrai serveur, suivre
[installation.md](installation.md) ; le rôle de chaque service est dans [services.md](services.md).

### Redémarrage du serveur

Rien à faire : Docker relance tous les services s'il démarre lui-même avec le serveur (`sudo systemctl enable docker`, vérifié par l'installation). Compter 1 à
2 min, le temps que la base réponde. Les jobs interrompus sont repris et les stockages remontés. Un service arrêté volontairement reste arrêté.

Vérifier : `docker compose ps`, puis `curl -fsS http://IP_DU_SERVEUR:8000/ready`.

### Journaux des conteneurs

Chaque conteneur garde au plus 3 fichiers de 50 Mo. L'historique complet est dans Loki ([observability.md](observability.md#logs)).

## Performances et images

Mesures avant/après sur 10 000 médias (pile jetable, détails et méthode : [scripts/bench/RESULTS.md](../scripts/bench/RESULTS.md)) :

| | Avant | Après |
|---|---|---|
| Liste des jobs (8 clients) | 17,9 req/s, p99 1,3 s | 58,0 req/s, p99 0,27 s |
| Indexation d'un fichier de 1 Go | 11,25 s + copie de 1 Go | 0,12 s, sans copie (ffprobe lit l'original en place) |

Mesures du 2026-12-19 (10 000 médias, 8 clients) :

| | Avant | Après |
|---|---|---|
| Liste des jobs (page de 50) | 63 requêtes SQL, 8,4 req/s | 13 requêtes, 14,3 req/s (ID court chargé avec la page) |
| PostgreSQL 16 + Redis 7.4 → PostgreSQL 18 + Valkey 9 | — | aucune régression ; liste des jobs +10 % ; file de tâches identique (≈ 250 tâches/s) |
| Droits sur tous les dossiers, 500 dossiers / 2 000 dossiers | 12,2 ms / 36,4 ms | 0,8 ms / 0,8 ms (cache des droits) |
| Recherche, 2 000 dossiers et 200 comptes | 12,1 req/s | 40,1 req/s |
| Liste d'un dossier, 2 000 dossiers et 200 comptes | 13,2 req/s | 58,6 req/s |
| Arborescence rechargée sans changement, 2 000 dossiers | 11,6 req/s, 427 Ko | 210 req/s, 0 octet (ETag, réponse 304) |
| Taille de l'arborescence transférée (2 000 dossiers) | 427 Ko | 59 Ko (gzip) |

Images (Dockerfile multi-étapes, utilisateur 10001, sans pip) : `runtime` (API, search-sync, lanceur ; 0,45 Go), `media`
(indexer, transcoder, ingest, jobs FFmpeg ; 4,1 Go avec Whisper et CUDA), `mounter` (storage-mounter ; 0,5 Go), et `media-mxl` avec MXL (1,4 Go). Compose choisit la cible de chaque
service ; Swarm utilise les mêmes cibles (`scripts/swarm.sh build` : `mam-runtime`, `mam-media`, `mam-mounter`).
Outils de mesure : `scripts/bench/`.
