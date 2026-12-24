# Configuration et exploitation

[← Retour au README](../README.md)

Variables d'environnement, lancement local avec Docker Compose, redémarrage du serveur et performances.
Installation pas à pas sur un serveur : [installation.md](installation.md).

## Variables d'environnement

**Pour changer une valeur, ne pas éditer `.env`** : relancer `scripts/install.sh` (il propose les réglages courants
au lancement), ou `scripts/install.sh --set CLÉ=VALEUR` ; liste et valeurs actuelles : `scripts/install.sh
--settings` ([installation.md](installation.md), « Modifier un réglage sans éditer `.env` »). Les secrets suivent
leur propre procédure de rotation.

| Variable | Rôle |
|---|---|
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | initialisation du conteneur PostgreSQL |
| `DATABASE_URL` | URL SQLAlchemy (`postgresql+psycopg://…`) |
| `DB_POOL_SIZE` | connexions PostgreSQL gardées ouvertes par processus (défaut 5) |
| `DB_MAX_OVERFLOW` | connexions supplémentaires par processus en pointe, refermées ensuite (défaut 10) |
| `DB_POOL_TIMEOUT` | attente maximale (s) d'une connexion libre du pool ; au-delà, l'API répond **503** « service momentanément saturé » avec `Retry-After: 2` au lieu de bloquer (défaut 10) |
| `API_MAX_CONCURRENCY` | requêtes traitées en même temps par processus de l'API (contrôle d'admission) ; `0` (défaut) = `DB_POOL_SIZE + DB_MAX_OVERFLOW`, ce qui garantit une connexion à chaque requête admise et évite l'interblocage pool de threads ↔ pool de connexions constaté sous charge. Non comptés : `/health`, `/metrics`, interface, documentation, dépôts multipart |
| `API_QUEUE_TIMEOUT` | attente maximale (s) d'une place quand l'API est à `API_MAX_CONCURRENCY` ; au-delà : **503** avec `Retry-After: 2` (défaut 10) |
| `POSTGRES_MAX_CONNECTIONS` | limite de connexions du serveur PostgreSQL (défaut 200 ; redémarre PostgreSQL au déploiement suivant si elle change). Pire cas : processus × (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`), où processus = réplicas de l'API × `API_WORKERS` + indexer + transcoders + search-sync + ingest + services de montage + exporter. Exemple par défaut (2 réplicas × 2 processus + 7) : 11 × 15 = 165 ≤ 200. `scripts/install.sh --swarm` avertit si le pire cas dépasse la limite |
| `POSTGRES_REPLICA` | Swarm : `auto` (défaut) place une réplique de PostgreSQL sur un worker, `off` s'en passe ([déploiement](deployment.md#réplique-de-postgresql)) |
| `DB_REPLICA_HOST` | adresse de la seconde base, donnée par `scripts/swarm.sh deploy` ; ne pas la régler à la main |
| `REDIS_URL` | cache et file de tâches |
| `S3_ENDPOINT_URL` / `S3_ACCESS_KEY` / `S3_SECRET_KEY` / `S3_BUCKET` / `S3_REGION` | stockage objet (MinIO) ; le bucket est créé au premier import s'il n'existe pas |
| `MAX_UPLOAD_BYTES` | taille maximale d'un import (défaut 524288000 = 500 Mo) |
| `MINIO_DATA_DIR` | dossier de l'hôte des médias MinIO, sur un disque séparé (vide : volume Docker `mam_miniodata`). Réglé par `scripts/install.sh`, qui détecte un disque séparé et le propose (`--minio-dir`). Le dossier appartient à l'utilisateur 65532 de MinIO. Swarm : dossier du nœud data |
| `MINIO_MAX_SIZE` | espace maximal des médias dans MinIO, ex. `500g` ou `2t` (défaut `0` : sans limite). Le volume occupé compte les originaux déposés ou reçus, les anciennes versions et les dérivés ; les médias indexés sur un stockage SMB/NFS n'en font pas partie. À la limite, les nouveaux dépôts, versions et enregistrements d'ingest vers MinIO sont refusés avec un message clair (HTTP 507 ; « REC impossible » sur la source), mais les médias déjà acceptés sont traités et un enregistrement en cours va jusqu'au bout. L'alerte `MamObjectStorageNearlyFull` se déclenche à 80 % (`mam_object_storage_used_bytes`, `mam_object_storage_limit_bytes`). Option `scripts/install.sh --minio-max-size` |
| `TASK_MAX_RETRIES` | tentatives par tâche avant abandon (défaut 3) |
| `TASK_VISIBILITY_TIMEOUT` | secondes avant qu'une tâche prise par un worker muet soit reprise (180 par défaut et au plus). Un worker actif repousse l'échéance de ses tâches toutes les 20 s : un traitement plus long (pivot, proxy en direct) n'est pas repris en double |
| `FFPROBE_TIMEOUT_SECONDS` | durée maximale d'un appel ffprobe (défaut 60) ; au-delà la tâche est retentée |
| `FFMPEG_CONCURRENCY` | traitements FFmpeg simultanés par worker transcoder (défaut 1) |
| `FFMPEG_THREADS` | threads par processus FFmpeg (défaut 2) |
| `FFMPEG_TIMEOUT_SECONDS` | durée maximale d'un job FFmpeg **court** (vignette ; défaut 600) ; au-delà la tâche est retentée. Ne s'applique plus aux proxys ni au format pivot |
| `MAX_DERIVATIVE_BYTES` | taille maximale d'une vignette (défaut 209715200 = 200 Mo) ; au-delà, échec définitif. Ne s'applique pas aux proxys |
| `SEND_CONCURRENCY` | envois « Send to » simultanés par réplica du transcoder (défaut 2) ; chaque job FFmpeg/bmx d'un envoi prend une place de la limite globale (12 au plus) |
| `PAD_QC_FPS` | contrôle PAD des niveaux vidéo (EBU R 103) : images analysées par seconde (défaut 1 ; 0 = toutes ; sinon seules les **images clés** sont décodées). Valeur par défaut du réglage **Paramètres → Contrôle PAD**, qui la remplace une fois enregistré (programmes courts : toutes les images si coché). La sonie est toujours mesurée sur tout le programme |
| `BMX_BIN_DIR` | dossier de `raw2bmx` / `mxf2raw` en exécution locale (développement) ; vide : PATH. Inutile dans les images Docker (bmx inclus) |
| `PROXY_MIN_FREE_BYTES` | espace disque toujours gardé libre dans le dossier de travail FFmpeg (défaut 1073741824 = 1 Go). Un proxy n'a pas de taille fixe : il peut utiliser l'espace libre restant. Moins que cette réserve au départ, ou proxy arrêté faute d'espace : échec clair (« espace disque »), aucun fichier partiel publié ; libérer de l'espace puis relancer le job |
| `THUMBNAIL_WIDTH` | largeur maximale de la vignette JPEG (défaut 320) |
| `PROXY_MAX_HEIGHT` / `PROXY_VIDEO_CODEC` / `PROXY_CRF` / `PROXY_PRESET` / `PROXY_AUDIO_BITRATE` | profil du proxy MP4 H.264 (défauts **576 (SD)**, libx264, 28, ultrafast, 128k). `PROXY_PRESET` : `ultrafast` (NVENC p1), le plus rapide, image de visionnage un peu moins fine ou fichier plus gros ; `veryfast` (p3) ou `medium` (p5) pour une meilleure image. Les proxys existants ne changent pas. `PROXY_VIDEO_CODEC` n'accepte que `libx264` (proxys toujours en H.264) et `PROXY_MAX_HEIGHT` est compris entre 144 et 1080 ; une autre valeur empêche le transcoder de démarrer |
| `INDEXER_CPUS` / `INDEXER_MEMORY` | limites Compose du conteneur indexer (défauts 0.5, 256m) |
| `TRANSCODER_CPUS` / `TRANSCODER_MEMORY` | limites de chaque conteneur transcoder (Compose : 2 ; Swarm : 1 ; mémoire 1536M — 512M faisait tuer le transcoder avec 25 jobs de workflow simultanés, et 1G a été atteint au bout de 3 h de charge) |
| `FFMPEG_RUNNER` / `LAUNCHER_TOKEN` / `FFMPEG_MAX_CONTAINERS` / `FFMPEG_MAX_GPU_CONTAINERS` / `FFMPEG_CONTAINER_CPUS` / `FFMPEG_CONTAINER_MEMORY` / `FFMPEG_CONTAINER_PIDS` / `DOCKER_GID` | jobs FFmpeg en conteneurs dédiés, voir « Jobs FFmpeg en conteneurs dédiés » |
| `LAUNCHER_URL` (http://ffmpeg-launcher:8090) / `LAUNCHER_SOCKET` / `MAM_NODE` / `TRANSCODER_LIVE` (1) | Swarm à plusieurs nœuds FFmpeg (posés par `deploy/swarm/stack.yml`) : adresse du lanceur (`unix:///run/mam-launcher/launcher.sock` : celui du même nœud), socket Unix ouvert par le lanceur en plus du port TCP, nom du nœud (limite de conteneurs par nœud ; vide : un seul nœud FFmpeg, comportement inchangé), lecture de la file des proxys en direct (0 sur les nœuds sans ingest) |
| `PIVOT_MAX_BYTES` (20 Gio) / `PIVOT_MIN_FREE_BYTES` (5 Gio) | format pivot : taille maximale d'un fichier pivot, espace disque à préserver ; voir « Format pivot ». |
| `FFMPEG_IDLE_TIMEOUT_SECONDS` (300) / `FFMPEG_MAX_JOB_SECONDS` (86400) | jobs longs (proxy, format pivot) : **aucune durée fixe** ; arrêtés seulement si FFmpeg ne progresse plus (position, images ou taille de sortie) pendant `FFMPEG_IDLE_TIMEOUT_SECONDS`, ou au plafond de sécurité `FFMPEG_MAX_JOB_SECONDS` (24 h). Appliqués par le worker et par le lanceur ; garder l'inactivité au-dessus de la latence de l'encodeur (x264 : ~40 images) |
| `FFMPEG_NVENC` (auto) / `FFMPEG_NVENC_CHECK_SECONDS` (300) | encodage NVIDIA des proxys H.264 : `auto` = NVENC seulement si un encodage d'essai réussit dans un conteneur de job muni du GPU (résultat mis en cache), sinon mode actuel (libx264) ; `off` = toujours le mode actuel. Voir « Accélération NVIDIA (NVENC) » |
| `FFMPEG_OPENCL` (auto) / `FFMPEG_OPENCL_CHECK_SECONDS` (300) | analyse EBU R 103 du contrôle PAD sur GPU NVIDIA par **OpenCL** : `auto` = GPU seulement si une analyse d'essai réelle (résultat vérifié) réussit dans un conteneur de job muni du GPU, sinon CPU ; `off` = toujours le CPU. Le réglage **Paramètres → Contrôle PAD** peut aussi imposer le CPU. Voir docs/media-processing.md, « Contrôle PAD : analyse EBU R 103 sur GPU » |
| `MOUNTER_PRIMARY` (1) / `MOUNTER_NODE` / `MOUNTER_ROLE` (all) / `MOUNTER_PEER_URL` (http://storage-mounter:8091) / `MOUNTER_PEER_TOKEN` | service de montage, Swarm à plusieurs nœuds (posés par `scripts/swarm.sh mounter` et `worker-mounter`) : principal (1, nœud de l'API, reçoit les identifiants SMB) ou secondaire (0, worker, les obtient du principal), nom du nœud (état par nœud dans le menu Stockage ; vide : un seul nœud), rôle affiché (`app`, `media`), adresse du principal, jeton commun aux services de montage (fichier `mounter_peer_token`, jamais un secret Swarm ni une variable de l'API) |
| `MOUNTER_TOKEN` / `STORAGE_HOST_ROOT` (./storages) / `STORAGE_STABLE_SECONDS` (60) / `STORAGE_MEDIA_EXTENSIONS` / `STORAGE_SCAN_MAX_FILES` (100000) / `STORAGE_SCAN_WORKERS` (8) / `STORAGE_MAX_STORAGES` (20) | stockages SMB/NFS : jeton API ↔ service de montage, dossier de l'hôte des montages, stabilité exigée avant indexation (même taille et même date entre deux observations espacées de N s), extensions indexées, limites, dossiers lus en parallèle par scan ; voir « Stockages SMB/NFS » |
| `INGEST_PORT_MIN` / `INGEST_PORT_MAX` (9000–9003) / `INGEST_BIND` (127.0.0.1) / `INGEST_PUBLIC_HOST` / `INGEST_MAX_DURATION_SECONDS` (43200 = 12 h) / `INGEST_MAX_BYTES` (0 = aucune limite de taille) / `INGEST_MIN_FREE_BYTES` (2 Gio) / `INGEST_WORK_ROOT` (/ingest) | ingest SRT : plage de ports UDP d'écoute, adresse publiée, adresse affichée aux émetteurs, limites par enregistrement et espace disque à préserver ; voir « Ingest de flux SRT » |
| `LIVE_PROXY_ENABLED` (true) / `LIVE_PROXY_IDLE_SECONDS` (20) | proxy en cours de création pendant la réception SRT (HLS fMP4 H.264) ; fin du job après ce nombre de secondes sans nouvelle donnée ; voir « Proxy en cours de création » |
| `MAM_ENV` | environnement inscrit dans le champ `environment` de chaque log JSON (défaut `development` ; mettre `production` en production) |
| `LOG_FORMAT` | `json` (défaut, une ligne JSON par événement sur stdout) ou `text` |
| `LOG_LEVEL` | niveau de log (défaut `INFO`) |
| `API_DOCS_ENABLED` | documentation de l'API : Swagger UI (`/docs`) et schéma OpenAPI (`/openapi.json`) ; défaut `true`, `false` les retire (404). Voir « Documentation de l'API » |
| `SESSION_TTL_SECONDS` | durée de vie maximale d'une session (défaut 43200 = 12 h) |
| `SESSION_IDLE_SECONDS` | inactivité au-delà de laquelle la session expire (défaut 3600) |
| `MEDIA_TOKEN_TTL_SECONDS` | durée de validité d'un jeton média (lecture des vignettes, proxys et originaux dans le navigateur ; défaut 3600). L'expiration d'inactivité de la session ne s'applique pas pendant la lecture d'une vidéo |
| `PASSWORD_MIN_LENGTH` | longueur minimale des mots de passe (défaut 12) |
| `LOGIN_MAX_FAILURES_ACCOUNT` / `LOGIN_MAX_FAILURES_IP` | échecs de connexion tolérés par compte depuis une même IP / par IP avant blocage (défauts 5 / 20) ; par compte toutes IP confondues : 10 × `LOGIN_MAX_FAILURES_ACCOUNT` |
| `FORWARDED_ALLOW_IPS` | (Swarm) adresses dont l'API croit `X-Forwarded-For` ; défaut 127.0.0.1, production : sous-réseau de `mam-backend` (`MAM_BACKEND_SUBNET`) |
| `API_TOKEN_MAX_DAYS` | durée de validité maximale d'un token d'API, en jours (défaut 365 = 1 an ; réglable à la baisse, jamais plus de 365) |
| `API_TOKEN_MAX_PER_USER` | nombre maximal de tokens actifs par utilisateur (défaut 20) |
| `LOGIN_WINDOW_SECONDS` | durée de la fenêtre de comptage et du blocage (défaut 900) |
| `MAM_NEW_USER_PASSWORD` | uniquement pour `python -m mam.cli create-user` en mode non interactif ; ne pas laisser dans `.env` |
| `ALERTMANAGER_URL` | adresse d'Alertmanager lue par les alertes de Paramètres → Notifications (`http://alertmanager:9093`) |
| `ES_URL` / `ES_USERNAME` / `ES_PASSWORD` | Elasticsearch ; `ES_PASSWORD` est aussi le mot de passe du compte `elastic` du conteneur |
| `ES_INDEX_ALIAS` | alias de l'index des assets (défaut `mam-assets`) ; l'index réel est `<alias>-v<version du mapping>` |
| `ES_TIMEOUT_SECONDS` | délai des requêtes Elasticsearch (défaut 5) |
| `ES_SHARDS` / `ES_REPLICAS` | à la création de l'index (défauts 1 / 0 ; 1 réplica ou plus en production multi-nœuds) |
| `ES_JAVA_OPTS` / `ES_MEMORY` | tas Java et limite mémoire d'Elasticsearch (Compose : `.env` ; Swarm : `deploy/swarm/<env>.env`) ; tas ≤ 50 % de la limite |
| `POSTGRES_SHARED_BUFFERS` / `POSTGRES_EFFECTIVE_CACHE_SIZE` | mémoire de PostgreSQL (défauts 128MB / 4GB ; `scripts/install.sh --pg-memory` les calcule : 1/4 et 3/4 de la limite) |
| `POSTGRES_CPUS`, `MINIO_CPUS`, `ES_CPUS` | limite de CPU de ces services en Swarm (1 par défaut) |
| `SEARCH_BACKEND` | `elasticsearch` (défaut, repli SQL automatique) ou `postgres` |
| `ES_SEARCH_TIMEOUT_MS` | délai d'une recherche Elasticsearch (défaut 2000) |
| `SEARCH_ES_RETRY_AFTER_SECONDS` | après une panne, durée pendant laquelle la recherche passe directement par SQL (défaut 30) |
| `SYNC_BATCH_SIZE` / `SYNC_POLL_INTERVAL_SECONDS` | lecture de l'outbox par search-sync (défauts 200 / 2 s) |
| `DB_BACKUP_HOST_ROOT` (/srv/DB_PGSQL) | dossier de l'hôte des sauvegardes locales de la base (sous-dossier `BACKUP`) |
| `DB_BACKUP_CPUS` / `DB_BACKUP_MEMORY` | limites du service db-backup en Swarm (0.5 / 256M) |
| `GUARDIAN_CPUS` / `GUARDIAN_MEMORY` | limites du service guardian : guetteur et intégrité des médias (0.5 / 256M) |
| `FFMPEG_JOB_LABEL` | étiquette Docker des conteneurs de jobs (`mam.ffmpeg-job`) ; à changer seulement pour une deuxième pile Theia sur la même machine, sinon chaque lanceur supprime les jobs de l'autre |
| `SEARCH_SYNC_CPUS` / `SEARCH_SYNC_MEMORY` | limites Compose de search-sync |
| `WORKFLOW_CONCURRENCY` / `WORKFLOW_POLL_SECONDS` / `WORKFLOW_MAX_ATTEMPTS` / `WORKFLOW_SEARCH_SECONDS` | moteur de workflows : étapes en parallèle par réplica (défaut 4), attente quand la file d'étapes est vide (défaut 1 s), essais d'une étape en erreur passagère (défaut 3), intervalle d'évaluation des recherches enregistrées (défaut 30 s) ; `WORKFLOW_MEDIA_CONCURRENCY` (service transcoder, défaut 2) : travaux média des workflows en parallèle, exécution la plus ancienne d'abord, plus un fil réservé aux travaux sans FFmpeg (copie, empreinte, sidecar, suppression) ; `WORKFLOW_FILES_DAYS` (défaut : `JOBS_RETENTION_DAYS`) : conservation des fichiers produits par les briques ; [workflows.md](workflows.md#réglages) |
| `WORKFLOW_GROUPING` | encodages qui se suivent et analyses d'un même fichier en un seul passage (défaut 1 ; [détail](workflows.md#passages-regroupés)) |
| `WORKFLOW_SOURCE_CACHE_GB` | sources gardées sur le nœud media entre deux briques, en Gio (défaut 50) |
| `WORKFLOW_CPUS` / `WORKFLOW_MEMORY` | limites du service workflow (défauts 0.25 / 384M ; Swarm : aussi `WORKFLOW_REPLICAS`) |
| `MAM_PUBLIC_URL` | adresse de Theia vue de l'extérieur, pour les adresses de rappel des workflows (`{hook.<nom>}`) : écrite par `scripts/install.sh` (`http://IP:port` ; production Swarm : `https://MAM_HOST`) |
| `FFMPEG_WHISPER_GPU` / `FFMPEG_WHISPER_GPU_CHECK_SECONDS` | transcription Whisper sur GPU NVIDIA (CUDA, cuBLAS intégré à l'image media), **GPU obligatoire** : `auto` (défaut) = vérifiée par une transcription d'essai réelle dans un conteneur de job (`GET /cuda` du lanceur, cache 300 s) ; sans GPU détecté, ou avec `off`, la brique Transcription échoue en donnant la raison (pas de transcription sur CPU) |
| `FFMPEG_CONTAINER_MEMORY_GPU` | mémoire du conteneur de transcription sur GPU (défaut 1536m, demandée par `scripts/install.sh`, CPU d'un conteneur normal) : il compte pour `ceil(1536m / FFMPEG_CONTAINER_MEMORY)` places (2 avec 768m) au lieu de celles d'un grand conteneur |
| `FFMPEG_CONTAINER_CPUS_LARGE` / `FFMPEG_CONTAINER_MEMORY_LARGE` | conteneur de transcription Whisper (défauts 2 / 3g ; `--whisper-memory`) ; les scripts de workflow « avec accès réseau » passent par le service `script-proxy` (réseau interne `mam_script-egress` en Compose, `mam-script-egress` en Swarm) |
| `TASK_DEDUP_TTL` | durée de vie du verrou anti-doublon, en secondes (défaut 86400) ; doit dépasser `TASK_VISIBILITY_TIMEOUT` |
| `RECONCILE_INTERVAL_SECONDS` | intervalle du rattrapage depuis PostgreSQL, exécuté dans l'indexer (60 par défaut et au plus) |
| `AUDIT_RETENTION_DAYS` | durée de conservation, en jours, du **journal d'audit** (défaut 90 ; 0 : sans limite) : en base (page Activité ; purge par l'indexer, une fois par heure) **et** dans Loki (lignes `category="audit"`, compacteur ; les autres logs suivent `LOGS_RETENTION_DAYS`). Loki relit la valeur à son redémarrage |
| `JOBS_RETENTION_DAYS` | valeur de départ de **Paramètres → Suppression des jobs** : une fois ce réglage enregistré dans l'interface, il l'emporte sur la variable. Durée de conservation, en jours, des envois Send to, des scans de stockage et des exécutions de workflows **terminés**, avec leurs travaux média et les fichiers produits par les briques (défaut 30 ; 0 : jamais supprimés). Purge **définitive**, une fois par heure dans l'indexer ; le dernier scan de chaque stockage et les jobs en attente ou en cours ne sont jamais purgés ; les jobs de vignette, proxy, forme d'onde et pivot sont seulement retirés de la page Jobs, leur fichier reste ; le journal d'audit suit `AUDIT_RETENTION_DAYS`. Les fichiers livrés par Send to restent sur leur stockage |
| `RECONCILE_STALE_SECONDS` | ancienneté au-delà de laquelle un asset ou dérivé `pending`/`processing` est remis en file (180 par défaut et au plus) ; un traitement en cours n'est jamais doublé |
| `METRICS_ADDR` | adresse d'écoute des métriques Prometheus quand `METRICS_PORT` est défini (défaut `0.0.0.0` ; port jamais publié, voir docs/observability.md) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` / `OTEL_SERVICE_NAME` | traces OpenTelemetry (variables standard) : actives seulement si l'une des deux adresses OTLP/HTTP est définie (posée à `http://alloy:4318` par `docker-compose.monitoring.yml` et `deploy/swarm/stack.monitoring.yml` : Alloy calcule le graphe des services puis transmet à Jaeger ; pile des logs requise) ; nom du service dans les traces (défaut `mam-<service>`) |
| `MXL_DOMAINS` | racine des domaines MXL vue dans les conteneurs (`/mxl`, posée par `docker-compose.mxl.yml` et `deploy/swarm/stack.mxl.yml`) ; vide : MXL désactivé. Domaine de l'hôte : `MXL_DOMAIN` (`scripts/install.sh --mxl-domain`) ; voir docs/ingest.md, « MXL » |
| `MXL_CATALOG` | `1` : l'api lit les domaines et les flux MXL dans le catalogue publié par le service d'ingest (Redis) au lieu du disque ; posé par `deploy/swarm/stack.mxl.yml` (api sur un autre nœud que l'ingest MXL). Vide par défaut : lecture directe (Compose) |
| `LAUNCHER_EAGER` / `MOUNTER_EAGER` | interne, posé à `1` par les fichiers Compose et Swarm : le lanceur FFmpeg se connecte à Docker et nettoie les conteneurs orphelins dès son démarrage ; le service de montage démarre aussitôt sa boucle. Ne pas modifier |
| `REDIS_MAXMEMORY` | mémoire maximale de Redis (défaut 256mb ; Swarm : `deploy/swarm/<env>.env`) |

Les secrets ne sont jamais versionnés : copier `.env.example` en `.env` et changer les mots de passe.

## Lancement local (Docker Compose)

Installation sur un serveur (prérequis, script `scripts/install.sh`, configuration, stockages, sauvegardes, dépannage) : **[docs/installation.md](installation.md)**. Rôle détaillé de chaque service : **[docs/services.md](services.md)**.

```bash
cp .env.example .env
docker compose up --build
```

API sur http://localhost:8000/docs, console MinIO sur http://localhost:9001.

Services : `postgres`, `redis`, `minio`, `api` (applique les migrations au démarrage), `indexer` (ffprobe), `transcoder` (FFmpeg : vignettes et proxys).

Plus de workers ou de ressources :

```bash
docker compose up -d --scale transcoder=3          # 3 conteneurs FFmpeg
# ressources du transcoder : scripts/install.sh --set FFMPEG_CONCURRENCY=2 --set TRANSCODER_CPUS=2 (recrée les services)
docker compose logs -f indexer transcoder
```

Capacité FFmpeg totale = nombre de conteneurs × `FFMPEG_CONCURRENCY`. Prévoir environ `FFMPEG_CONCURRENCY × FFMPEG_THREADS` CPU par conteneur. Les tâches en cours au moment d'un arrêt sont reprises par la file après `TASK_VISIBILITY_TIMEOUT`.

### Redémarrage du serveur

Aucun script de reboot n'est nécessaire : tous les services ont `restart: unless-stopped` (Swarm : `restart_policy`), et Docker les relance au démarrage s'il est lui-même activé au boot (`sudo systemctl enable docker`, vérifié par `scripts/install.sh`). Un service arrêté volontairement (`docker compose stop`) reste arrêté.

Au redémarrage, les services lancés avant PostgreSQL/Redis échouent puis sont relancés par Docker jusqu'à ce que leurs dépendances répondent (1 à 2 min) ; le lanceur FFmpeg supprime les conteneurs de jobs restants et les jobs interrompus sont repris par la file ; `storage-mounter` remonte les stockages SMB/NFS, puis ils sont réconciliés. Le domaine MXL (`/dev/shm/mxl`, en mémoire) est vidé à chaque reboot et recréé par Docker.

Vérification après un reboot : `docker compose ps` (tous `running`, `healthy` pour ceux qui ont un healthcheck) et `curl -fsS http://IP_DU_SERVEUR:8000/ready`.

### Journaux des conteneurs

Tous les services (Compose et Swarm, supervision comprise) écrivent leurs journaux Docker en `json-file` limités à
**3 fichiers de 50 Mo par conteneur** (ancre `x-logging` de chaque fichier de pile) : sans limite, ils grossissaient
sans fin sur chaque nœud. L'historique complet reste dans Loki (Alloy lit les journaux par l'API Docker, rotation
comprise). Les conteneurs de jobs FFmpeg sont supprimés à la fin du job, avec leurs journaux.

## Performances et images

Mesures avant/après sur 10 000 médias (pile jetable, détails et méthode : [scripts/bench/RESULTS.md](../scripts/bench/RESULTS.md)) :

| | Avant | Après |
|---|---|---|
| Liste des jobs (8 clients) | 17,9 req/s, p99 1,3 s | 58,0 req/s, p99 0,27 s |
| Indexation d'un fichier de 1 Go | 11,25 s + copie de 1 Go | 0,12 s, sans copie (ffprobe lit l'original en place) |
| Image de l'API | 721 Mo (FFmpeg inclus) | 278 Mo (cible `runtime`, sans FFmpeg) |
| Image des traitements FFmpeg | 721 Mo | 516 Mo (cible `media`, pilotes GPU non liés retirés) |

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

Images (Dockerfile multi-étapes, utilisateur 10001, sans pip) : `runtime` (API, search-sync, lanceur), `media`
(indexer, transcoder, ingest, jobs FFmpeg), `mounter` (storage-mounter). Compose choisit la cible de chaque
service ; Swarm utilise les mêmes cibles (`scripts/swarm.sh build` : `mam-runtime`, `mam-media`, `mam-mounter`).
Outils de mesure : `scripts/bench/`.
