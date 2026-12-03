# Theia — Media Asset Management (MVP)

> Déploiement : **Docker Swarm** (production) et Docker Compose (développement local) — voir **[docs/deployment.md](docs/deployment.md)**.

## Arborescence

```
mam/
  config.py          # lecture des variables d'environnement
  db.py              # Base SQLAlchemy
  api/main.py        # service API (FastAPI)
  indexer/worker.py  # worker d'indexation (file « index », ffprobe)
  indexer/probe.py   # appel ffprobe et résumé des métadonnées
  transcoder/worker.py # worker FFmpeg (file « derive ») : vignette et proxy
  transcoder/ffmpeg.py # construction et exécution des commandes FFmpeg
  runner.py          # boucle commune des workers (concurrence, reprise, arrêt propre)
  search/            # index Elasticsearch (mapping français), relais outbox, worker search-sync
  reconcile.py       # rattrapage depuis PostgreSQL des tâches perdues
  permissions.py     # droits par dossier
  ui/static/         # interface web (HTML, CSS, modules JavaScript), servie sur /ui
  auth.py            # mots de passe, sessions, limitation des tentatives
  api/auth_routes.py # routes /auth et /users
  cli.py             # commandes d'administration (create-user)
  ingest/connectors.py # interface commune des connecteurs d'ingest et registre
  ingest/srt.py      # connecteur SRT (écoute, chiffrement, diagnostic)
  ingest/recorder.py # service ingest : réception, enregistrement, finalisation sans doublon
  pivot.py           # format pivot : profils (MXF XDCAM HD422 par défaut, DNxHR, ProRes), réglage, demande
  storages/          # stockages SMB/NFS : validation et montage (spec, mounter), fichiers en place (files), scans (scanner)
migrations/          # Alembic
tests/               # pytest
deploy/swarm/        # piles Docker Swarm (commune, logs, supervision, local, prod), storage-mounter du nœud média
deploy/monitoring/   # Prometheus, Alertmanager, Grafana (tableaux générés), Jaeger, règles d'alerte
deploy/logs/         # Loki (stockage, rétention), Grafana Alloy (collecte des logs des conteneurs)
scripts/swarm.sh     # exploitation Swarm : build, secrets, deploy, jobs, verify, backup
Dockerfile, docker-compose*.yml (développement), alembic.ini, pyproject.toml, .env.example
```

## Variables d'environnement

| Variable | Rôle |
|---|---|
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | initialisation du conteneur PostgreSQL |
| `DATABASE_URL` | URL SQLAlchemy (`postgresql+psycopg://…`) |
| `REDIS_URL` | cache et file de tâches |
| `S3_ENDPOINT_URL` / `S3_ACCESS_KEY` / `S3_SECRET_KEY` / `S3_BUCKET` / `S3_REGION` | stockage objet (MinIO) ; le bucket est créé au premier import s'il n'existe pas |
| `MAX_UPLOAD_BYTES` | taille maximale d'un import (défaut 524288000 = 500 Mo) |
| `TASK_MAX_RETRIES` | tentatives par tâche avant abandon (défaut 3) |
| `TASK_VISIBILITY_TIMEOUT` | secondes avant qu'une tâche prise par un worker muet soit reprise (défaut 900). Un worker actif repousse l'échéance de ses tâches tous les tiers de ce délai : un traitement plus long (pivot, proxy en direct) n'est pas repris en double |
| `FFPROBE_TIMEOUT_SECONDS` | durée maximale d'un appel ffprobe (défaut 60) ; au-delà la tâche est retentée |
| `FFMPEG_CONCURRENCY` | traitements FFmpeg simultanés par worker transcoder (défaut 1) |
| `FFMPEG_THREADS` | threads par processus FFmpeg (défaut 2) |
| `FFMPEG_TIMEOUT_SECONDS` | durée maximale d'un job FFmpeg **court** (vignette ; défaut 600) ; au-delà la tâche est retentée. Ne s'applique plus aux proxys ni au format pivot |
| `MAX_DERIVATIVE_BYTES` | taille maximale d'une vignette (défaut 209715200 = 200 Mo) ; au-delà, échec définitif. Ne s'applique pas aux proxys |
| `SEND_CONCURRENCY` | envois « Send to » simultanés par réplica du transcoder (défaut 2) ; chaque job FFmpeg/bmx d'un envoi prend une place de la limite globale (8 au plus) |
| `PAD_QC_FPS` | contrôle PAD des niveaux vidéo (EBU R 103) des programmes de plus de 2 min : images analysées par seconde (défaut 1 ; 0 = toutes). Programmes courts et sonie : toujours tout le programme |
| `BMX_BIN_DIR` | dossier de `raw2bmx` / `mxf2raw` en exécution locale (développement) ; vide : PATH. Inutile dans les images Docker (bmx inclus) |
| `PROXY_MIN_FREE_BYTES` | espace disque toujours gardé libre dans le dossier de travail FFmpeg (défaut 1073741824 = 1 Go). Un proxy n'a pas de taille fixe : il peut utiliser l'espace libre restant. Moins que cette réserve au départ, ou proxy arrêté faute d'espace : échec clair (« espace disque »), aucun fichier partiel publié ; libérer de l'espace puis relancer le job |
| `THUMBNAIL_WIDTH` | largeur maximale de la vignette JPEG (défaut 320) |
| `PROXY_MAX_HEIGHT` / `PROXY_VIDEO_CODEC` / `PROXY_CRF` / `PROXY_PRESET` / `PROXY_AUDIO_BITRATE` | profil du proxy MP4 H.264 (défauts **576 (SD)**, libx264, 28, veryfast, 128k). `PROXY_VIDEO_CODEC` n'accepte que `libx264` (proxys toujours en H.264) et `PROXY_MAX_HEIGHT` est compris entre 144 et 1080 ; une autre valeur empêche le transcoder de démarrer |
| `INDEXER_CPUS` / `INDEXER_MEMORY` | limites Compose du conteneur indexer (défauts 0.5, 256m) |
| `TRANSCODER_CPUS` / `TRANSCODER_MEMORY` | limites Compose de chaque conteneur transcoder (défauts 2, 1g) |
| `FFMPEG_RUNNER` / `LAUNCHER_TOKEN` / `FFMPEG_MAX_CONTAINERS` / `FFMPEG_CONTAINER_CPUS` / `FFMPEG_CONTAINER_MEMORY` / `FFMPEG_CONTAINER_PIDS` / `DOCKER_GID` | jobs FFmpeg en conteneurs dédiés, voir « Jobs FFmpeg en conteneurs dédiés » |
| `PIVOT_MAX_BYTES` (20 Gio) / `PIVOT_MIN_FREE_BYTES` (5 Gio) | format pivot : taille maximale d'un fichier pivot, espace disque à préserver ; voir « Format pivot ». `PIVOT_TIMEOUT_SECONDS` n'est plus utilisé (remplacé par les deux variables ci-dessous) |
| `FFMPEG_IDLE_TIMEOUT_SECONDS` (300) / `FFMPEG_MAX_JOB_SECONDS` (86400) | jobs longs (proxy, format pivot) : **aucune durée fixe** ; arrêtés seulement si FFmpeg ne progresse plus (position, images ou taille de sortie) pendant `FFMPEG_IDLE_TIMEOUT_SECONDS`, ou au plafond de sécurité `FFMPEG_MAX_JOB_SECONDS` (24 h). Appliqués par le worker et par le lanceur ; garder l'inactivité au-dessus de la latence de l'encodeur (x264 : ~40 images) |
| `FFMPEG_NVENC` (auto) / `FFMPEG_NVENC_CHECK_SECONDS` (300) | encodage NVIDIA des proxys H.264 : `auto` = NVENC seulement si un encodage d'essai réussit dans un conteneur de job muni du GPU (résultat mis en cache), sinon mode actuel (libx264) ; `off` = toujours le mode actuel. Voir « Accélération NVIDIA (NVENC) » |
| `MOUNTER_TOKEN` / `STORAGE_HOST_ROOT` (./storages) / `STORAGE_STABLE_SECONDS` (60) / `STORAGE_MEDIA_EXTENSIONS` / `STORAGE_SCAN_MAX_FILES` (100000) / `STORAGE_MAX_STORAGES` (20) | stockages SMB/NFS : jeton API ↔ service de montage, dossier de l'hôte des montages, stabilité exigée avant indexation (même taille et même date entre deux observations espacées de N s), extensions indexées, limites ; voir « Stockages SMB/NFS » |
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
| `LOGIN_MAX_FAILURES_ACCOUNT` / `LOGIN_MAX_FAILURES_IP` | échecs de connexion tolérés par compte / par IP avant blocage (défauts 5 / 20) |
| `API_TOKEN_MAX_DAYS` | durée de validité maximale d'un token d'API, en jours (défaut 90) |
| `API_TOKEN_MAX_PER_USER` | nombre maximal de tokens actifs par utilisateur (défaut 20) |
| `LOGIN_WINDOW_SECONDS` | durée de la fenêtre de comptage et du blocage (défaut 900) |
| `MAM_NEW_USER_PASSWORD` | uniquement pour `python -m mam.cli create-user` en mode non interactif ; ne pas laisser dans `.env` |
| `ES_URL` / `ES_USERNAME` / `ES_PASSWORD` | Elasticsearch ; `ES_PASSWORD` est aussi le mot de passe du compte `elastic` du conteneur |
| `ES_INDEX_ALIAS` | alias de l'index des assets (défaut `mam-assets`) ; l'index réel est `<alias>-v<version du mapping>` |
| `ES_TIMEOUT_SECONDS` | délai des requêtes Elasticsearch (défaut 5) |
| `ES_SHARDS` / `ES_REPLICAS` | à la création de l'index (défauts 1 / 0 ; 1 réplica ou plus en production multi-nœuds) |
| `ES_JAVA_OPTS` / `ES_MEMORY` | tas Java et limite mémoire d'Elasticsearch (Compose : `.env` ; Swarm : `deploy/swarm/<env>.env`) ; tas ≤ 50 % de la limite |
| `SEARCH_BACKEND` | `elasticsearch` (défaut, repli SQL automatique) ou `postgres` |
| `ES_SEARCH_TIMEOUT_MS` | délai d'une recherche Elasticsearch (défaut 2000) |
| `SEARCH_ES_RETRY_AFTER_SECONDS` | après une panne, durée pendant laquelle la recherche passe directement par SQL (défaut 30) |
| `SYNC_BATCH_SIZE` / `SYNC_POLL_INTERVAL_SECONDS` | lecture de l'outbox par search-sync (défauts 200 / 2 s) |
| `SEARCH_SYNC_CPUS` / `SEARCH_SYNC_MEMORY` | limites Compose de search-sync |
| `TASK_DEDUP_TTL` | durée de vie du verrou anti-doublon, en secondes (défaut 86400) ; doit dépasser `TASK_VISIBILITY_TIMEOUT` |
| `RECONCILE_INTERVAL_SECONDS` | intervalle du rattrapage depuis PostgreSQL, exécuté dans l'indexer (défaut 300) |
| `RECONCILE_STALE_SECONDS` | ancienneté au-delà de laquelle un asset ou dérivé `pending`/`processing` est remis en file (défaut 1800) ; doit dépasser la durée maximale d'un traitement |
| `REDIS_MAXMEMORY` | mémoire maximale de Redis (défaut 256mb ; Swarm : `deploy/swarm/<env>.env`) |

Les secrets ne sont jamais versionnés : copier `.env.example` en `.env` et changer les mots de passe.

## Lancement local (Docker Compose)

Installation sur un serveur (prérequis, script `scripts/install.sh`, configuration, stockages, sauvegardes, dépannage) : **[docs/installation.md](docs/installation.md)**. Rôle détaillé de chaque service : **[docs/services.md](docs/services.md)**.

```bash
cp .env.example .env
docker compose up --build
```

API sur http://localhost:8000/docs, console MinIO sur http://localhost:9001.

Services : `postgres`, `redis`, `minio`, `api` (applique les migrations au démarrage), `indexer` (ffprobe), `transcoder` (FFmpeg : vignettes et proxys).

Plus de workers ou de ressources :

```bash
docker compose up -d --scale transcoder=3          # 3 conteneurs FFmpeg
# après avoir modifié FFMPEG_CONCURRENCY, TRANSCODER_CPUS, TRANSCODER_MEMORY… dans .env :
docker compose up -d transcoder
docker compose logs -f indexer transcoder
```

Capacité FFmpeg totale = nombre de conteneurs × `FFMPEG_CONCURRENCY`. Prévoir environ `FFMPEG_CONCURRENCY × FFMPEG_THREADS` CPU par conteneur. Les tâches en cours au moment d'un arrêt sont reprises par la file après `TASK_VISIBILITY_TIMEOUT`.

### Redémarrage du serveur

Aucun script de reboot n'est nécessaire : tous les services ont `restart: unless-stopped` (Swarm : `restart_policy`), et Docker les relance au démarrage s'il est lui-même activé au boot (`sudo systemctl enable docker`, vérifié par `scripts/install.sh`). Un service arrêté volontairement (`docker compose stop`) reste arrêté.

Au redémarrage, les services lancés avant PostgreSQL/Redis échouent puis sont relancés par Docker jusqu'à ce que leurs dépendances répondent (1 à 2 min) ; le lanceur FFmpeg supprime les conteneurs de jobs restants et les jobs interrompus sont repris par la file ; `storage-mounter` remonte les stockages SMB/NFS, puis ils sont réconciliés. Le domaine MXL (`/dev/shm/mxl`, en mémoire) est vidé à chaque reboot et recréé par Docker.

Vérification après un reboot : `docker compose ps` (tous `running`, `healthy` pour ceux qui ont un healthcheck) et `curl -fsS http://IP_DU_SERVEUR:8000/ready`.

## API

### Documentation de l'API (Swagger UI / OpenAPI)

| | URL |
|---|---|
| **Swagger UI** (documentation et essai des appels) | `http://IP_DU_SERVEUR:8000/docs` (local : http://localhost:8000/docs) |
| Schéma OpenAPI 3.1 (JSON) | `http://IP_DU_SERVEUR:8000/openapi.json` |

- **Toujours à jour** : le schéma est généré par FastAPI à partir du code (routes, paramètres, modèles Pydantic, docstrings) ; `mam/api/openapi.py` l'enrichit automatiquement. Les schémas d'authentification et l'**accès** de chaque opération (public, permission `read`/`upload`/`edit`/`delete`, session, administrateur, jeton média) viennent des dépendances d'autorisation elles-mêmes. Les erreurs communes (401, 403, 404, format `{"detail": …}`) et des exemples de requêtes et réponses sont ajoutés ; les tests vérifient que les exemples respectent le schéma.
- **Essayer un appel** : `POST /auth/login` (bouton *Try it out*), copier `access_token`, bouton **Authorize** → `bearerAuth`, coller le jeton. Pour un script, un token d'API `mam_pat_…` (`POST /tokens`, permissions minimales). Le jeton ne reste que dans l'onglet (`persistAuthorization` désactivé, rien dans le stockage du navigateur) ; `POST /auth/logout` le révoque. Les appels passent par la même origine que l'API : aucune règle CORS ajoutée, droits et audit identiques à l'interface.
- **Sécurité** : fichiers Swagger UI (swagger-ui-dist 5.17.14, Apache-2.0, `mam/api/swagger/`) servis par l'API, **sans CDN** ni script en ligne, sans appel au validateur en ligne ; même politique de sécurité (CSP) que l'interface, styles en ligne permis pour Swagger UI seulement. Le schéma ne contient aucun secret. ReDoc (chargé depuis un CDN par FastAPI) n'est pas proposé. `API_DOCS_ENABLED=false` retire `/docs` et `/openapi.json` (404) si la structure de l'API ne doit pas être exposée sur un réseau.
- **Exporter le schéma** (fichier JSON, sans base ni réseau) :

```bash
python -m mam.cli openapi -o theia-openapi.json                 # depuis le dépôt
docker compose exec api python -m mam.cli openapi > theia-openapi.json   # depuis la pile en service
curl -o theia-openapi.json http://IP_DU_SERVEUR:8000/openapi.json        # depuis le service
```

Tests : `tests/test_openapi.py` (page, en-têtes, schéma valide avec openapi-spec-validator, accès de chaque route, exemples, export, désactivation), parcours e2e « Documentation de l'API » (Swagger UI dans Firefox, *Authorize*, appel réel, aucune violation CSP).

### Import

`POST /assets` (multipart) : champs `title`, `file` et `folder_id` (facultatif ; par défaut le dossier `Médias`). Droit `upload` requis sur le dossier, vérifié avant l'envoi vers le stockage. Le nom de fichier, le type MIME et la taille viennent du fichier envoyé. Tous les formats vidéo lisibles par FFmpeg sont acceptés : un type absent ou générique (`application/octet-stream`, fréquent pour les `.MOV` de caméra) est remplacé par celui de l'extension, insensible à la casse (`mam/mediatypes.py` : MOV, MP4, MKV, WebM, AVI, MXF, TS/MTS/M2TS, MPG, VOB, WMV, FLV, 3GP, DV…). À l'indexation, ffprobe a le dernier mot : un fichier au type générique ou à extension média est analysé ; s'il contient de la vidéo, de l'audio ou une image, son type est corrigé (le type annoncé est conservé dans `media_metadata.declared_mime_type`), puis la vignette et le proxy sont générés. Un fichier à extension média illisible passe en échec ; un fichier générique illisible est indexé comme document. Médias déjà indexés sans analyse : `python -m mam.cli reprobe [--dry-run]` les remet en indexation. L'original est stocké sous `originals/{id}` ; l'asset est créé en statut `pending` avec son **ID** (`code`, 6 caractères, voir « ID des assets ») et une tâche d'indexation est mise en file. Si Redis est indisponible, l'import réussit quand même et l'asset reste `pending` (erreur journalisée).

```bash
curl -H "Authorization: Bearer $TOKEN" -F title="Mon clip" -F file=@clip.mp4 [-F folder_id=…] http://localhost:8000/assets
```

| Code | Cause |
|---|---|
| 201 | asset créé : `id` (UUID, identifiant technique des URL de l'API) et `code` (ID court affiché « ID ») |
| 400 | fichier vide ou sans nom |
| 413 | fichier plus grand que `MAX_UPLOAD_BYTES` |
| 422 | champ `title` ou `file` manquant ou invalide |
| 401 | session ou token absent ou invalide |
| 403 | droit `upload` absent sur un dossier visible (refus audité) |
| 404 | dossier cible invisible ou inexistant |
| 502 | stockage objet injoignable ou en erreur |

`GET /health` : vivacité, 200 tant que le processus répond (aucune dépendance vérifiée).

`GET /ready` : disponibilité. Vérifie PostgreSQL (`SELECT 1`), Redis (`PING`) et le stockage objet (accès au bucket ; un bucket absent est accepté, il est créé au premier import). Renvoie 200 `{"status": "ready", "checks": {...}}` ou 503 `not_ready` avec `"error"` pour chaque dépendance en échec. Le détail de l'erreur n'est que dans les logs. Délai de connexion : 5 s par dépendance.

`GET /assets` : recherche limitée aux dossiers où l'on a le droit `read` (tout pour un administrateur connecté par session). Les filtres se combinent (ET).

| Paramètre | Effet |
|---|---|
| `q` | texte libre sur le titre (poids ×3) et le nom de fichier : début de mot, voir ci-dessous ; aussi l'**ID** de l'asset (6 caractères, voir « ID des assets ») |
| `title` / `filename` | même recherche, limitée au titre / au nom de fichier |
| `type` | type MIME exact (`video/mp4`) ou famille (`video`) |
| `status` | `pending`, `processing`, `indexed` ou `failed` |
| `folder_id` | limiter à un dossier (sans ses sous-dossiers) ; un dossier invisible donne une liste vide |
| `sort` | `relevance` (défaut avec du texte), `newest` (défaut sinon), `oldest`, `title` |
| `limit` / `offset` | pagination : `limit` de 1 à 100 (défaut 50) ; `offset + limit` ≤ 10 000, sinon 422 |

**Comportement de la recherche texte** (testé : `tests/test_search_prefix.py`, contre Elasticsearch et PostgreSQL réels) :

| Règle | Exemples (titre « Réunion équipe déploiement », fichier `réunion_comité-2026.mp4`) |
|---|---|
| Chaque mot saisi doit être le **début d'un mot** du titre ou du nom de fichier, dans n'importe quel ordre | `reu`, `réunion éq`, `eq reu`, `équipe` trouvent la réunion |
| Les noms qui **commencent** par la saisie sont classés en premier | `réunion` : « Réunion équipe… » avant « Compte rendu de la réunion » |
| **Casse** et **accents** indifférents ; ligatures dépliées | `REUNION`, `reunion`, `comite` ; `coeur` = « Cœur » |
| **Espaces** multiples, en début ou en fin : ignorés | `  réunion    équipe  ` = `réunion équipe` |
| Apostrophes et ponctuation (`'` `’` `.` `_` `-` `—`) séparent les mots | `l'interv` et `interv` trouvent « L'interview » ; `été — reportage` trouve « Été 2026 — reportage » |
| Tous les mots sont requis ; un mot peut être dans le titre, le suivant dans le nom de fichier | `ordre comité` ; `réunion xyz` ne trouve rien |
| Les mots entiers gardent la racinisation française | `vidéo` trouve « Les vidéos de l'été » |

**ID des assets** (testé : `tests/test_asset_code.py`, contre Elasticsearch et PostgreSQL réels) : chaque asset reçoit à sa création un ID de **6 caractères, lettres majuscules A-Z et chiffres 0-9** (ex. `K8M3QZ`), unique, tiré au hasard (36⁶ ≈ 2,2 milliards de valeurs, ne révèle ni l'ordre ni le nombre d'assets) et jamais modifié ensuite, quel que soit le chemin de création (dépôt, watchfolder, stockage SMB/NFS, ingest SRT/MXL). Colonne `assets.code` (contrainte d'unicité, migration 0029 : les assets existants reçoivent un ID), champ `code` des réponses de l'API, affiché « ID » dans la fiche, la bibliothèque, l'explorateur et la page Jobs. Recherche : quand `q` a exactement la forme d'un ID (`k8m3qz`, `K8M3QZ`, espaces autour ignorés), l'asset portant cet ID est trouvé et **classé en tête**, en plus des noms correspondants ; un ID partiel ne trouve pas l'asset par son ID. Repli SQL : même résultat, sans classement en tête. Les droits s'appliquent : connaître l'ID d'un asset d'un dossier **Interdit** ne permet ni de le trouver ni de l'ouvrir. L'ID sert à la recherche et à l'affichage ; les URL de l'API (`/assets/{id}`) gardent l'UUID. **Suppression** : l'asset est effacé de la base, son ID n'est donc plus réservé ; il n'est jamais réattribué volontairement, mais un nouveau tirage peut, très rarement, retomber dessus (1 chance sur 2,2 milliards par création, environ 1 sur 2 000 après un million de créations). Insertion SQL directe (outil, ancien service) : PostgreSQL attribue lui-même un ID libre (`mam_new_asset_code()`, valeur par défaut de la colonne).

```bash
curl -H "Authorization: Bearer $TOKEN" 'http://localhost:8000/assets?q=k8m3qz'
# {"items":[{"id":"…","code":"K8M3QZ","title":"Journal de 20 h",…}], "total":1, …}
```

Index Elasticsearch : sous-champs `title.prefix` / `filename.prefix` (n-grammes de début de mot, 1 à 30 caractères, à l'indexation seulement) et `title.sort` / `filename.sort` (nom normalisé, pour le bonus « commence par »). `MAPPING_VERSION = 4` (ID des assets ; 3 : métadonnées descriptives ; 2 : recherche par préfixe) : **après la mise à jour, lancer `python -m mam.cli reindex`** (reconstruction sans interruption ; d'ici là, l'ancien index sert les recherches avec l'ancien comportement et search-sync journalise `search_index_outdated`). Correctif inclus : les noms de fichiers accentués n'étaient pas découpés correctement (`réunion` donnait `r` + `union`). Passage à la v4 : au démarrage, le champ `code` est ajouté à l'ancien index (ajout seulement) pour que les mises à jour ne soient pas refusées ; la recherche par ID des assets existants n'est complète qu'après `reindex`.

En mode dégradé (repli SQL), chaque mot est cherché n'importe où dans le titre ou le nom de fichier (sous-chaîne), casse et accents indifférents sous PostgreSQL, sans racinisation ni classement par pertinence. Une saisie sans aucun mot (`%`, `_`) est cherchée littéralement.

```bash
curl -H "Authorization: Bearer $TOKEN" 'http://localhost:8000/assets?q=interview%20été&type=video&status=indexed'
# {"items":[...], "total":12, "limit":50, "offset":0, "backend":"elasticsearch", "degraded":false}
```

Moteurs :
- **Elasticsearch** (défaut) : recherche par mots analysés en français (« vidéos de l'été » trouve « Vidéo été »), triée par pertinence. Délai `ES_SEARCH_TIMEOUT_MS`.
- **Repli SQL** : si Elasticsearch est en erreur ou hors délai, la même recherche est faite sur PostgreSQL, par sous-chaîne (« terv » trouve « interview »), sans pertinence (plus récents d'abord). La réponse le signale par `"degraded": true` et l'en-tête `X-Search-Degraded: true`, et l'événement est journalisé (`search_degraded`). Pendant `SEARCH_ES_RETRY_AFTER_SECONDS`, Elasticsearch n'est plus interrogé : pas d'attente répétée.
- `SEARCH_BACKEND=postgres` force le SQL, sans signal de dégradation.
- Dans tous les cas, l'en-tête `X-Search-Backend` indique le moteur utilisé.
- Les résultats sont toujours relus dans PostgreSQL :
  - le statut affiché est à jour ;
  - un asset supprimé mais encore dans l'index n'apparaît pas ;
  - les droits sont revérifiés, même si l'index était en retard.
- `total` vient du moteur utilisé et est plafonné à 10 000. Avec Elasticsearch, il peut brièvement compter un asset supprimé non encore désindexé.

Valeur invalide (statut, tri inconnu, `limit` hors bornes) : 422.

| Route | Droit sur le dossier de l'asset | Effet |
|---|---|---|
| `GET /assets/{id}` | `read` | détail : métadonnées, erreur, dérivés (type, statut, format, dimensions, taille, erreur) |
| `GET /jobs` | `read` (jobs des seuls assets lisibles) | jobs de vignette et de proxy : `status`, `kind`, `asset_id`, `limit` (≤ 100), `offset` ; tri en cours → en attente → en échec → terminés. Chaque job : état, `progress` (0-100, proxy), tentatives, dernière erreur, asset, `can_retry`. `counts` : nombre de jobs visibles par état |
| `POST /jobs/{id}/retry` | `edit` | relance un job **en échec** (202). Ligne verrouillée : deux relances simultanées → une seule, la seconde reçoit 409 ; la file refuse aussi un doublon. 409 si le job n'est pas en échec ou si l'indexation du média a échoué ; 404 si l'asset n'est pas lisible ; 403 sans droit `edit`. Audit `job_retried` |
| `DELETE /jobs/{id}` | `delete` | « Supprimer le job » : **retire le job de la page Jobs, sans rien détruire** (vignette, proxy ou format pivot produits conservés sur la fiche du média) (204). Job **en attente** : annulé (marqué en échec « annulé », la tâche encore en file est ignorée par le worker et le rattrapage ne le relance pas). Job **en cours d'exécution** : refusé (409, attendre sa fin). Une relance, une régénération ou une réindexation fait réapparaître le job. 404 si inconnu, déjà supprimé ou asset illisible ; 403 sans droit `delete` sur le dossier (rôle gestionnaire ou administrateur ; le rôle Modification ne l'a pas). Audit `job_deleted` |
| `POST /assets/{id}/derivatives/{kind}/regenerate` | `edit` | relance la création de la vignette (`thumbnail`, vidéo ou image) ou du proxy H.264 (`proxy`, vidéo) — menu contextuel des médias. Corps facultatif `{"replace": true}` : obligatoire si le dérivé est déjà prêt (sinon 409 « confirmer son remplacement »). Anti-doublon : 409 si un job équivalent est en attente ou en cours ; passage à `pending` conditionnel (deux demandes simultanées → une seule acceptée) et doublon refusé par la file. 409 aussi si l'asset n'est pas indexé ou si le type de média ne s'y prête pas ; 422 pour un autre type de dérivé ; 404 si l'asset n'est pas lisible ; 403 sans droit `edit` (audité) ; 503 si la file est indisponible (rattrapage). Le job attend son tour dans la file `derive` : la limite globale de **8 conteneurs FFmpeg** est appliquée par les workers. Réponse 202 : le job (`JobOut`). Audit `derivative_regenerated` |
| `POST /assets/{id}/retry` | `edit` | asset `failed` : réindexation ; asset `indexed` : relance des dérivés `failed`. Réponse 202 `{"queued": [...]}`. 409 si rien n'a échoué ou si un traitement est en cours (le rattrapage gère les éléments bloqués). 503 si la file est indisponible : l'état est déjà repassé en `pending`, le rattrapage relancera |
| `GET /assets/{id}/thumbnail` | `read` | vignette JPEG ; 404 si elle n'est pas prête (le détail indique son état) |
| `GET /assets/{id}/proxy` | `read` | proxy vidéo MP4, lecture partielle (`Range` → 206, `Content-Range`), pour lire et se déplacer dans la vidéo sans tout télécharger |
| `GET /assets/{id}/original` | `read` | fichier original tel que déposé, toujours en pièce jointe (`Content-Disposition: attachment`) ; type `application/octet-stream` hors vidéo/image/audio. Audit `asset_downloaded` |
| `POST /assets/{id}/move` | `edit` sur le dossier d'origine **et** sur le dossier cible | classe l'asset dans `{"folder_id": ...}` (glisser-déposer de l'interface). Cible invisible : 404 ; droit absent : 403 audité ; même dossier : sans effet. L'index de recherche suit. Audit `asset_moved` |
| `PATCH /assets/{id}` | `edit` | renomme le média : `{"title": ...}` (1 à 255 caractères, espaces réduits ; vide : 422). Le nom de fichier reste celui du dépôt ; l'index de recherche suit. Lecture seule : 403 audité ; invisible : 404. Audit `asset_renamed` |
| `GET /assets/{id}/versions` | `read` | historique du fichier original, de la version courante (`current: true`) à la plus ancienne : numéro, nom, type, taille, date et auteur du dépôt, commentaire, date de remplacement ; `can_add` indique si l'utilisateur peut déposer une version |
| `POST /assets/{id}/versions` | `edit` | nouvelle version (multipart : `file`, `comment` facultatif ≤ 500 caractères). L'original actuel est **conservé tel quel** (table `asset_versions`, migration 0014) ; le nouveau devient l'original (type déduit comme au dépôt), puis indexation, vignette, proxy et pivot sont refaits (anciens dérivés supprimés). 409 si un traitement est en cours, si le média est indexé sur un stockage SMB/NFS (déposer la version sur le stockage) ou si une autre version vient d'être déposée (une seule à la fois) ; 400 fichier vide ; 413 trop volumineux. Titre, dossier, droits et métadonnées personnalisées sont conservés ; la suppression du média supprime toutes ses versions. Audit `asset_version_added` |
| `GET /assets/{id}/versions/{n}/original` | `read` (jeton média ou en-tête) | télécharge le fichier de la version `n` (courante ou précédente) ; 404 si elle n'existe pas. Audit `asset_downloaded` avec `version` |
| `PUT /assets/{id}/metadata` | `edit` sur le dossier de l'asset (lecture : `read`, via `GET /assets/{id}` → `custom_metadata`) | remplace les métadonnées personnalisées par `{"items": [{"key": ..., "value": ...}]}` (ordre conservé ; liste vide = tout retirer). Clé : 1 à 64 caractères, sans retour à la ligne ni caractère de contrôle, espaces réduits, unique sans distinction de casse ; valeur : 1 à 2 000 caractères (retours à la ligne permis) ; 50 paires au maximum ; sinon 422. Dernier enregistrement gagnant. Asset invisible : 404 ; lecture seule : 403 audité. Audit `asset_metadata_updated` (nombre de paires, jamais les valeurs). Migration 0009 |
| `GET /metadata-fields` | toute personne connectée (`?include_archived=true` : administrateurs, avec `used_by`) | schéma des métadonnées descriptives : champs TV standards et champs ajoutés (clé, libellé, type, choix, obligatoire, aide, ordre) |
| `POST /metadata-fields`, `PATCH /metadata-fields/{id}`, `DELETE /metadata-fields/{id}` | administrateurs (session) | gestion du schéma (voir « Métadonnées descriptives ») ; audit `metadata_field_created/updated/deleted` |
| `PUT /assets/{id}/fields` | `edit` sur le dossier de l'asset (lecture : `GET /assets/{id}` → `fields`) | valeurs des champs actifs `{"fields": {"programme": "JT 20h", "tags": ["Sport"], ...}}` ; champ absent ou vide = valeur retirée ; erreurs par champ (422, `loc` = `["body", "fields", clé]`) ; asset invisible 404, lecture seule 403 audité ; audit `asset_fields_updated` (clés seulement, jamais les valeurs). Migration 0019 |
| `DELETE /assets/{id}` | `delete` | supprime l'asset et ses dérivés en base, puis leurs fichiers dans le stockage. Un échec côté stockage laisse un fichier orphelin journalisé, jamais un asset sans fichier |
| `POST /assets/delete` | `delete` | suppression groupée `{"ids": [...]}` (200 au plus) : chaque média traité comme par `DELETE /assets/{id}` (droits, audit), indépendamment des autres ; réponse 200 `{requested, succeeded, failed: [{id, status, detail}]}` — une réussite partielle est signalée comme telle (404 pour un média introuvable ou non visible, 403 sans droit de suppression) |

- Asset invisible ou inexistant : 404, même réponse dans les deux cas. Visible mais droit insuffisant : 403, avec un `access_denied` audité.
- Un asset sans dossier n'est visible que des administrateurs connectés par session.
- Audit : `asset_uploaded`, `asset_retried`, `asset_deleted`, `asset_downloaded`, `asset_moved`, `job_retried`.
- Sans souris (clavier, lecteur d'écran, tactile) : formulaire « Déplacer vers » de la fiche média, limité aux dossiers autorisés.
- **Avancement des jobs** : le transcoder lit la sortie `-progress` de FFmpeg pendant un proxy et écrit `derivatives.progress` au plus tous les 5 % ou toutes les 2 s (migration 0008). Une vignette passe directement de 0 à 100. L'avancement est remis à zéro quand un job repart en file.
- **Accès aux fichiers des médias** : jamais publics. Les trois routes ci-dessus acceptent l'en-tête `Authorization` (session, ou token d'API avec la permission `read`) ou, pour les balises `<video>` et `<img>` du navigateur qui ne peuvent pas envoyer d'en-tête, un paramètre `access` : jeton média obtenu par `POST /auth/media-token` (session uniquement). Ce jeton est stocké haché dans Redis, expire après `MEDIA_TOKEN_TTL_SECONDS` et ne vaut que tant que la session est valide (déconnexion, révocation, expiration, compte désactivé ou mot de passe à changer : refusé). Les droits du dossier sont revérifiés à chaque requête ; la chaîne de requête n'est jamais journalisée. Réponses `Cache-Control: private`, `X-Content-Type-Options: nosniff`.
- La recherche indique `thumbnail_ready` pour chaque résultat (affichage des vignettes dans la vue « Vignettes »).
- `tests/test_isolation.py` vérifie que **toute** route de l'API, sauf `/health`, `/ready` et `/auth/login`, répond 401 sans authentification. Une nouvelle route non protégée fait échouer ce test.

## Performances et images

Mesures avant/après sur 10 000 médias (pile jetable, détails et méthode : [scripts/bench/RESULTS.md](scripts/bench/RESULTS.md)) :

| | Avant | Après |
|---|---|---|
| Liste des jobs (8 clients) | 17,9 req/s, p99 1,3 s | 58,0 req/s, p99 0,27 s |
| Indexation d'un fichier de 1 Go | 11,25 s + copie de 1 Go | 0,12 s, sans copie (ffprobe lit l'original en place) |
| Image de l'API | 721 Mo (FFmpeg inclus) | 278 Mo (cible `runtime`, sans FFmpeg) |
| Image des traitements FFmpeg | 721 Mo | 516 Mo (cible `media`, pilotes GPU non liés retirés) |

Images (Dockerfile multi-étapes, utilisateur 10001, sans pip) : `runtime` (API, search-sync, lanceur), `media`
(indexer, transcoder, ingest, jobs FFmpeg), `mounter` (storage-mounter). Compose choisit la cible de chaque
service ; Swarm utilise les mêmes cibles (`scripts/swarm.sh build` : `mam-runtime`, `mam-media`, `mam-mounter`).
Outils de mesure : `scripts/bench/`.

## Interface web

### Identité visuelle : Theia

L'application s'appelle **Theia** (titanide grecque de la vue et de la lumière) ; « Media Asset Management » désigne la catégorie de logiciel. Les identifiants techniques ne changent pas : paquet Python `mam`, services et images `mam-*`, variables `MAM_*`, clés Redis `mam:*`, métriques `mam_*`, uid des tableaux de bord — le renommage ne touche que ce qui est visible (interface, titres, messages, API et Swagger, Grafana, alertes, documentation). `tests/test_branding.py` vérifie qu'aucune ancienne appellation ne reste visible.

| Élément | Choix |
|---|---|
| Logo | Un œil, son iris et un point de lumière doré (`logo()` dans `js/icons.js`, mêmes tracés que `favicon.svg`), toujours accompagné du nom écrit. |
| Couleurs | Thème « régie » sombre par défaut, thème clair au choix. **Indigo** pour les actions et la navigation active ; **or** réservé au logo ; couleurs d'état distinctes de l'indigo (succès vert, alerte ambre, erreur rouge, information cyan). Jetons CSS dans `css/app.css` (`--primary`, `--brand-gold`, `--space-*`, `--font-sans`…). |
| Accessibilité | Contraste WCAG AA (4,5:1) de tous les couples texte/fond des deux thèmes, et 3:1 pour le logo, **vérifié par un test** qui lit les jetons dans la feuille de style (`tests/ui/services.test.mjs`). Contour de focus ambre, inchangé. |
| Typographie | Police système (aucune police téléchargée : politique de sécurité `'self'`), chiffres tabulaires pour les durées, tailles et timecodes. |
| Écrans hors session | Connexion, configuration initiale et changement de mot de passe imposé : volet de présentation Theia (logo, accroche, trois fonctions réelles) et volet du formulaire ; empilés sur mobile (présentation compacte puis formulaire, sans défilement horizontal). Formulaire et authentification inchangés. |
| Sobriété | Pas d'animation décorative ni d'image ; un seul halo statique derrière le logo de l'écran de connexion. |

L'API sert l'interface sur **`/ui/`** (la racine `/` y redirige). Il n'y a ni service, ni dépendance, ni étape de build supplémentaires : HTML, CSS et modules JavaScript natifs.

| Environnement | Adresse |
|---|---|
| Compose | http://localhost:8000/ |
| Docker Swarm | local : `http://IP_DU_NŒUD:8000/` ; production : `https://MAM_HOST/` (Traefik) |

Au premier démarrage, l'interface ouvre la page **Configuration initiale** pour créer le premier administrateur (voir « Authentification »). Les autres comptes se créent ensuite depuis l'écran « Utilisateurs », puis on attribue des rôles par dossier depuis « Dossiers et droits ».

| Écran | Accessible à | Contenu |
|---|---|---|
| Connexion | tous | messages distincts : identifiants refusés, trop de tentatives, session expirée, déconnexion |
| Cadre (toutes les pages) | connectés | **barre latérale** : « Production » — **Accueil · Médias · Jobs** (pastille : nombre de jobs en échec, sinon en cours) **· Ingest** (administrateurs et droit de dépôt) **· Stockage** (administrateurs) **· Dossiers · Activité** ; « Administration » — Utilisateurs, Paramètres (administrateurs) ; choix du **thème** (sombre par défaut, clair, auto) ; **barre supérieure** : recherche de médias (touche `/`), **Déposer** (droit de dépôt), « Mon compte », déconnexion ; aide des raccourcis clavier (touche `?`) |
| Accueil | connectés | indicateurs des jobs (en échec, en cours, en attente, terminés) et des médias par statut, **« À traiter »** : derniers jobs en échec avec relance directe (`edit`), derniers médias en vignettes, dossiers accessibles avec votre niveau d'accès, état des services |
| Médias | connectés | arborescence, recherche (titre, nom de fichier, **ID**) et filtres sur une ligne (type, statut, tri), **filtres actifs retirables**, pagination serveur, liste avec vignettes ou mosaïque (durée sur la vignette), mode dégradé signalé ; **panneau d'aperçu** sans quitter la liste (lecture du proxy avec timecode, informations clés, « Ouvrir la fiche », original) ; clavier : ↑ ↓ sélection et aperçu, Entrée ouvre la fiche, Échap ferme l'aperçu ; double-clic ouvre la fiche ; classement par glisser-déposer d'un média sur un dossier (cibles acceptées et refusées signalées pendant le glissement ; droit « Modification » sur les deux dossiers) ; **menu contextuel d'un média** (clic droit, touche Menu ou Maj+F10 ; aussi dans l'explorateur Dossiers) : ouvrir la fiche, **« Relancer la création du proxy »**, **« Relancer la création de la vignette »** (désactivées avec explication sans droit `edit`, si le média n'est pas indexé ou si le type ne s'y prête pas), voir les jobs du média. L'état actuel est relu avant l'action : job déjà en attente/en cours → rien n'est lancé ; dérivé déjà prêt → confirmation de remplacement. Après lancement, le statut (en attente d'un emplacement FFmpeg, en cours avec %, prêt, échec avec l'erreur) est suivi dans la page, avec liens vers Jobs et la fiche ; **sélection multiple** (case par ligne ou vignette, « tout sélectionner » la page, raccourcis : voir « Sélection multiple : raccourcis ») et barre d'actions : déplacer vers un dossier, **supprimer** (confirmation indiquant le nombre et les médias sans droit de suppression), compte-rendu détaillé des échecs |
| Fiche média | droit `read` | **ID** de l'asset dans les informations techniques ; barre d'actions (télécharger l'original, déplacer vers…, relancer le traitement si l'indexation a échoué, supprimer ; un job de vignette, de proxy ou de pivot en échec se relance sur sa ligne de « Traitements »), lecteur vidéo (proxy) avec **timecode SMPTE** (cadence lue par ffprobe ; 25 i/s supposé et signalé pour les médias indexés avant) et raccourcis de montage (Espace/K, J/L ±5 s, ← → image par image, Maj+← → ±1 s, Début/Fin, M), vignette, statut d'indexation et des jobs avec avancement, informations techniques (image, cadence, entrelacement, codecs, conteneur, emplacement) et **métadonnées personnalisées** (paires clé/valeur lisibles par tous, ajoutées, modifiées ou retirées avec le droit `edit` ; erreurs signalées par champ ; actualisation automatique suspendue pendant la saisie), **renommage** en place sous le titre (`edit` ; Échap annule), section **Versions** (historique avec téléchargement de chaque version ; dépôt d'une nouvelle version avec commentaire, confirmation détaillant les conséquences et progression de l'envoi, `edit`), actualisation automatique pendant le traitement, relance globale ou par job — vignette, proxy (`edit`), suppression confirmée (`delete`) |
| Jobs | connectés (jobs des médias lisibles) | vignettes, proxys H.264 et formats pivot (média associé avec son **ID**) : état (échecs et jobs en cours marqués en marge), avancement, tentatives, dernière erreur (dépliable si longue), média associé, mise à jour en temps relatif (date exacte en infobulle) ; compteurs par état, filtres, pagination serveur, actualisation automatique. Relance d'un job en échec (`edit`) par le bouton « Relancer », le menu contextuel (clic droit, touche Menu ou Maj+F10) ou **« Relancer les échecs affichés »** (confirmation ; l'API refuse les relances en double). **« Supprimer le job »** dans le menu contextuel (droit `delete`) : confirmation nommant le job et le média, avec les conséquences selon l'état ; retire le job de la liste sans détruire le fichier produit ; un job en attente est annulé ; grisée avec la raison pour un job en cours d'exécution ou sans droit ; message de succès ou d'échec, liste et compteurs actualisés |
| Ingest | administrateurs (configuration) ; droit `upload` sur le dossier cible (adresse de connexion) ; droit `read` (suivi) | sections **Sources SRT** (état du flux et explication, adresse pour l'émetteur avec bouton Copier, port, latence, chiffrement, limites ; réception en cours : durée, volume, débit moyen, part des limites de durée et de taille, proxy en direct), **Destinations** (dossier de la médiathèque, stockage d'écriture, fichier enregistré MPEG-TS tel que reçu, format pivot des Paramètres) et **Enregistrements** (état, débit, raison de fin, erreur, relance de l'envoi ; **lecture** : « Regarder en direct » pendant la réception, puis, dès que le média est créé, **« Lire »** ouvre sur la page le **même lecteur que la fiche** (proxy définitif avec timecode et raccourcis ; en attendant, proxy provisoire ou état expliqué, actualisé jusqu'au proxy définitif) ; envoi en cours ou en échec : lecture indisponible, raison affichée). Le proxy définitif d'un ingest est le proxy en direct réassemblé et validé, sans second encodage (job « proxy en direct réutilisé ») ; le panneau d'aperçu de la médiathèque lit aussi le proxy provisoire. **Un seul lecteur vidéo** pour tous les médias lisibles (fiche, panneau du menu Médias, page Ingest) : le lecteur commun de Theia (timecode, durée, raccourcis K/J/L, image par image) ; pour un média d'ingest en direct (SRT, MXL) dont le proxy définitif n'est pas encore prêt, seule la source change (proxy provisoire HLS fMP4 chargé par MSE), avec l'état sous la vidéo (en direct, retard, terminé) ; dès que le proxy définitif est prêt, le même lecteur le lit. Création guidée en 3 étapes (source : nom, port libre proposé, phrase secrète avec « Générer » / « Afficher » ; destination ; vérification), **options SRT avancées repliées** (latence, chiffrement, limites), **« Tester la configuration »** avant d'enregistrer (liste de vérifications : paramètres, port libre, service, dossier, stockage). Actions explicites **Démarrer / Arrêter / Redémarrer l'écoute**, Tester, Modifier, Supprimer ; **confirmation** avant toute action ou modification qui interromprait une réception en cours. Phrase secrète jamais réaffichée après l'enregistrement |
| Stockage | administrateurs | **Stockages configurés** (protocole SMB/NFS, état de connexion expliqué, emplacement `//serveur/partage` ou `serveur:/export`, accès, espace avec jauge, dossier de la médiathèque, médias indexés et absents) ; bloc **Indexation** (état : jamais indexé, en attente, en cours avec progression, terminée, en pause, interrompue, en échec ; résumé, erreurs) avec une action principale selon l'état : **Indexer maintenant**, **Mettre en pause l'indexation** (le scan en cours s'arrête, médias déjà trouvés conservés), **Reprendre** ou **Relancer**. Parcours guidé **« Ajouter un stockage »** en 3 étapes (type SMB/NFS en cartes ; connexion avec champs propres au protocole, accès invité ou compte, exemples, aperçu de l'adresse et **« Tester la connexion »** avant d'enregistrer ; utilisation : nom, dossier, lecture seule ou écriture, indexation automatique), erreurs sous chaque champ, mot de passe jamais réaffiché (« Enregistré — masqué », « Remplacer le mot de passe »). Tester la connexion, Parcourir, Modifier, Déconnecter (confirmé), Supprimer |
| Paramètres | administrateurs | **format pivot** : profil (MXF XDCAM HD422 par défaut, MXF DNxHR HQ, MOV ProRes 422, ou aucun) avec description et taille estimée par minute, génération automatique des nouvelles vidéos ; la fiche média affiche l'état du pivot (avancement, format, « l'original est déjà au format pivot »), le téléchargement, « Générer le pivot », « Relancer le pivot » et « Régénérer au format actuel » (droit `edit`) |
| Déposer | droit `upload` sur au moins un dossier | plusieurs fichiers, progression, annulation, nouvelle tentative, suivi jusqu'à l'indexation |

**Une seule commande par action** : la recherche se fait par le champ de l'en-tête (toutes les pages, touche « / ») ; le dépôt par « Déposer » dans l'en-tête, ou « Déposer ici » dans un dossier de la bibliothèque (dossier présélectionné) ; « Nouvelle source SRT » et « Ajouter un stockage » sont en haut de leur page (les états vides y renvoient) ; une source se modifie par « Modifier » sur sa carte (destination comprise) ; la version actuelle d'un média se télécharge par « Télécharger l'original » (l'historique propose les versions précédentes) ; « Effacer les filtres » est dans la barre des filtres actifs. Vérifié par le parcours e2e.
| Activité | connectés ; journal d'audit pour les administrateurs | services, traitements en attente ou en échec, audit filtrable |
| Dossiers (explorateur, `#/folders`) | connectés (dossiers lisibles ; actions selon les droits) | arborescence avec icônes (dossier, cadenas en lecture seule), navigable au clavier (flèches, début/fin) ; fil d'Ariane ; contenu du dossier : sous-dossiers en vignettes puis médias (sélection multiple avec raccourcis, pagination) ; « Nouveau dossier », « Renommer », « Supprimer » (actions grisées sans le droit, avec la raison), conflits de noms signalés sur le champ ; glisser-déposer d'un ou plusieurs médias sur un dossier de l'arborescence, une vignette ou le fil d'Ariane (cibles autorisées en vert, refusées grisées, destination complète annoncée), confirmation pour les déplacements sensibles, « Annuler le déplacement » ; « Déplacer vers… » sans souris ; dossier vide, refus et erreurs expliqués ; « Gérer les accès » (droit de gestion) ; sélection multiple (« tout sélectionner », déplacer, supprimer avec confirmation) |
| Dossiers et droits (`#/admin/folders`) | administrateurs et responsables de dossier | rôles par utilisateur, exceptions `none` (ouvert depuis l'explorateur par « Gérer les accès ») |
| Utilisateurs | administrateurs | recherche (identifiant, e-mail ou groupe) et filtres (actifs, désactivés, administrateurs, mot de passe à changer, jamais connectés) ; création dans une boîte de dialogue (mot de passe généré, groupes, administrateur confirmé) ; menu « Actions » par ligne (bouton, clic droit, touche Menu) : droits effectifs, réinitialisation du mot de passe, activation, droits administrateur, **suppression définitive** avec confirmation saisie (« SUPPRIMER ») ; impossible sur son propre compte ou le dernier administrateur actif ; **sélection multiple** (son propre compte exclu, raccourcis ci-dessous) : désactiver, réactiver, supprimer (confirmation saisie avec le nombre de comptes) |
| Mon compte | connectés | mot de passe, sessions actives, tokens d'API (valeur affichée une seule fois) |

### Sélection multiple : raccourcis

Médiathèque (liste et mosaïque), contenu d'un dossier (explorateur) et Utilisateurs se comportent de la même façon.

| Geste | Effet |
|---|---|
| Case de la ligne, ou **Espace** sur la ligne active | coche / décoche cet élément ; les autres restent sélectionnés |
| **Ctrl + clic** (⌘ + clic sur Mac) sur une ligne | idem, sans ouvrir l'aperçu ni quitter la page |
| **Maj + clic** (sur la ligne ou sa case), **Maj + Espace** | ajoute la plage entre le dernier élément coché ou décoché (l'ancre) et celui-ci, **dans l'ordre affiché** (donc selon le tri en cours) ; plusieurs Maj + clic successifs partent de la même ancre |
| **Ctrl + A** (⌘ + A) avec le focus dans la liste | sélectionne tous les éléments **affichés** (la page courante ; Utilisateurs : les comptes filtrés, sauf le sien). Dans un champ de saisie (recherche…), Ctrl + A garde son rôle habituel : sélectionner le texte |
| **Échap** dans la liste | vide la sélection (dans la médiathèque, ferme d'abord l'aperçu s'il est ouvert) |
| « Tout sélectionner » / « Tout désélectionner » | case d'en-tête et bouton de la barre d'actions, utilisables à la souris et au clavier |

Cohérence : la sélection ne porte que sur des éléments affichés. Changer de page, de recherche, de filtre ou de tri
retire de la sélection les éléments qui ne sont plus affichés (aucune action groupée sur un élément invisible) et garde
les autres ; la plage suit l'ordre affiché. Dans l'explorateur, « Afficher plus » garde la sélection ; changer de
dossier la vide. Son propre compte n'est jamais ajouté par une plage ou Ctrl + A. Les droits sont signalés à la
confirmation (médias sans droit de suppression) et revérifiés par l'API pour chaque élément.

L'interface ne montre que les actions permises, mais **l'API revérifie chaque droit** : masquer un bouton n'est jamais un contrôle d'accès.

Sécurité :
- Le jeton de session est conservé dans `sessionStorage`, effacé à la fermeture de l'onglet. Il n'est jamais mis dans une URL ni journalisé.
- Une réponse 401 renvoie à la connexion, puis ramène à la page demandée. Une réponse 401 tardive, portant un ancien jeton, ne ferme pas la nouvelle session.
- En-têtes de `/ui` :
  - `Content-Security-Policy` stricte : scripts et styles du même domaine uniquement, aucun code en ligne, aucune ressource externe, pas d'affichage dans un cadre ;
  - `X-Content-Type-Options: nosniff` et `Referrer-Policy: no-referrer`.
- Les données du serveur sont insérées comme texte, jamais comme HTML. Les tests interdisent `innerHTML`, `eval` et `console`.

Accessibilité :
- lien d'évitement, focus placé sur le titre à chaque changement de page ;
- zones `aria-live` pour les messages, `aria-current` sur la page active de la navigation ;
- dialogues natifs (`<dialog>`) avec retour du focus à leur fermeture ;
- champs étiquetés, avec leurs erreurs liées par `aria-describedby` ;
- statuts affichés en texte et pas seulement en couleur ;
- thème « régie » sombre par défaut (travail sur l'image), thème clair ou automatique au choix, contrastes AA ; animations réduites si le système le demande ;
- pictogrammes SVG décoratifs (`aria-hidden`), le texte porte toujours le sens ;
- navigation au clavier dans la liste des médias (sélection, aperçu, ouverture) et dans le lecteur ; aide des raccourcis (`?`) ;
- mise en page adaptée dès 390 px, avec un menu repliable.

Fonctions non disponibles dans l'API, signalées comme telles à l'écran (jamais simulées) :
- taille et contenu des files de tâches, état des workers, filtre sur les dérivés en échec ;
- watchfolders locaux (les stockages SMB/NFS servent de watch folders : menu Stockage) ;
- annuaire des utilisateurs pour les responsables non administrateurs : il faut saisir l'identifiant de la personne ;
- sessions et tokens des autres utilisateurs ;
- déplacement de dossier, suppression de compte ;
- taille maximale d'import.

Tests :

```bash
pytest tests/test_ui.py      # service, en-têtes, règles de code, fichiers embarqués + tests JavaScript (node --test tests/ui/)
tests/e2e/run_ui_e2e.sh      # parcours de bout en bout dans Firefox sans affichage (ffmpeg, node ≥ 22, firefox)
```

Le scénario de bout en bout utilise un **serveur de démonstration** (`tests/e2e/ui_demo_server.py`) : vraie API et vrais workers FFmpeg, avec SQLite, un faux Redis et un stockage en mémoire. Ses comptes `*@demo.local` sont créés dans une base jetable. **Ne jamais l'utiliser en production.**

Le scénario vérifie, avec captures d'écran :
- la connexion et les erreurs d'identifiants ;
- un dépôt réel jusqu'aux dérivés, et un fichier invalide ;
- la bibliothèque et la fiche média ;
- un token affiché une seule fois ;
- la session révoquée et la déconnexion ;
- trois rôles : contributeur, lecteur, administrateur ;
- une suppression confirmée ;
- l'affichage mobile ;
- un serveur injoignable ;
- l'absence d'erreur JavaScript et de violation CSP dans la console.

## Authentification

> Toutes les routes exigent une session ou un token, sauf `/health`, `/ready`, `/auth/login` et la configuration initiale (`/setup`, fermée dès qu'un administrateur existe) ; les accès aux assets sont contrôlés par dossier (voir « Dossiers et permissions »).

### Comptes

- **Premier administrateur** : au premier démarrage, ouvrir l'interface (`/ui/`). Tant qu'aucun administrateur n'existe, elle affiche la page **Configuration initiale** : la personne choisit son **identifiant** (« @ » non obligatoire), une adresse e-mail facultative et son mot de passe. Dès qu'un administrateur existe, **même désactivé**, la page est fermée et `POST /setup` répond 409. Deux configurations simultanées : une seule réussit (verrou PostgreSQL).
- **Aucun compte par défaut**, dans aucun environnement : Theia ne crée jamais de compte au mot de passe connu. Les mots de passe connus (dont `adminadminadmin`) sont refusés partout (création, réinitialisation, changement, configuration initiale). Un identifiant `admin` n'est pas une adresse e-mail valide.
- **Autres comptes** : créés par un administrateur depuis l'écran « Utilisateurs » (`POST /users`). Le mot de passe initial, et tout mot de passe réinitialisé par un administrateur, **doit être changé à la première connexion** : jusque-là, l'API refuse toute route sauf `/auth/me`, `/auth/password` et `/auth/logout` (403, y compris avec un token d'API), et l'interface n'affiche que l'écran de changement. Le nouveau mot de passe doit être différent de l'ancien.
- Mots de passe stockés uniquement en hash scrypt salé ; jamais dans les logs ni l'audit. Audit : `initial_admin_created`, `user_created`, `user_updated`, `password_changed`, `access_denied` (`reason=setup_already_done`, `password_change_required`…).
- **Identifiant et e-mail** : chaque compte a un **identifiant de connexion** (2 à 64 caractères : lettres sans accent, chiffres, `.` `_` `-` `@`, commençant par une lettre ou un chiffre ; enregistré en minuscules, unique) et une **adresse e-mail facultative** (contact, unique si renseignée, vérifiée seulement si elle est saisie). « @ » est accepté mais jamais exigé. On se connecte avec l'identifiant ou avec l'e-mail du compte ; un identifiant ne peut pas être l'e-mail d'un autre compte (aucune ambiguïté). Les comptes créés avant cette séparation ont gardé leur e-mail comme identifiant (migration 0026) : rien ne change pour eux.
- **Recours en ligne de commande** (perte de tous les accès administrateur uniquement) : `python -m mam.cli create-user <identifiant> --admin [--email <e-mail>]`, mot de passe demandé de façon interactive. Ne pas l'utiliser pour la gestion courante.

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"…"}' | python -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
curl -H "Authorization: Bearer $TOKEN" localhost:8000/auth/me
```

| Route | Rôle |
|---|---|
| `GET /setup/status` / `POST /setup` | public : `needs_setup` ; création du premier administrateur, 409 dès qu'un administrateur existe |
| `POST /auth/login` | identifiant (`username`, ou l'adresse e-mail du compte ; l'ancien champ `email` reste accepté) + mot de passe ; renvoie `access_token` (`mam_sess_…`) et `expires_at` |
| `POST /auth/logout` | révoque la session courante |
| `GET /auth/me` | utilisateur connecté, dont `must_change_password` |
| `GET /auth/sessions` / `DELETE /auth/sessions/{id}` | sessions actives de l'utilisateur ; révocation |
| `POST /auth/password` | changement de mot de passe ; révoque les autres sessions et lève l'obligation de changement |
| `POST /tokens` / `GET /tokens` / `DELETE /tokens/{id}` | tokens d'API : création (valeur affichée une seule fois), liste, révocation (propriétaire, ou administrateur pour tout token) |
| `GET /users`, `POST /users` | administrateurs (session) **ou token d'API muni de la permission `users`** (créé par un administrateur, effectif tant qu'il le reste) : liste et création ; `group_ids` facultatif ; un token ne peut pas créer d'administrateur (403) ; création imposant un changement de mot de passe à la connexion suivante |
| `PATCH /users/{id}`, `DELETE /users/{id}` | administrateurs (session) : activation, droits admin, réinitialisation du mot de passe ; suppression définitive (sessions, tokens, accès directs, groupes supprimés ; médias conservés sans auteur ; audit conservé) — 400 sur soi-même, 409 sur le dernier administrateur actif |
| `POST /users/delete` | administrateurs (session) : suppression groupée `{"ids": [...]}`, chaque compte comme par `DELETE /users/{id}` (son propre compte refusé, dernier administrateur actif protégé) ; même réponse détaillée que `POST /assets/delete` |

| Code | Cause |
|---|---|
| 401 | jeton absent, inconnu, révoqué, expiré ou inactif trop longtemps ; compte désactivé ; identifiants invalides (même réponse que le compte existe ou non) |
| 403 | droits administrateur requis ; mot de passe actuel incorrect ; permission absente du token ; token utilisé sur une route qui exige une session |
| 409 | identifiant ou e-mail déjà utilisé ; limite de tokens actifs atteinte |
| 422 | identifiant ou e-mail invalide, mot de passe trop court |
| 429 | trop d'échecs de connexion (en-tête `Retry-After`) |
| 503 | Redis indisponible : connexion refusée faute de pouvoir compter les tentatives |

### Dossiers et permissions

Chaque asset appartient à un dossier, choisi à l'import (`folder_id`, par défaut `Médias`, créé par la migration 0006). Les droits du dossier s'appliquent à toutes les routes : dossiers, recherche, fiche, fichiers des médias, jobs, dépôt, relances, suppression. Un nouvel utilisateur n'a aucun accès tant qu'un administrateur ou un responsable de dossier ne lui en a pas attribué.

**Trois niveaux d'accès par dossier**, appliqués par l'API (testés : `tests/test_folder_levels.py`) :

| Niveau (`level`) | Rôle | Droits | Effet |
|---|---|---|---|
| **Interdit** (`forbidden`) | `none` | aucun | dossier et médias invisibles, y compris en recherche, dans les jobs et pour les fichiers (404, existence non révélée). Sur un sous-dossier : exception aux droits hérités |
| **Lecture seule** (`read_only`) | `reader` | read | consulter, rechercher, lire les médias, télécharger les originaux ; dépôt, modification et relance refusés (403, audité) |
| **Modification** (`modify`) | `editor` | read, upload, edit | en plus : déposer, modifier, relancer les traitements ; **pas** de suppression |

Rôles avancés, en plus des trois niveaux : `contributor` (read, upload : dépôt sans modification) et `manager` (tous les droits : supprimer, gérer le dossier et ses accès).

**Organisation des dossiers** (explorateur, contrôlée par l'API, testée : `tests/test_folders.py`) :

| Action | Droit exigé |
|---|---|
| Créer un sous-dossier | **Modification** (ou Gestion) sur le dossier parent ; dossier racine : administrateurs |
| Renommer, supprimer | Gestion du dossier, ou **Modification sur le dossier et sur son parent** (un sous-dossier en exception « Lecture seule » reste protégé) ; suppression d'un dossier **vide** seulement (contenu compté en entier, y compris ce que la personne ne voit pas ; message « 2 sous-dossier(s) et 3 média(s) »), et pas d'un dossier de destination d'une source d'ingest ou d'un stockage |
| Gérer les accès | Gestion du dossier (inchangé) |
| Déplacer un média | Modification sur le dossier d'origine et sur la destination (`POST /assets/{id}/move`) |

Noms : 1 à 255 caractères, espaces réduits, sans `/`, `\`, `.`, `..` ni caractère de contrôle ; un nom déjà pris à cet endroit est refusé **sans distinction de casse** (409). `GET /folders` renvoie pour chaque dossier `can_create_child` et `can_rename`. Un déplacement ne change que le classement dans Theia : le fichier physique (stockage objet ou SMB/NFS) n'est ni déplacé ni modifié ; métadonnées, dérivés, historique (audit `asset_moved`) et emplacement physique sont conservés. `GET /folders/{id}/move-impact?source_id=…` (Modification sur les deux dossiers) indique combien de personnes verraient, ne verraient plus le média ou changeraient de niveau — des nombres, jamais de noms ; l'interface demande confirmation si l'accès change ou si plusieurs médias sont déplacés.

- `PUT /folders/{id}/grants/{user_id}` accepte `{"level": "forbidden" | "read_only" | "modify"}` ou `{"role": ...}` (exactement l'un des deux, sinon 422). Les grants renvoient `role` et `level` (null pour un rôle avancé) ; chaque dossier renvoie votre accès effectif `access` (`read_only` ou `modify` ; un dossier interdit n'est pas listé).
- Sans aucun accès attribué sur le dossier ou ses parents : Interdit.
- Héritage : le grant le plus proche du dossier (lui-même, puis ses ancêtres) s'applique.
- `is_admin` : tous les droits partout, avec une session.
- Token : ses droits sont limités à ses permissions et à son dossier racine, et ne comprennent jamais `admin`.
- Dossier sans aucun droit : 404, sans révéler son existence. Droit insuffisant sur un dossier visible : 403, et la tentative est auditée.

| Route | Droit requis |
|---|---|
| `GET /folders`, `GET /folders/{id}` | au moins un droit (session ou token) ; réponse avec les droits effectifs |
| `POST /folders` | racine : `is_admin` ; sous-dossier : `admin` sur le parent (session) |
| `PATCH /folders/{id}` (renommer), `DELETE /folders/{id}` (vide seulement, sinon 409) | `admin` (session) |
| `GET /folders/{id}/grants`, `PUT`/`DELETE /folders/{id}/grants/{user_id}` | `admin` (session) |
| `GET /folders/{id}/group-grants`, `PUT`/`DELETE /folders/{id}/group-grants/{group_id}` | `admin` sur le dossier (session) ; même corps que les grants (`level` ou `role`) |
| `GET /audit?action=&outcome=&actor_user_id=&target_id=&before_id=&limit=` | administrateur (session) |

Déplacer un dossier n'est pas encore possible : il faudrait recalculer les chemins de tout le sous-arbre.

### Annuaire AD/LDAP (synchronisation des comptes)

Écran **Administration → Annuaire AD/LDAP** (administrateurs connectés ; API `/admin/ldap`). Tout se configure
dans l'interface, sans fichier à modifier, en **cinq sections numérotées** — 1. Connexion au serveur, 2. Authentification,
3. Recherche des utilisateurs, 4. Groupes (facultatif), 5. Synchronisation — avec les **étapes du paramétrage** en tête
(faite / à faire, jusqu'au test réussi et à l'activation), les champs **obligatoires marqués**, une aide et un exemple
par champ, les réglages rarement utiles **repliés** (« Options avancées » : certificat de l'autorité, filtre et attributs,
seuil de protection). Rien n'est prérempli qui pourrait être appliqué par erreur : le **type d'annuaire** (Active
Directory, OpenLDAP, autre) est à choisir et applique le filtre et les attributs conseillés ; le port vide prend la
valeur par défaut du chiffrement (636 / 389) ; « Proposer à partir du nom du serveur » suggère la base DN
(dc1.exemple.local → DC=exemple,DC=local). Un échec de « Tester la connexion » est suivi d'un **« Que faire ? »**
(pare-feu, nom du certificat, autorité, couple chiffrement / port, compte, base DN, type d'annuaire). Après
l'enregistrement, la **suite** est indiquée : activer, attendre la première synchronisation, ou « Synchroniser
maintenant » si les changements portent sur la connexion, la recherche, les groupes ou la règle des absents
(« Modifications non enregistrées » tant que le formulaire diffère de la configuration enregistrée) ; seule la clé de chiffrement `MAM_SECRET_KEY` vient de l'environnement
(générée par `scripts/install.sh`, secret Swarm `mam_secret_key`).

| Réglage | Comportement |
|---|---|
| Serveur | adresse (nom DNS présent dans le certificat), port, **LDAPS** (636) ou **StartTLS** (389) — jamais de connexion en clair ; certificat du serveur et nom toujours vérifiés (autorité du système, ou certificat d'autorité PEM fourni) |
| Compte de service | DN ou nom principal (`svc-theia@exemple.local`), en lecture seule ; mot de passe **chiffré en base** (Fernet, clé `MAM_SECRET_KEY` hors base), **jamais réaffiché** ni journalisé ; « Effacer le mot de passe enregistré » désactive la synchronisation |
| Comptes | base DN, filtre (modèle AD : personnes actives, comptes désactivés dans AD exclus), attributs : identifiant stable (`objectGUID` / `entryUUID`), identifiant de connexion (`sAMAccountName` / `uid`), e-mail (`mail`), groupes (`memberOf`). Modèles « Active Directory » et « OpenLDAP » |
| Groupes | correspondance *groupe de l'annuaire (DN)* → *groupe Theia* (et donc ses droits par dossier) ; appartenance directe ; les ajouts manuels dans Theia ne sont jamais retirés |
| Fréquence | **une fois par jour par défaut** ; de 15 min à 7 jours ; « Synchroniser maintenant » à tout moment |
| Comptes absents | **Signaler** (par défaut : marqués « Absent de l'annuaire ») ou **Désactiver** (sessions fermées ; réactivés s'ils réapparaissent). Jamais supprimés. Seuil de protection (20 % par défaut) : si plus de comptes disparaissent d'un coup (base DN ou filtre modifiés par erreur), aucun n'est désactivé |

Validation à la saisie (champs signalés) puis **« Tester la connexion »** : connexion, chiffrement et certificat,
compte de service, recherche et attributs, avec un aperçu de 5 comptes ; chaque erreur est expliquée (port fermé,
nom introuvable, autorité inconnue ou certificat incomplet, nom absent du certificat, mauvais port pour LDAPS,
identifiants refusés, base DN introuvable, filtre refusé).

**Synchronisation** (worker indexer, fil `ldap-sync` ; verrou Redis : une seule à la fois, même à plusieurs) :

- correspondance par **identifiant stable** : relancer ne crée aucun doublon ; un renommage ou un déplacement
  dans l'annuaire met à jour le compte existant ;
- chaque compte est validé dans sa propre transaction : une **interruption** (service arrêté) laisse un état
  cohérent, l'exécution est marquée « Interrompue » et la suivante complète le reste (nouvel essai au plus tard
  une heure après un échec) ;
- les absences ne sont traitées qu'après une lecture **complète et sans erreur** de l'annuaire (jamais si elle
  échoue ou ne renvoie aucun compte) ;
- les **comptes locaux** (dont les administrateurs locaux) ne sont **jamais modifiés ni désactivés** ; un compte de
  l'annuaire dont l'identifiant ou l'e-mail est déjà pris par un compte local est signalé et ignoré ; un compte de
  l'annuaire nommé administrateur dans Theia est seulement signalé, jamais désactivé automatiquement ;
- « Synchroniser maintenant » est refusé (409) si une synchronisation est déjà en cours ou demandée.

Suivi : dernière exécution (date, déclenchement, résultat, comptes lus / créés / mis à jour / absents / désactivés,
groupes modifiés, erreurs par compte), historique et liste des comptes absents. Page Utilisateurs : badges
« Annuaire » et « Absent de l'annuaire », filtres correspondants. Audit : `ldap_config_updated` (noms des champs
changés, jamais de valeur secrète), `ldap_test`, `ldap_sync_requested`, `ldap_sync`, `ldap_user_created`,
`ldap_user_updated`, `ldap_user_disabled`, `login_directory_unavailable`.

**Connexion des comptes de l'annuaire** : avec leur mot de passe de l'annuaire, vérifié à chaque connexion par un
bind LDAP chiffré avec leur DN, puis relecture de leur propre entrée avec le filtre (compte sorti du périmètre ou
désactivé dans AD : refusé) ; aucun mot de passe de l'annuaire n'est stocké. Leur mot de passe ne se change ni ne se
réinitialise dans Theia. Annuaire injoignable : 503 « annuaire injoignable », les **comptes locaux restent
utilisables** (garder au moins un administrateur local). Synchronisation désactivée : connexion des comptes de
l'annuaire refusée.

Limites : appartenance aux groupes **directe** (groupes imbriqués d'AD non suivis) ; un seul annuaire ; essais
réels sur OpenLDAP (LDAPS et StartTLS, `tests/test_ldap_real.py`, e2e), Active Directory simulé (objectGUID binaire,
filtre `userAccountControl`) : à valider sur votre domaine avec « Tester la connexion ».

### Groupes et droits hérités

Un **groupe** réunit des comptes qui ont besoin des mêmes accès : on lui attribue des accès sur des dossiers (mêmes niveaux et rôles que pour une personne : Interdit, Lecture seule, Modification, Dépôt, Gestion du dossier) et ses membres en héritent, **en plus de leurs accès directs**. Un compte peut appartenir à plusieurs groupes.

**Règles d'héritage** (appliquées par l'API, `mam/permissions.py`, dans cet ordre) :

| # | Règle |
|---|---|
| 1 | **Sources** : les accès attribués directement à la personne, et ceux de chacun de ses groupes. |
| 2 | **Par source**, l'accès attribué le plus proche du dossier s'applique (sur le dossier, sinon sur le parent le plus proche). Un « Interdit » attribué à un **groupe** sur un sous-dossier annule seulement ce que **ce groupe** donnait par héritage ; il n'affecte ni les autres groupes ni les accès directs. |
| 3 | **Cumul** : les droits des sources s'additionnent. Les rôles étant emboîtés (Lecture seule ⊂ Dépôt ⊂ Modification ⊂ Gestion), le résultat est **le rôle le plus permissif** parmi les sources — jamais un droit qu'aucune source ne donne seule. |
| 4 | **Conflit avec un Interdit direct** : si l'accès direct le plus proche de la personne est « Interdit », elle n'a **aucun accès** à ce sous-arbre, quels que soient ses groupes (exclusion individuelle explicite). Un accès direct autre qu'Interdit ne réduit pas ce qu'un groupe donne : pour restreindre un membre, lui attribuer « Interdit » ou le retirer du groupe. |
| 5 | Un groupe ne donne **jamais** le rôle d'administrateur global (attribut du compte). Les tokens d'API restent limités à leurs permissions et à leur sous-arbre, quels que soient les groupes. |
| 6 | Les droits sont recalculés à chaque requête : ajouter, retirer un membre ou supprimer un groupe prend effet immédiatement. |

Exemple : *Rédaction* a Modification sur Actualités et Interdit sur Actualités/Confidentiel ; *Direction* a Lecture seule sur Actualités. Un membre des deux lit Confidentiel (Direction) ; un membre de Rédaction seule ne le voit pas. Si une personne a un Interdit direct sur Confidentiel, elle ne le voit pas, même membre de Direction.

| Route | Accès |
|---|---|
| `GET /groups` | administrateur, ou responsable (« Gestion ») d'au moins un dossier (session) |
| `POST /groups`, `GET`/`PATCH`/`DELETE /groups/{id}` | administrateur (session) ; nom unique (409) ; supprimer retire appartenances et accès du groupe |
| `PUT`/`DELETE /groups/{id}/members/{user_id}` | administrateur (session) ; ajout idempotent |
| `GET /users/{id}/access` | administrateur : droits effectifs du compte par dossier, avec leur **origine** (direct, groupe, hérité de quel dossier) et la **règle** appliquée (`single`, `union`, `direct_forbidden`, `admin`) |
| `GET /auth/me/access` | soi-même (session) : mes groupes et mes droits effectifs |

`GET /users` et `GET /auth/me` renvoient les groupes du compte. Toutes les opérations sont auditées (`group_created`, `group_updated`, `group_deleted`, `group_member_added/removed`, `group_grant_set/removed`, refus `access_denied`). Données : tables `groups`, `group_members`, `group_folder_grants` (migration 0020, ajouts seulement : les droits existants sont inchangés).

**Interface** : menu **Groupes** (administrateurs), présenté comme **Utilisateurs** : « Nouveau groupe » (boîte de dialogue), recherche (nom, description, sans casse ni accents), filtres avec compteurs (avec / sans membre, avec / sans accès), liste (membres, accès par dossier, date de modification) avec « Gérer » et un menu **Actions** (bouton, clic droit, touche Menu ou Maj+F10 : gérer, renommer, supprimer) ; **sélection multiple** (cases, Maj + clic, Ctrl/Cmd + clic, Ctrl/Cmd + A, Échap) et **suppression groupée** (confirmation nommant les groupes, membres concernés, mot « SUPPRIMER » à saisir, compte-rendu des échecs) ; fiche du groupe : nom, membres et accès par dossier ; états de chargement, liste vide, aucun résultat et erreur avec « Réessayer » ; tableau adapté aux écrans étroits ; **Dossiers et droits** affiche et modifie aussi les accès des groupes sur un dossier ; **Utilisateurs** montre les groupes de chaque compte et un bouton **Droits effectifs** (dossier, accès effectif, origine, règle) ; **Mon compte** affiche « Mes groupes et mes droits ». Tests : `tests/test_groups.py`, parcours e2e « Groupes ».

### Audit

Table `audit_events` (sans clé étrangère, pour survivre aux suppressions) et ligne de log `event=audit` pour chaque événement. Chaque événement est validé dans sa propre transaction. Si l'écriture en base échoue, la requête continue et la ligne de log reste.

Actions enregistrées :
- connexion : `login`, `login_failed`, `login_blocked`, `logout`, `session_revoked`, `password_changed`, `password_change_failed` ;
- utilisateurs : `user_created`, `user_updated`, `user_deleted` (identifiant seulement, jamais l'e-mail) ;
- tokens : `token_created`, `token_revoked` ;
- dossiers et droits : `folder_created`, `folder_renamed`, `folder_deleted`, `grant_set`, `grant_removed` ;
- médias : `asset_uploaded` ;
- refus : `access_denied`.

`outcome` vaut `denied` pour les refus. Aucune rétention automatique pour l'instant.

### Tokens d'API

Pour les scripts et intégrations. Création depuis une session de connexion :

```bash
curl -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' localhost:8000/tokens \
  -d '{"name":"import nocturne","scopes":["upload"],"expires_in_days":30}'
# → {"token":"mam_pat_…", "prefix":"mam_pat_AbCd", ...}   la valeur n'est plus jamais affichée
curl -H "Authorization: Bearer mam_pat_…" -F title=… -F file=@… localhost:8000/assets
```

- Permissions : `read` (consulter, rechercher), `upload` (déposer), `edit`, `delete`. `edit` et `delete` serviront aux routes de modification et de suppression.
- Les droits effectifs sont ceux du token, limités à ceux de son propriétaire. Aucune permission ne donne les droits d'administration.
- Un token ne peut pas gérer le compte : `/tokens`, `/auth/sessions`, `/auth/password`, `/auth/logout` et `/users` exigent une session (403 avec un token). Seul `/auth/me` est accepté.
- Expiration obligatoire (au plus `API_TOKEN_MAX_DAYS`). Révocation immédiate. Un token est aussi refusé dès que son propriétaire est désactivé.
- Changer son mot de passe ne révoque **pas** ses tokens : en cas de compromission, les révoquer avec `DELETE /tokens/{id}`.
- Stockage : seul le SHA-256 est conservé. `prefix` (12 premiers caractères) sert seulement à reconnaître un token.
- Audit : `token_created`, `token_revoked`, `access_denied` (`scope_missing`, `session_required`), avec `token_id`, jamais la valeur.
- `root_folder_id` (optionnel) limite le token à un sous-arbre. Le dossier doit être visible par le créateur. Supprimer ce dossier supprime le token.

Sécurité :
- Mots de passe hachés avec scrypt, sel aléatoire. Jetons de session aléatoires, dont seul le SHA-256 est stocké.
- Désactiver un compte ou réinitialiser son mot de passe révoque toutes ses sessions.
- Un administrateur ne peut pas se désactiver ni se retirer les droits.
- Limitation des tentatives par compte (identifiant du compte haché dans Redis : un seul compteur, que l'on saisisse l'identifiant ou l'e-mail) et par IP. L'IP est celle de la connexion : derrière un proxy, lancer uvicorn avec `--proxy-headers --forwarded-allow-ips=…`. Redis indisponible : la connexion est refusée (503).
- Audit : lignes de log `event=audit` (`login`, `login_failed`, `login_blocked`, `logout`, `session_revoked`, `password_changed`, `user_created`, `user_updated`, `access_denied`), avec identifiants d'utilisateur et de session, jamais de mot de passe, de jeton ni d'e-mail. Une table d'audit est prévue à l'étape 15.

## Métadonnées descriptives (champs TV standards et schéma configurable)

Chaque média a une section **Informations de production** sur sa fiche : saisie avec le droit **Modification**, lecture avec **Lecture seule**, rien sur un dossier **Interdit** (contrôles faits par l'API). Les champs sont définis dans **Paramètres → Champs de métadonnées** (administrateurs). Les métadonnées libres clé/valeur restent disponibles à côté (« Métadonnées personnalisées »).

| Point | Comportement |
|---|---|
| Champs TV standards | Fournis à l'installation : Description (texte long), Mots-clés, Émission, Journaliste / auteur, Date de tournage, Lieu de tournage, Droits / copyright. Ni supprimables ni modifiables dans leur clé ou leur type ; libellé, aide, ordre et caractère obligatoire modifiables ; archivables. |
| Champs ajoutés | Types : texte court (500 car.), texte long (5 000), nombre, date (AAAA-MM-JJ), liste de choix (100 choix), mots-clés (30 × 50 car.). Clé stable (`[a-z][a-z0-9_]`, 2 à 40 caractères, proposée depuis le libellé), 60 champs au plus. |
| Obligatoire | Vérifié quand on enregistre la fiche ; le dépôt, l'ingest et l'indexation des stockages ne sont jamais bloqués. La fiche signale les champs obligatoires vides. |
| Modifier le schéma | Type non modifiable une fois un champ renseigné (créer un autre champ) ; choix encore utilisé non retirable (409, nombre d'assets) ; **archiver** masque le champ (fiche, recherche) en conservant les valeurs, qui réapparaissent à la réactivation ; **supprimer** n'est possible que pour un champ ajouté jamais renseigné. Ordre : ↑ ↓ dans Paramètres. |
| Recherche | `q` (barre de recherche) cherche aussi dans la description, les mots-clés, l'émission, l'auteur, le lieu, les droits et le texte des champs ajoutés (mots entiers, analyse française ; le titre reste prioritaire). Filtres exacts, majuscules et accents indifférents (bloc « Filtres de métadonnées » de la bibliothèque, ou `GET /assets`) : `tag`, `programme`, `author`, `location`, `shot_from` / `shot_to` (date de tournage incluse), `field=clé=valeur` (tout champ, répétable). |
| Index | Champs standards mappés explicitement ; champs ajoutés regroupés dans `meta_text` (plein texte) et `meta_kv` (« clé=valeur », filtres exacts), sans champ Elasticsearch par champ ajouté : mapping strict, aucune explosion du nombre de champs, aucun réindexage quand on ajoute un champ. Archiver ou réactiver un champ resynchronise les assets concernés. Limite : pas de filtre par intervalle sur un nombre ou une date d'un champ ajouté (filtre exact seulement). |
| Repli SQL (Elasticsearch indisponible) | Mêmes filtres sur PostgreSQL (valeurs JSON, casse et accents indifférents) ; `q` cherche les mots en sous-chaîne dans les valeurs des champs texte, sans racinisation. |

Données : table `metadata_fields`, colonne `assets.fields` (JSON), migration 0019 (ajouts seulement). Tests : `tests/test_metadata_fields.py`, parcours e2e « Métadonnées descriptives ». **Déploiement : relancer `python -m mam.cli reindex`** (mapping v3), sinon les documents contenant les nouveaux champs sont refusés par l'ancien index jusqu'à la reconstruction.

## Recherche : synchronisation vers Elasticsearch

Flux : écriture ORM (asset ou dérivé) → ligne `search_outbox` dans la même transaction → relais (dans search-sync) → tâche Redis `search:sync` → relecture de l'asset dans PostgreSQL → document Elasticsearch.

- **Index** : alias `ES_INDEX_ALIAS` vers `<alias>-v1`, créé au démarrage de search-sync s'il n'existe pas.
  - Mapping `strict` : tout champ non déclaré est refusé.
  - Titre analysé en français (élisions, accents, mots vides, racinisation légère), noms de fichiers découpés sur `. _ -`.
  - Champs indexés : titre, nom de fichier, type MIME et famille, type détecté, statut, taille, durée, dimensions, dossier et ses ancêtres (`folder_path`, pour le filtrage par droits), dérivés prêts, dates, version, métadonnées descriptives (champs TV standards sous leur nom ; champs ajoutés dans `meta_text` et `meta_kv`, voir « Métadonnées descriptives »).
  - Jamais le contenu des fichiers ni la clé de stockage.
- **Cohérence** : la version du document est `assets.version`, en versionnement externe `external_gte`. Une synchronisation rejouée en retard ne peut pas écraser une version plus récente. Un asset supprimé est supprimé de l'index.
- **Aucune perte de changement** : une ligne d'outbox n'est supprimée qu'une fois sa tâche mise en file. Si une synchronisation du même asset est déjà en file ou en cours, la ligne est gardée et retentée au tour suivant. Si Redis est indisponible, la transaction est annulée et la ligne reste.
- **Elasticsearch indisponible** : search-sync ne démarre pas (le conteneur redémarre). En cours de route, les tâches échouent après `TASK_MAX_RETRIES` tentatives et vont dans la liste des échecs de la file `search`. L'index reste en retard jusqu'au prochain changement de l'asset ou à la réparation quotidienne (voir ci-dessous). Aucune donnée n'est perdue : PostgreSQL reste la référence.
- **Docker Swarm** : Elasticsearch à un nœud, épinglé sur le nœud `mam.data` (volume local `mam_esdata`) ; tas
  Java 512 Mo, limite 1,5 Go par défaut ; `node.store.allow_mmap=false` évite de régler `vm.max_map_count`.
- **Sécurité** : authentification activée, mot de passe en secret (`ES_PASSWORD` ; Swarm : secret `mam_es_password`). HTTP sans TLS en local, TLS et compte applicatif dédié en production (étape 26). Elasticsearch n'est jamais exposé hors du cluster.

### Reconstruction de l'index

L'index se reconstruit entièrement depuis PostgreSQL :

```bash
python -m mam.cli reindex             # reconstruction complète, sans interruption de la recherche
python -m mam.cli reindex --repair    # réparation différentielle, en place
# options : --batch-size N (défaut 500), --keep-old (garder l'ancien index après la bascule)
docker compose run --rm search-sync python -m mam.cli reindex   # Compose
scripts/swarm.sh reindex                                        # Swarm (job ponctuel)
```

| Mode | Quand | Fonctionnement |
|---|---|---|
| reconstruction | après un changement de mapping (nouvelle `MAPPING_VERSION`), une perte ou une corruption de l'index | voir ci-dessous |
| `--repair` | chaque nuit si planifié (cron du nœud : `scripts/swarm.sh reindex --repair` en Swarm, `docker compose exec -T search-sync python -m mam.cli reindex --repair` en Compose ; docs/deployment.md, chapitre 9), ou après une panne d'Elasticsearch | indexe les assets manquants, met à jour les documents dont la version est inférieure à celle de PostgreSQL, supprime les documents d'assets disparus. Une seconde passe n'écrit rien |

Étapes d'une reconstruction :
1. Création d'un nouvel index `<alias>-v<mapping>-<date>-<suffixe>`, rempli depuis PostgreSQL par lots (pagination par clé, mémoire bornée).
2. Bascule atomique de l'alias : la recherche passe d'un index à l'autre sans interruption.
3. Rattrapage des changements écrits par search-sync dans l'ancien index pendant la construction, par une réparation sur le nouvel index.
4. Suppression des anciens index, sauf avec `--keep-old`.

Garanties :
- Toutes les écritures utilisent les versions externes : la reconstruction ne peut jamais écraser un document plus récent écrit en parallèle par search-sync.
- Si une erreur d'indexation survient pendant la construction, le nouvel index est supprimé **avant** toute bascule : l'index en service reste intact.
- Un verrou Redis (`mam:lock:reindex`, une heure) et `concurrencyPolicy: Forbid` empêchent deux exécutions simultanées.
- Codes de sortie : `0` succès, `1` erreurs d'indexation (détail sur la sortie d'erreur), `2` exécution déjà en cours.
- Pendant la construction, l'ancien et le nouvel index coexistent : prévoir l'espace disque pour deux copies.

## Jobs FFmpeg en conteneurs dédiés

Sous Docker Compose (`FFMPEG_RUNNER=docker`, défaut), **chaque job FFmpeg — vignette ou proxy — s'exécute dans son propre conteneur**, supprimé à la fin du job. Tests : `tests/test_ffmpeg_slots.py`, `tests/test_launcher.py`, `tests/test_ffmpeg_containers.py`.

```
transcoder (worker) ──HTTP + jeton──▶ ffmpeg-launcher ──socket Docker──▶ conteneur FFmpeg du job
      │  télécharge la source, envoie le résultat                         (aucun réseau, /work/<job> seul)
      └──────────── volume mam-ffmpeg-work : /work/<job>/ ─────────────────┘
```

| Point | Comportement |
|---|---|
| Isolation | Seul `ffmpeg-launcher` a le socket Docker. Il n'expose que « exécuter ce job FFmpeg » (jeton `LAUNCHER_TOKEN`, port non publié) et construit lui-même le conteneur : image fixe, point d'entrée `ffmpeg`, **aucun réseau**, système de fichiers en lecture seule (`/tmp` en mémoire), utilisateur 10001, toutes capacités retirées, `no-new-privileges`, et pour **seul montage le sous-dossier du job** dans le volume de travail. Tout chemin hors de `/work/<job>/` est refusé. Le conteneur ne voit ni le stockage S3 ni ses identifiants : le worker télécharge la source et envoie le résultat. |
| Limite | **8 conteneurs actifs au maximum**, tous workers et réplicas confondus : une place par job dans Redis (`mam:ffmpeg:slots`). `FFMPEG_MAX_CONTAINERS` la réduit (défaut 4) ; une valeur supérieure à 8 est ramenée à 8. Le lanceur refuse aussi au-delà (429), en seconde barrière. |
| Proxys en direct (ingest) | File dédiée `derive-live` : un proxy en direct garde sa place pendant toute la réception, il ne peut donc prendre que **limite − 1 places** (1 si la limite vaut 1 ; `FFMPEG_LIVE_MAX` peut réduire ce quota) — il reste toujours une place pour les vignettes, proxys et formats pivot. Servi en premier dans ce quota (le direct n'attend pas). Constat du test de charge (`scripts/loadtest/RESULTS.md`) : avec 2 places et 2 ingest, aucune vignette ni aucun proxy ne démarrait pendant toute la réception. |
| Priorités | Vignettes (< 1 s) et proxy d'un ingest réutilisant le proxy en direct (quelques secondes) en tête de la file `derive` ; proxys complets et formats pivot dans l'ordre d'arrivée. |
| API | `API_WORKERS` processus uvicorn (défaut 2) : un seul processus saturait un cœur au test de charge. Métriques Prometheus agrégées entre processus (`PROMETHEUS_MULTIPROC_DIR`, dossier en mémoire : le premier processus sert `/metrics` pour tous). Sessions, jetons et limiteur de connexion dans Redis/PostgreSQL : rien de propre à un processus. Limites mémoire : `API_MEMORY`, `POSTGRES_MEMORY`, `MINIO_MEMORY`, `REDIS_MEMORY`. |
| Protection contre la surcharge | Limite effective = min(configurée, 8, ⌊80 % de la mémoire du serveur / mémoire par conteneur⌋, ⌊CPU du serveur / CPU par conteneur⌋), journalisée au démarrage (`launcher_ready`). Exemple : serveur 4 vCPU / 7,6 Go, conteneurs 1 vCPU / 768 Mo, `FFMPEG_MAX_CONTAINERS=8` → 4. |
| Ressources par conteneur | `FFMPEG_CONTAINER_CPUS` (défaut 1), `FFMPEG_CONTAINER_MEMORY` (768m, sans swap), `FFMPEG_CONTAINER_PIDS` (128). Durée : vignettes `FFMPEG_TIMEOUT_SECONDS` ; proxys et pivot **sans durée fixe**, conteneur arrêté seulement si FFmpeg ne progresse plus (`FFMPEG_IDLE_TIMEOUT_SECONDS`) ou au plafond `FFMPEG_MAX_JOB_SECONDS` ; conteneur toujours supprimé à la fin (succès, échec, inactivité, déconnexion) ; échec : statut, message de FFmpeg et relance (page Jobs, fiche). |
| File d'attente | Un fil du worker **prend une tâche seulement après avoir obtenu une place** : les jobs excédentaires restent `pending` dans la file (page Jobs) et démarrent dès qu'une place se libère. Le worker a autant de fils que de places. |
| Fin du job | Le conteneur est **toujours supprimé** : succès, échec FFmpeg (fin de stderr conservée dans l'erreur du job), délai dépassé (conteneur tué, job retenté puis en échec), appelant déconnecté. Le dossier du job est supprimé. Statut, avancement et erreur restent en base (page Jobs) ; le cycle de vie est journalisé (`ffmpeg_container_started`, `ffmpeg_container_removed` avec code de sortie et durée → logs dans Grafana). |
| Arrêt ou plantage d'un worker | Ses places reviennent seules à l'expiration du bail (60 s, renouvelé toutes les 20 s pendant le job). Le flux HTTP coupé, le lanceur supprime le conteneur ; la tâche est reprise par la file après `TASK_VISIBILITY_TIMEOUT`. |
| Redémarrage du lanceur | Au démarrage, il supprime tous les conteneurs de jobs restants (étiquette `mam.ffmpeg-job`), puis toutes les 30 s les orphelins et ceux qui dépassent la durée maximale. Les jobs interrompus sont repris par la file. |

Mise en place : `LAUNCHER_TOKEN` (secret) et `DOCKER_GID` (groupe du socket : `stat -c %g /var/run/docker.sock`) dans `.env` ; l'image des jobs est celle du service transcoder (`FFMPEG_JOB_IMAGE`, défaut `mam-transcoder:latest`, à adapter si `COMPOSE_PROJECT_NAME` n'est pas `mam`). Docker ≥ 26 requis (montage d'un sous-dossier de volume). Pour plus de débit : `FFMPEG_MAX_CONTAINERS` (jusqu'à 8) et ressources par conteneur, dans la limite des ressources du serveur ; `--scale transcoder=N` n'augmente pas la limite globale.

#### Accélération NVIDIA (NVENC)

Pour chaque job de **proxy**, le transcoder choisit l'encodeur selon la disponibilité **réelle** de NVENC, la simple présence d'une carte ne suffisant pas :

| Étape | Vérification |
|---|---|
| 1. Encodeur | FFmpeg de l'image des jobs compilé avec `h264_nvenc` (FFmpeg 7.1 de Debian 13 : oui). |
| 2. GPU attribué | Le lanceur crée un **conteneur d'essai** avec la même image et les mêmes restrictions, auquel il attribue le GPU (`device_requests` NVIDIA, capacités `video,compute,utility`). Sans runtime NVIDIA sur l'hôte, Docker refuse : mode actuel. |
| 3. Encodage d'essai | Le conteneur encode 10 images en `h264_nvenc`, ce qui vérifie le pilote, `libnvidia-encode` et l'ouverture d'une session NVENC. Le conteneur est supprimé ensuite et compte dans la limite des 8 (aucun essai si elle est atteinte). |

Le résultat est mis en cache `FFMPEG_NVENC_CHECK_SECONDS` (300 s). Ensuite :

- **NVENC disponible** : le job est lancé avec le GPU. Paramètres identiques : désentrelacement et mise à l'échelle sur le CPU, H.264 High 4:2:0, même hauteur maximale, même cadence, même audio AAC stéréo 48 kHz, même MP4 `faststart`. La qualité est traduite : CRF x264 → `-rc vbr -cq` (même valeur), preset x264 → `p1`…`p7` (veryfast → p3).
- **Échec de NVENC** (au démarrage, en cours, ou sortie illisible dans un navigateur ou plus courte que la source) : l'erreur est journalisée (`nvenc_fallback`), le fichier partiel est supprimé et le proxy est **refait entièrement en mode actuel**, puis vérifié comme d'habitude (lecture web, durée complète). NVENC n'est pas réessayé avant la prochaine vérification.
- **Format pivot** (MPEG-2 XDCAM, DNxHR, ProRes) : toujours en mode actuel, car NVENC n'encode que le H.264, le HEVC et l'AV1. Vignettes : inchangées.
- **Détails du job** (page Jobs, fiche de l'asset) : « Encodage : NVENC (NVIDIA) » ou « Encodage : mode actuel (sans NVIDIA) », avec la raison et la bascule éventuelle.

La limite de 8 conteneurs et les limites CPU/RAM par conteneur ne changent pas. Une carte grand public limite aussi le nombre de sessions NVENC simultanées ; au-delà, la session est refusée, et le job bascule en mode actuel.

Pour activer NVENC sur un serveur avec une carte NVIDIA : `scripts/install.sh` le fait automatiquement lorsque le pilote fonctionne (détection, installation du toolkit, encodage d'essai ; voir docs/installation.md §3). À la main :
1. installer le pilote NVIDIA et `nvidia-container-toolkit` ;
2. lancer `sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker` ;
3. vérifier avec `docker run --rm --gpus all,capabilities=video mam-transcoder:latest -hide_banner -f lavfi -i color=s=256x256:d=1 -c:v h264_nvenc -f null -` ;
4. redémarrer `ffmpeg-launcher`.

Aucune autre configuration n'est nécessaire. Sous Swarm, le lanceur crée les conteneurs de jobs sur son propre nœud : il faut y placer le lanceur, sur un nœud avec un GPU (contrainte de placement). En mode `FFMPEG_RUNNER=local`, le conteneur transcoder doit lui-même recevoir le GPU (`deploy.resources.reservations.devices`).

⚠ Le lanceur accède au socket Docker (équivalent root sur l'hôte) : il est seul à le faire, sans port publié, avec une API qui ne permet que des conteneurs FFmpeg restreints. **Docker Swarm** : même mécanisme, le lanceur et le transcoder étant épinglés sur le nœud média (docs/deployment.md, « Jobs FFmpeg dans Swarm »).

## Ingest de flux SRT

Le menu **Ingest** reçoit des vidéos en direct via **SRT** et les enregistre dans la médiathèque ; pendant la réception, un **proxy en cours de création** est lisible dans le navigateur (voir plus bas). Tests : `tests/test_ingest_api.py`, `tests/test_ingest_recorder.py` (dont un vrai flux SRT émis par FFmpeg), `tests/test_live_proxy.py`, parcours e2e « Ingest SRT » (lecture du direct dans Firefox).

```
émetteur (OBS, encodeur, ffmpeg) ──SRT/UDP chiffré──▶ service ingest (FFmpeg en écoute, copie sans réencodage)
                                                        │ /ingest/<enregistrement>/stream.ts ──▶ proxy en direct (HLS H.264)
                                                        ▼ fin du flux
                                   stockage objet ◀── finalisation ──▶ asset (dossier cible) ──▶ file « index » ──▶ vignette, proxy
```

| Point | Comportement |
|---|---|
| Test et redémarrage | `POST /ingest/sources/test` (administrateurs) : vérifie une configuration sans l'enregistrer — paramètres SRT (erreurs par champ), port libre dans la plage, service d'enregistrement joignable, dossier et stockage de destination — et renvoie l'adresse pour l'émetteur. `POST /ingest/sources/{id}/restart` : redémarre l'écoute (réception en cours arrêtée, reçu enregistré ; 409 si la source est arrêtée). Audit `ingest_source_restarted` |
| Architecture | Couche séparée de l'API : `mam/ingest/connectors.py` définit l'interface commune (validation des paramètres, commande d'enregistrement, diagnostic, adresse) et un registre ; `srt.py` est le premier connecteur. Un nouveau protocole (MXL, RTMP…) = un connecteur enregistré, sans toucher à l'API, au modèle ni au service. Les paramètres propres au protocole sont rangés dans `ingest_sources.config` (migration 0010). |
| Service `ingest` | Un fil par source active : FFmpeg en mode *listener*, flux MPEG-TS **enregistré tel quel** (`-c copy`). Indépendant des workers de transcodage : une file FFmpeg saturée n'interrompt pas la réception ; l'enregistrement n'occupe pas de place parmi les 8 conteneurs de transcodage. **Une seule instance** (les ports d'écoute ne se partagent pas). |
| Sécurité | Configuration réservée aux **administrateurs connectés par session** (un token d'API ne peut pas). **Chiffrement obligatoire** : phrase secrète de 10 à 79 caractères ASCII, AES-128/192/256 ; un émetteur sans la bonne phrase est refusé par SRT (affiché sur la source). La phrase n'est **jamais renvoyée par l'API ni journalisée** ; elle est stockée en clair dans PostgreSQL (le service doit la transmettre à SRT) : protéger les accès à la base et à ses sauvegardes. Options SRT passées à FFmpeg comme arguments séparés, jamais dans l'URL. |
| Validation | Nom (1–100 caractères), dossier cible existant, port entier dans la plage ouverte (`INGEST_PORT_MIN`–`INGEST_PORT_MAX`, unique), latence 20–8 000 ms, longueur de clé 16/24/32, durée maximale bornée par `INGEST_MAX_DURATION_SECONDS` (12 h par défaut) ; taille facultative (vide : aucune limite, sauf plafond `INGEST_MAX_BYTES` s'il est défini), l'enregistrement s'arrêtant de toute façon en conservant la partie reçue si l'espace disque descend sous `INGEST_MIN_FREE_BYTES` ; erreurs 422 rattachées au champ. |
| Droits | Suivi : sources et enregistrements des dossiers cibles lisibles (`read`) ; adresse de connexion : droit `upload` sur le dossier cible ; un dossier cible d'une source ne peut pas être supprimé (409). |
| Fin d'un enregistrement | Émetteur déconnecté, durée ou taille maximale atteinte, espace disque sous `INGEST_MIN_FREE_BYTES` (arrêt propre, fichier conservé), source désactivée/modifiée/supprimée (ce qui a été reçu est enregistré), redémarrage du service (reprise au démarrage). Un flux vide ne crée pas de média. |
| Reprise sans doublon | L'identifiant de l'asset est réservé dès le début de la réception : une finalisation relancée (stockage indisponible : 5 tentatives à délai croissant, puis « En échec » avec bouton **Relancer l'envoi**) réutilise le même identifiant et la même clé de stockage. |
| Suivi du service | Battement de cœur dans Redis (`mam:ingest:heartbeat`) : l'interface affiche « Service d'enregistrement injoignable » s'il cesse. Journaux `mam.ingest` (Grafana, logs) : réception commencée/terminée, média enregistré. FFmpeg s'arrête avec le service (aucun écouteur orphelin). |

Adresse affichée aux émetteurs (`mam/ingest/announce.py`, recalculée à chaque affichage, jamais mémorisée) : `INGEST_PUBLIC_HOST` s'il est renseigné ; sinon l'IP de `INGEST_BIND` si elle est précise (seule IP où les ports sont publiés) ; sinon l'hôte par lequel on ouvre l'interface. L'API tourne en conteneur et ne lit jamais ses propres interfaces (172.x). Un avertissement accompagne l'adresse si les ports ne sont publiés que sur 127.0.0.1. En Swarm, renseigner `INGEST_PUBLIC_HOST` avec l'IP du nœud média.

Émettre un flux de test (adresse affichée sur la source) :

```bash
ffmpeg -re -f lavfi -i testsrc=duration=30:size=1280x720:rate=25 -f lavfi -i sine=duration=30 \
  -c:v libx264 -preset veryfast -g 50 -c:a aac -f mpegts -passphrase 'LA_PHRASE_SECRÈTE' -pbkeylen 16 \
  'srt://IP_DU_SERVEUR:9000?mode=caller&latency=120000&linger=3'
```

Ne pas ajouter `-shortest` à un émetteur FFmpeg : cette option retient jusqu'à 10 s de paquets avant l'envoi (flux reçu par à-coups, proxy en direct retardé).

`linger=3` : à la fin, l'émetteur FFmpeg attend que ses derniers paquets soient partis avant de raccrocher. Sans cela (valeur par défaut de SRT en direct), environ 1 à 2 s de fin de flux sont perdues **côté émetteur** ; Theia enregistre tout ce qu'il reçoit (mesuré : 250/250 images avec `linger=3`, 210/250 sans).

Ports : Compose publie `INGEST_PORT_MIN`–`INGEST_PORT_MAX`/**UDP** sur `INGEST_BIND` (défaut `127.0.0.1`, local uniquement). Recevoir depuis le réseau demande `INGEST_BIND=0.0.0.0` **et** l'ouverture de ces ports UDP au pare-feu : décision d'exploitation à prendre explicitement ; ne pas les exposer sur Internet sans filtrage des adresses sources. **Docker Swarm** : ports 9000-9003/udp publiés en mode host sur le nœud média (`deploy/swarm/stack.yml`).

### Proxy en cours de création (*growing proxy*)

Pendant qu'un flux SRT est reçu, un proxy **H.264 lisible dans le navigateur** est produit au fil du direct : bouton **Regarder en direct** sur la page Ingest (source en réception et historique), puis sur la fiche du média tant que le proxy définitif n'est pas prêt. Le fichier reçu reste enregistré tel quel. À la fin, **le proxy en direct devient le proxy définitif sans second encodage** : ses segments sont réassemblés en MP4 « faststart » (copie des flux, job FFmpeg court dans un conteneur dédié) puis validés comme un proxy calculé (lisible dans un navigateur, durée de la source à 2 % près) ; le job affiche « proxy en direct réutilisé (sans réencodage) » et les logs `proxy_reused_from_live`. Proxy en direct absent, interrompu, incomplet ou invalide (ou segments illisibles) : calcul habituel depuis le fichier reçu, log `proxy_recomputed` avec la raison. Le proxy définitif attend au plus `2 × LIVE_PROXY_IDLE_SECONDS + 30 s` la fin du job du direct. Les segments ne sont supprimés qu'une fois le proxy définitif prêt. Code : `mam/live.py`, `Transcoder.process_live`, `mam/ui/static/js/liveplayer.js`.

```
enregistreur : /ingest/<enr>/stream.ts (MPEG-TS, écrit à chaque trame)
      │ tâche « live » prioritaire dès le début de la réception
      ▼
conteneur FFmpeg dédié (1 des 8 places) : -follow 1 (suit le fichier), H.264 High + AAC, image clé toutes les 2 s,
      │ HLS à segments fMP4 de 2 s ; /input = dossier de l'enregistrement monté en LECTURE SEULE
      ▼
transcoder : chaque segment terminé → stockage objet live/<enr>/seg_NNNNN.m4s, durée en base
      ▼
API (droit read du dossier) : /ingest/recordings/<enr>/live/index.m3u8, init.mp4, seg_NNNNN.m4s ──▶ lecteur MSE
```

| Point | Comportement |
|---|---|
| Format | HLS à segments **fMP4** (`init.mp4` + segments de 2 s, `#EXT-X-PLAYLIST-TYPE:EVENT`, `#EXT-X-ENDLIST` à la fin), vidéo **H.264 High 4:2:0**, audio AAC stéréo 48 kHz : mêmes réglages que le proxy définitif (`PROXY_MAX_HEIGHT`, `PROXY_CRF`, `PROXY_PRESET`), indépendants du format pivot. |
| Ce qui est présenté comme lisible | Uniquement des segments **complets** et déjà envoyés au stockage : la liste servie est construite depuis la base, jamais depuis la liste en cours d'écriture de FFmpeg. Bouton « Regarder » affiché seulement à partir du premier segment publié. |
| Lecture | Lecteur intégré sans dépendance (Media Source Extensions) : Chrome, Edge, Firefox, Safari macOS ; Safari iOS ≥ 17.1 (ManagedMediaSource). Navigateur sans MSE H.264 : message explicite, pas de lecture. Démarrage près du direct, **retard d'environ 6 à 10 s** (segment de 2 s + envoi + relecture de la liste toutes les 2 s) ; « Revenir au direct » si l'on a pris du retard. Mémoire bornée (~30 s chargées en avance, ce qui est à plus de 60 s derrière est retiré). CSP : seul ajout `media-src blob:`. |
| Ressources | Le job occupe **une des 8 places FFmpeg** pendant toute la réception ; tâche **prioritaire** (prise avant les vignettes, proxys et pivots en attente), jamais au-delà de la limite. Aucune place libre pendant toute la réception : pas de proxy en direct (« Pas de proxy en direct »), le proxy définitif suit. L'enregistrement n'attend jamais le job : une saturation FFmpeg n'interrompt pas la réception. Durée maximale du job : `INGEST_MAX_DURATION_SECONDS` + 10 min (lanceur). |
| Fin | FFmpeg s'arrête `LIVE_PROXY_IDLE_SECONDS` (20 s) après les dernières données reçues. Arrêt alors que la réception continue (silence prolongé) : « Proxy en direct interrompu », ce qui est publié reste lisible. Le job ne démarre qu'après les premiers octets reçus. |
| Tâches longues | La tâche repousse son échéance de visibilité tant qu'elle tourne (`TaskQueue.touch`, un tiers de `TASK_VISIBILITY_TIMEOUT`) : jamais reprise en double ; si le worker meurt, reprise après le délai et état « interrompu ». S'applique aussi au format pivot. |
| Proxy définitif | **Réutilisation du proxy en direct** (réassemblage sans réencodage, puis validation : lisible, durée de la source) ; repli sur le calcul habituel s'il est inutilisable. Un seul encodage par ingest SRT au lieu de deux. |
| Nettoyage | Segments supprimés quand le proxy définitif est prêt, ou quand le média est supprimé. |
| Base | `ingest_recordings.live_status`, `live_error`, `live_segments` (durées des segments publiés), migration 0013 (ajouts seulement). |
| Limites | **SRT seulement** (MPEG-TS : se lit pendant l'écriture). **MXF en cours d'écriture (« growing MXF ») non pris en charge** : index et partitions écrits au fil de l'eau ou à la fin, FFmpeg ne sait pas suivre ces fichiers de façon fiable ; les fichiers des stockages SMB/NFS sont indexés une fois stables. Désactivation : `LIVE_PROXY_ENABLED=false`. |

## Ingest MXL (Media eXchange Layer) — bêta

[MXL](https://github.com/dmf-mxl/mxl) (SDK alpha de l'EBU / DMF, Apache-2.0) échange des flux **non compressés en mémoire partagée** entre applications **du même serveur** : un « domaine » (dossier sur un tmpfs, ex. `/dev/shm/mxl`) contient un dossier par flux (`<uuid>.mxl-flow/` : `flow_def.json` NMOS IS-04, `data`, `grains/`). Ce n'est ni un protocole réseau ni un format de fichier. Theia lit ces flux et en fait des médias.

| Étape | Fonctionnement |
|---|---|
| Activation | **Activé par défaut** par `scripts/install.sh`, racine des domaines `/dev/shm/mxl` (`--mxl-domain CHEMIN` pour une autre racine, `--no-mxl` pour le retirer, choix mémorisés). La racine est montée **en lecture seule** sur `/mxl` dans l'api et l'ingest. Elle n'est **jamais créée par le script** : Docker la crée au démarrage, au nom de root, et la recrée après un redémarrage (tmpfs vidé). Un dossier sous `/dev/shm` appartenant à un utilisateur ordinaire est effacé par systemd à la fin de sa dernière session (`RemoveIPC=yes`, constaté en production) : le script l'avertit, et le service d'ingest signale un montage dont la source a disparu (« supprimé sur l'hôte », au lieu d'un faux « disponible »). Image d'ingest **media-mxl** (SDK MXL figé + greffon GStreamer `mxlsrc`, 20 à 40 min la première fois ; garde d'espace `MXL_MIN_FREE_GB`, 10 Go). Au repos : aucun processus en plus. |
| Domaines | La racine est un domaine, ou contient des domaines : sous-dossiers (2 niveaux au plus) avec un `domain_def.json` (identifiant, libellé, description) ou des flux, comme les applications de l'exercice 4 de [cbcrc/mxl-hands-on](https://github.com/cbcrc/mxl-hands-on). Theia ne crée ni ne modifie de domaine ou de flux. |
| **Page MXL** (administrateurs, `#/mxl`) — **seul parcours MXL** | Inspirée de MXL Info GUI : domaine **réellement utilisé** par le service d'ingest et domaine demandé (statut **Appliqué / En attente / Échec / Non confirmé**), services concernés (repliés s'ils sont tous OK), puis le **navigateur des flux** : à gauche, la liste des flux du domaine choisi (sélecteur « Domaine » dans la barre), **groupés par fonction média** (*group hint* NMOS du `flow_def.json`, ex. « Media Function 7 pipeline0 »), avec état (pastille **Actif** / **Interruption** : écrivain présent mais plus d'écriture depuis 3 s / **Arrêté** : aucun écrivain), type (VID, AUD, ANC), signal en une ligne (`1920×1080p25 · 10 bits · 4:2:2`, `2 voies · 48 kHz · 32 bits`), débit et mini-courbe, badge REC pendant un enregistrement ; recherche (nom, identifiant, groupe, description ; casse et accents ignorés), filtres par état et par type ; compteurs et **débit total** des flux actifs ; flèches ↑ ↓ / Début / Fin pour passer d'un flux à l'autre. À droite, la **fiche du flux** : indicateurs en direct (**débit** et courbe sur 2 min, **cadence mesurée comparée à la nominale** avec alerte au-delà de 2 % d'écart, **latence** en ms et en grains, **âge de la dernière écriture** au moment du relevé, **profondeur du tampon** en ms), **Signal** (résolution, cadence, balayage, format, échantillonnage chroma et profondeur, colorimétrie, transfert, plage ; voies et fréquence pour l'audio), **Identité** (identifiant copiable, description, fonction média et rôle, domaine, type MIME, écrivain), **toutes les informations du SDK** (`mxl-info`, traduites, horodatages convertis, nom brut du champ), diagnostics, « Regarder en direct » et **enregistrement**. Aucune valeur n'est devinée : un champ absent du `flow_def.json` ou de `mxl-info` n'est pas affiché ou est marqué « inconnu ». La page Ingest ne montre plus MXL (sources et enregistrements SRT seulement). |
| Débit | **Mesuré**, jamais estimé : le service d'ingest relève l'index de tête de chaque flux de **tous les domaines** de la racine (8 au plus ; outil `mxl-info` du SDK) toutes les 5 s ; débit = Δindex / Δtemps × taille d'un grain non compressé (v210 : 128 octets par groupe de 48 pixels × lignes ; float32 : 4 octets × voies). « inconnu » (flux arrêté, premier relevé, SDK absent, domaine non actif, format non reconnu) est distinct de « 0 bit/s » (mesuré). |
| États | « **Actif** » qualifie un **flux** : un écrivain l'alimente (verrou du SDK) ; « **Interruption** » : écrivain présent mais plus d'écriture depuis 3 s ; « **Arrêté** » : aucun écrivain. Tous les domaines sont visibles, mesurés (débit, dernière écriture), regardables en direct **et enregistrables** : chaque enregistrement lit le **domaine de son flux** (vidéo et audio d'un même domaine), indiqué dans la liste des enregistrements ; plusieurs domaines peuvent être enregistrés en même temps (dans les limites d'enregistrements simultanés). Le domaine « **par défaut** » est seulement celui affiché à l'ouverture de la page et pris quand l'API ne reçoit pas de domaine (`POST /mxl/recordings`, champ `domain`, « / » pour la racine ; 422 s'il est invalide, hors de la racine ou absent). Compatible avec le modèle NMOS : un flux est désigné par son UUID et son domaine, sans basculement global. |
| **Regarder en direct** | **Vraie vidéo** du flux choisi (tout domaine), pas une suite d'images : à la demande, le service d'ingest lit le flux avec le SDK (GStreamer `mxlsrc`), l'encode en **aperçu H.264 léger : 288 lignes, 12,5 i/s, sans son** (x264 ultrafast, ~400 kbit/s, images en retard abandonnées, image clé chaque seconde) et FFmpeg le découpe en HLS fMP4 (segments de 1 s) ; **aucun enregistrement nécessaire** : le lecteur relit la liste toutes les 2 s jusqu'aux premiers segments (quelques secondes ; abandon expliqué après 60 s) ; segments dans le stockage objet (`live/mxl-<session>/`), servis par l'API (administrateurs, jeton média) au lecteur du proxy en direct. Quelques secondes de retard. Arrêt : fermeture du lecteur, **30 s sans spectateur**, ou **10 min** (relance possible) ; **2 lectures au plus** en même temps ; plusieurs écrans sur un même flux partagent la même lecture. Pas proposé sur un flux arrêté. Pendant un enregistrement : proxy en direct de l'enregistrement (H.264, avec le son, sans second encodage). Sans SDK : raison affichée, rien n'est simulé. API : `POST /mxl/flows/{id}/live`, `GET`/`DELETE /mxl/live/{session}`, `GET /mxl/live/{session}/index.m3u8`. Vérifié en réel : flux 1080p25 → vidéo H.264 640×360 à 25 i/s. |
| Enregistrement | « Démarrer l'enregistrement » (flux vidéo, flux audio facultatif, dossier, durée maximale, **destination du fichier**) puis « Arrêter » : réutilise l'ingest existant (une source MXL par flux, activée puis désactivée ; enregistreur, finalisation vérifiée, création du média, vignette et proxy). États : **Démarrage** (en attente des premières images), **En cours** (durée, taille), **Finalisation**, **Terminé** (lien vers le média), **Erreur** (raison). Un seul enregistrement par flux : 409 si déjà en cours ou demandé (doubles clics, deux écrans ; verrou Redis + contrôle en base). Le média n'existe qu'une fois le fichier finalisé et vérifié. API : `GET /mxl/recordings`, `POST /mxl/recordings`, `POST /mxl/recordings/{id}/stop` (administrateurs). Audit : `mxl_recording_started`, `mxl_recording_stop_requested`. |
| Destination | **Stockage objet de Theia** (défaut, inchangé) ou **stockage réseau SMB/NFS** connecté dans le menu Stockage, avec un sous-dossier facultatif — mêmes règles et même mécanisme que l'ingest SRT : seuls les stockages en lecture et écriture confirmées sont proposés (jamais en lecture seule ni de playout ; refus 422 sinon), identifiants du partage jamais renvoyés (chiffrés, gérés par le service de montage). Le fichier est écrit sous un nom caché puis renommé : le média est créé et indexé en place **seulement une fois le fichier complet**. Partage non monté ou écriture refusée : enregistrement « en finalisation » avec la raison (« Écriture reportée… »), nouvel essai automatique (5 au plus, délai croissant), fichier reçu conservé ; tentatives épuisées : « en erreur » avec la raison. `POST /mxl/recordings` : `storage_id`, `storage_subdir` ; état : `storage_id`, `storage_name`, `storage_subdir` ; `asset_id` seulement une fois le média créé |
| Changement de domaine | Choix parmi les domaines trouvés ou saisie d'un chemin sous la racine ; « Vérifier » (lisible, nombre de flux) ; confirmation listant les conséquences ; étapes affichées (enregistré → appliqué par le service d'ingest), **sans redémarrage** : l'ingest applique le domaine demandé à sa boucle suivante (`INGEST_POLL_SECONDS`) et publie ce qu'il utilise ; l'interface n'affiche « Appliqué » qu'à ce moment. Les enregistrements gardent le domaine de leur flux (seuls ceux créés avant les domaines par enregistrement suivent le domaine par défaut). « Revenir à … » (domaine précédent). API : `GET /mxl`, `GET /mxl/flows`, `PUT /mxl/domain`, `POST /mxl/domain/revert` (administrateurs ; 422 si le domaine est invalide, hors de la racine ou absent). Audit : `mxl_domain_change_requested`, `mxl_domain_reverted`, `mxl_domain_applied`, `mxl_domain_apply_failed`. |
| Découverte | `GET /mxl/flows` (page MXL ; `GET /ingest/mxl/flows` conservé pour l'API) : identifiant, libellé, type (vidéo, audio, données), format, dimensions, cadence, canaux, description, fonction média (`group`, `group_role`), balayage, colorimétrie, transfert, plage, profondeur, échantillonnage chroma (déduit des composantes), **actif** (même test que `mxlIsFlowActive` du SDK : verrou de l'écrivain sur `data`). Lecture des descriptions seulement : aucun SDK requis côté API. |
| Source (interne) | Créée par la page MXL au démarrage d'un enregistrement : flux vidéo (obligatoire) et audio (facultatif) choisis parmi les flux découverts (ou UUID saisi pour un flux pas encore créé), dossier de destination, durée maximale ; « Vérifier » contrôle domaine, flux (présents, actifs, bon type) et SDK. |
| Enregistrement | GStreamer lit les flux (`mxlsrc`), encode en **H.264** (x264, qualité constante `MXL_X264_QUANTIZER`) et **AAC** stéréo 48 kHz, multiplexe en MPEG-TS vers FFmpeg, qui l'enregistre comme un flux SRT (limites de durée et de taille, avancement, proxy en direct, dépôt et indexation dans la médiathèque). Fin : durée maximale, arrêt de la source, ou **flux qui ne produit plus rien pendant `MXL_STALL_SECONDS`** (`mxlsrc` ne signale pas la fin quand l'écrivain s'arrête : constaté à l'essai). |
| SDK absent | Le service d'ingest publie ses capacités : protocole « indisponible » avec la raison (`MXL non configuré`, `GStreamer absent`, `greffon mxlsrc absent`), source en erreur explicite, nouvel essai chaque minute. Rien n'est simulé ; SRT et le reste de Theia ne sont pas affectés. |

**Vérifié** (`tests/test_ingest_mxl.py`) : découverte, validation, commande sans shell, capacités, API, et un **essai réel** — écrivain `mxlsink` (1080p25 v210 + audio float32), service d'enregistrement réel avec GStreamer `mxlsrc` dans l'image MXL (domaine en lecture seule), arrêt de l'écrivain détecté, fichier H.264 1080p + AAC, média créé (`MAM_MXL_IMAGE=mam-ingest-mxl pytest tests/test_ingest_mxl.py`).

**Sources vérifiées** (essais réels) :

| Source | Résultat |
|---|---|
| Écrivain GStreamer `mxlsink` du SDK de Theia (1.2) | enregistré : H.264 1080p25 + AAC (`tests/test_ingest_mxl.py`) |
| Générateur de test CBCRC (`ghcr.io/cbcrc/test-generator`, SDK release/v1.1) | découvert et enregistré par Theia (1.1 → 1.2) ; flux de Theia lus par MXL Info GUI 1.1 (1.2 → 1.1, en-têtes) |
| Gateway HLS CBCRC (`hls2mxl`) | **non compatible** : flux découverts, mais ses grains sont horodatés depuis le flux HLS (décalage de plusieurs heures avec l'heure courante, flux de référence de l'exercice) et le lecteur GStreamer `mxlsrc` — celui de Theia comme celui de CBCRC 1.1 — ne les lit pas ; elle télécharge aussi des paquets à chaque démarrage. Non intégrée. |
| SRT, RTSP vers MXL (gateway CBCRC) | non vérifiés (même gateway) |

**Générer un flux MXL de test** (le plus rapide) : `scripts/mxl-test-source.sh start [--domain test] [--size
1280x720] [--fps 25] [--pattern smpte|ball] [--duration 3600] [--name Test]`, puis `status` / `stop`. Il écrit une
vidéo v210 et un audio stéréo à l'heure courante avec l'écrivain `mxlsink` de l'image d'ingest MXL (aucune image ni
aucun service en plus, aucun port), dans la racine ou dans un domaine créé avec son `domain_def.json` ; il indique
ensuite le domaine par défaut de Theia (les flux sont enregistrables depuis leur domaine, quel qu'il soit) et l'heure de fin prévue (`status` aussi) ; identifiants
stables (même nom, mêmes flux : une source d'ingest reste valable d'un essai à l'autre) ; arrêt automatique après
`--duration`. Vérifié : flux découverts et actifs, enregistrés par Theia (H.264 1280×720 25 i/s + AAC), inactifs
après `stop` (`tests/test_mxl_test_source.py` pour les options). Il écrit dans le domaine réel : pour les essais.

**Démonstration (environnement de test uniquement)** : `docker-compose.mxl-demo.yml` ajoute le générateur CBCRC
(étiquette figée, `127.0.0.1:${MXL_DEMO_PORT:-9600}`, port TCP distinct des ports SRT UDP, sans authentification,
écrit dans la racine) ; jamais ajouté par `scripts/install.sh`. Procédure : docs/installation.md, § 10 bis.

**Limites** (fonction **bêta**, expérimentale) : même serveur uniquement (l'API « Fabrics » du SDK, RDMA entre serveurs, n'est pas intégrée) ; un flux vidéo et un flux audio par source (pas de flux de données / ANC, audio mixé en stéréo) ; encodage temps réel exigeant (plusieurs cœurs en Full HD : `INGEST_CPUS`, 4 par défaut avec MXL ; 8 bits 4:2:0, pas de 10 bits) ; SDK en version alpha ; les fichiers du domaine doivent être lisibles par l'utilisateur 10001 ; Docker Swarm non couvert (le domaine est local à un nœud).

## Format pivot

Version normalisée (mezzanine) de chaque vidéo, produite **à côté de l'original, toujours conservé tel quel**. Choix dans **Paramètres** (administrateurs, audité) ; **MXF par défaut**. Ce réglage ne concerne pas les proxys de lecture, qui restent **toujours en H.264 dans un MP4** (voir « Traitement vidéo »). Tests : `tests/test_pivot.py` (dont un vrai transcodage MXF XDCAM HD422), parcours e2e « Format pivot ».

| Profil | Conteneur / codec | Taille indicative |
|---|---|---|
| `mxf_xdcam_hd422` (**défaut**) | MXF OP1a, MPEG-2 4:2:2 50 Mbit/s (XDCAM HD422) | ~375 Mo/min |
| `mxf_dnxhr_hq` | MXF OP1a, Avid DNxHR HQ 8 bits 4:2:2 | ~1,4 Go/min |
| `mov_prores_422` | QuickTime MOV, Apple ProRes 422 10 bits | ~1,1 Go/min |
| `none` | pas de format pivot | — |

| Point | Comportement |
|---|---|
| Normalisation | 1920×1080 (image entière, bandes si besoin), cadence de diffusion conservée (25, 50, 24, 23,976, 29,97, 59,94 i/s ; sinon 25), audio PCM 24 bits 48 kHz, toutes les pistes (mono, stéréo, 5.1). Arguments FFmpeg construits à partir de valeurs fixes (`mam/pivot.py`). |
| Déclenchement | Automatique après l'indexation d'une vidéo si l'option est active (défaut), sinon depuis la fiche (« Générer le pivot », droit `edit`, `POST /assets/{id}/pivot`). Un changement de profil **ne retraite pas** les médias existants (charge, espace) : la fiche signale l'ancien format et propose « Régénérer au format actuel ». |
| Exécution | Dérivé `pivot` traité par le worker transcoder dans les **conteneurs FFmpeg dédiés (8 au plus, limite globale)**, avec avancement (page Jobs, type « Format pivot »), relance et erreurs comme les autres jobs. Pas de durée fixe (inactivité `FFMPEG_IDLE_TIMEOUT_SECONDS`, plafond `FFMPEG_MAX_JOB_SECONDS`), taille maximale `PIVOT_MAX_BYTES`. |
| Espace disque | Avant chaque transcodage : taille estimée (débit × durée) + source + `PIVOT_MIN_FREE_BYTES` doivent tenir dans l'espace libre, sinon le job échoue tout de suite avec un message clair (rien n'est lancé). |
| Décision avant transcodage | Les caractéristiques **réelles** de l'original (ffprobe, lu sur place sans copie ; jamais l'extension) sont comparées au profil, critère par critère : conteneur (MXF **OP1a** / QuickTime « qt »), codec et **profil** du codec (MPEG-2 4:2:2, DNxHR HQ, ProRes 422 Standard), format de pixels, résolution 1920×1080, **cadence** de diffusion, **balayage** (une source entrelacée est désentrelacée), **débit** (XDCAM : 50 Mbit/s ± 5 %), **audio** (PCM 24 bits 48 kHz sur toutes les pistes), durée lisible. **Conforme** : pas de transcodage ni de copie, l'original (conservé tel quel, métadonnées comprises) est enregistré comme pivot. **Un critère hors exigence** : transcodage (conversion ou normalisation). La décision est enregistrée dans le job (`decision` : « conforme — transcodage ignoré » ou « conversion nécessaire », critères attendu / constaté, migration 0016) et affichée sur la page Jobs et la fiche. Seule copie : l'original vers le dossier de travail du conteneur FFmpeg (sans réseau) quand une conversion est nécessaire — signalée comme telle, ce n'est pas un transcodage. Tests : `tests/test_pivot_decision_and_timeouts.py` |
| Accès | Téléchargement `GET /assets/{id}/pivot` (droit `read`, jeton média), nommé `<nom>_pivot.<ext>`. Supprimer le média supprime le fichier pivot (jamais l'original sur un stockage réseau). |

## Stockages SMB/NFS

Le menu **Stockage** connecte des partages **SMB** et des exports **NFS** ; leurs médias sont **indexés en place** (l'original reste sur le stockage ; vignette et proxy vont dans le stockage objet de Theia). Tests : `tests/test_storages.py`, parcours e2e « Stockage SMB » (montage simulé), vérification réelle sur le serveur avec `docker-compose.storage-test.yml`.

```
NAS (SMB/NFS) ◀── mount ── storage-mounter (seul service privilégié)
                                │ STORAGE_HOST_ROOT/<id>  (propagation rshared → rslave)
          ┌─────────────────────┼──────────────────────┬────────────────────┐
         api (lecture : aperçu,  indexer + scanner     transcoder            ingest (écriture :
         téléchargement)         (scan, ffprobe)       (vignette, proxy ;    fichiers reçus)
                                                       écriture : Send to
                                                       vers les ply)
```

| Point | Comportement |
|---|---|
| Montage | Service `storage-mounter` : root dans son conteneur avec **CAP_SYS_ADMIN** et profil AppArmor par défaut levé (il interdit `mount`) — **seul service privilégié**, sans port publié. Il lit la configuration voulue en base toutes les 10 s, monte/remonte/démonte sous `STORAGE_HOST_ROOT/<id>`, vérifie que le stockage répond (délai borné : un NAS tombé ne bloque rien) et écrit l'état, l'espace libre et une **erreur compréhensible** (identifiants refusés, serveur injoignable, partage introuvable, version refusée…). Options construites à partir de champs validés : `nosuid,nodev,noexec`, **lecture seule par défaut**, `soft` ; aucune option libre. |
| Identifiants | Le mot de passe SMB va **de l'API directement au service de montage** (réseau interne, `MOUNTER_TOKEN`), qui l'écrit dans son volume privé (`mountercreds`, fichier 0600, `credentials=` de mount.cifs). Il n'est **ni en base ni dans ses sauvegardes, ni dans les journaux, ni sur une ligne de commande**, et n'est jamais réaffiché. NFS : accès selon l'adresse du serveur Theia (pas de mot de passe ; `sec=sys`). |
| Droits | Configuration, parcours et scans : **administrateurs** connectés par session. Les médias indexés sont rangés dans le dossier choisi et suivent ses droits (Interdit / Lecture seule / Modification) ; l'état d'un stockage est visible de qui peut lire ce dossier. |
| Test de connexion | `POST /storages/test` (administrateurs) : paramètres saisis, **avant d'enregistrer** ; le service de montage monte le partage dans un dossier temporaire privé (invisible des autres services), vérifie la lecture (et l'écriture, par un fichier temporaire effacé, si le stockage est en écriture), puis démonte. Réponse : `ok`, message explicite, champ en cause, espace, éléments à la racine. Rien n'est enregistré ; le mot de passe n'est conservé nulle part (`storage_id` : réutiliser les identifiants déjà déposés) |
| Pause de l'indexation | `PATCH /storages/{id}` `{"scan_paused": true}` : scan en attente annulé, scan en cours arrêté au prochain point de contrôle (statut `cancelled`, médias trouvés conservés et indexés, rien marqué absent), plus de scan automatique ; `POST /storages/{id}/scan` relance et sort de pause. Progression publiée pendant le scan (tous les 100 fichiers ou 2 s). Migration 0015 |
| Indexation en place | « Indexer maintenant » ou périodiquement (`scan_interval_minutes`, 0 = manuel) : nouveau fichier média stable → asset (clé unique stockage + chemin : **aucun doublon**) puis indexation, vignette et proxy dans la limite des **8 conteneurs FFmpeg** ; fichier modifié → réindexé ; fichier disparu → marqué **« absent du stockage »** (jamais supprimé automatiquement) ; réapparu → marque retirée. Fichier **en cours de copie ou d'écriture jamais indexé** : voir « Surveillance » ci-dessous (taille et date stables entre deux observations). Ignorés : fichiers cachés, liens symboliques, chemins > 400 caractères. **Un stockage non monté n'est jamais scanné** : une coupure ne passe pas pour une suppression. |
| Lien asset ↔ fichier | `assets.storage_id` + `location_path` (migration 0011) ; la fiche média affiche l'emplacement. Lecture (aperçu, téléchargement avec plages, ffprobe, FFmpeg) directement sur le montage, sans sortir du dossier (`..` et liens refusés). **Supprimer un média de Theia ne supprime jamais le fichier du stockage.** Un stockage ne peut pas être supprimé tant que des médias y sont indexés (le démonter). |
| Ingest vers un stockage | Une source d'ingest peut écrire sur un stockage SMB/NFS seulement s'il n'est **pas un stockage de playout (`ply`)**, qu'il est monté **en écriture** et que ses **droits de lecture et d'écriture sont confirmés** (`access` = `rw`, voir « Droits constatés »). Les autres (lecture seule, écriture seule, aucun accès, droits non confirmés) ne sont pas proposés dans le formulaire **et** sont refusés par l'API (422), y compris par requête directe et par le test de configuration. Le stockage déjà affecté à une source reste conservable lors d'une coupure passagère (affiché « droits non confirmés, à changer ») ; en choisir un autre exige la règle. Le stockage objet de Theia reste proposé, sans mention « recommandé ». Fichier écrit sous un nom caché puis renommé, puis indexé sur place. « Send to » n'est pas concerné : les stockages `ply` restent ses destinations. |
| Droits constatés | Le service de montage mesure les droits **réels** de l'utilisateur des services (10001) : liste du dossier, écriture, relecture et suppression d'un fichier témoin caché `.theia-access-…` (jamais indexé). Mesure à chaque montage puis toutes les heures ; résultat `rw`, `ro`, `wo`, `none`, ou non confirmé (non monté, désactivé, serveur muet). Affiché sur la carte du stockage (« Droits constatés ») ; champs `access`, `access_checked_at` et `ingest_target` de `GET /storages` (migration 0024). |
| Suppression | Bouton **Supprimer** proposé seulement quand le stockage est **déconnecté**, puis mot « **Supprimer** » à saisir (le bouton ne s'active qu'avec le mot exact). L'API revérifie les deux : `DELETE /storages/{id}?confirm=Supprimer` (sans le mot : 422 ; stockage connecté : 409). Les médias indexés depuis ce stockage sont **retirés de Theia** (fiches, vignettes, proxys, pivots, métadonnées ; index de recherche mis à jour) ; **aucun fichier n'est supprimé sur le partage**. Refusée tant qu'une source d'ingest y écrit ou qu'un envoi « Send to » y copie un fichier. Identifiants du service de montage effacés ; action journalisée (nombre de médias retirés). |

### Surveillance (watch folder)

Chaque stockage peut servir de **watch folder** : bouton « Activer la surveillance » de sa carte dans le menu Stockage, ou case « Surveiller ce stockage » du formulaire (`PATCH /storages/{id}` `{"watch_enabled": true, "watch_interval_seconds": 120}`, administrateurs). La carte affiche l'état de la surveillance : Désactivée, Active (avec le prochain scan), Scan en cours (scan initial ou réconciliation), En pause, Interrompue (stockage non monté). Elle indique aussi les fichiers en attente de fin de copie et ceux que le partage refuse de lire.

| Point | Comportement |
|---|---|
| Activation | **Scan initial** immédiat (`trigger` `watch_start`), qui indexe les médias déjà présents. Si le stockage n'est pas monté, le scan initial a lieu dès le montage. |
| Détection | **Scans périodiques** toutes les `watch_interval_seconds` (défaut 120 s, **60 s au minimum**), dans le service indexer. Pas de dépendance aux notifications de fichiers : inotify ne voit pas les changements faits par les autres clients d'un partage SMB/NFS. Un scan ne fait que lister les dossiers et lire les attributs (`stat`) ; entre deux scans, seuls les fichiers en attente sont revérifiés, par un simple `stat`. |
| Copie en cours | Un fichier nouveau ou modifié est d'abord noté **en attente** (`storage_pending_files`, en base). Il n'est indexé que si sa **taille et sa date sont identiques entre deux observations espacées d'au moins `STORAGE_STABLE_SECONDS`** (60 s) et s'il **se lit** (verrou d'écriture ou droits du partage : il reste en attente, signalé). La date seule ne suffit pas : `cp -p`, robocopy ou rsync conservent la date d'origine pendant la copie. Fichier supprimé avant la fin de sa copie : oublié. Fichiers temporaires cachés (ex. `.nom.partial` de l'ingest) : ignorés. Ce contrôle s'applique aussi aux scans manuels et périodiques. |
| Doublons | Clé unique stockage + chemin, relue en base juste avant la création, contrainte unique rattrapée par un savepoint, anti-doublon de la file d'indexation. Scans répétés, revérifications et ingest ne créent jamais deux assets ni deux tâches pour un même fichier. |
| Coupure et reconnexion | Stockage non monté (SMB/NFS coupé, service de montage arrêté) : aucun scan ni revérification, **rien de marqué absent**, état « Interrompue ». Dès que le service de montage le remonte (état `mounted` plus récent que le dernier scan), un **scan de réconciliation** (`reconnect`) est lancé sans attendre l'intervalle : ajouts, modifications et suppressions faits pendant la coupure sont pris en compte. Redémarrage de l'indexer : le scan interrompu est repris, et les fichiers en attente sont conservés en base. |
| Fichiers source | **Lecture seule** : Theia ne modifie, ne déplace, ne renomme ni ne supprime jamais un fichier du partage. Theia ne marque pas non plus les fichiers traités (le suivi est en base). Le stockage peut rester monté en lecture seule. Les permissions du partage s'appliquent : les dossiers ou fichiers illisibles sont signalés, jamais forcés. |
| Charge | Un scan par stockage à la fois ; limite `STORAGE_SCAN_MAX_FILES` par scan. Pour un très gros partage, choisir un intervalle de 5 à 30 min (formulaire). Les vignettes et proxys des fichiers détectés respectent la limite des 8 conteneurs FFmpeg. |
| Pause | « Mettre en pause l'indexation » suspend aussi la surveillance (état « En pause »), jusqu'à la reprise. |

Données : migration 0018 (`storages.watch_enabled`, `watch_interval_seconds`, `watch_since`, `storage_scans.pending`, table `storage_pending_files`). Tests : `tests/test_storage_watch.py`.

Délai de détection : un changement fait **directement sur le NAS** (hors SMB) peut n'apparaître qu'après environ 30 s, durée du cache de dossiers du client SMB Linux ; il est alors pris en compte au scan suivant (vérifié sur le serveur : ajout, absence et retour d'un fichier détectés). Rien n'est perdu ni marqué absent à tort.

Mise en place : `MOUNTER_TOKEN` (secret) dans `.env` ; noyau avec les modules `cifs` et `nfs` (Ubuntu : présents) ; rien à installer sur l'hôte. NFS : l'export doit autoriser l'adresse du serveur Theia et les fichiers être lisibles par l'utilisateur 10001 (ou par tous) ; en écriture, inscriptibles par 10001. Les montages restent actifs sur l'hôte si le service s'arrête (les autres services gardent l'accès) ; `umount STORAGE_HOST_ROOT/*` les retire. **Docker Swarm** : storage-mounter tourne avec Compose sur le nœud média, rattaché au réseau de la pile (Swarm refuse `CAP_SYS_ADMIN` et la levée d'AppArmor) : `deploy/swarm/node/storage-mounter.yml`, `scripts/swarm.sh mounter`.

Serveurs de **test** (jamais en production, non publiés) : `SMB_TEST_PASSWORD=… docker compose -f docker-compose.yml -f docker-compose.storage-test.yml up -d samba-test nfs-test`, puis déclarer `//samba-test/videos` (compte `mamtest`) et `nfs-test:/export` dans le menu Stockage.

## Send to (envoi vers le playout)

Depuis la fiche d'un média, **Send to** livre le média à un **stockage de playout** : un stockage SMB ou NFS
ajouté dans **Stockage** avec l'utilisation « **Playout (étiquette `ply`)** ». Le fichier livré respecte le profil
**PAD HD** de la recommandation **CST-RT-040-TV v1.2** (13/12/2016, CST/FICAM/HD Forum, version en vigueur
citée par les diffuseurs), les niveaux vidéo **EBU R 103 v3.0** (2020) et la sonie **EBU R 128**.

### Profil appliqué (mam/pad.py)

| Domaine | Exigence | Référence |
|---|---|---|
| Conteneur | MXF OP1a, **AMWA AS-10 shim HIGH_HD_2014** (métadonnées AS-10 écrites par **bmx**, EBU), frame wrapping, aucune piste SMPTE 436 | CST §3.1, §3.2.1 |
| Vidéo | MPEG-2 4:2:2P@HL Long GOP 50 Mbit/s CBR (XDCAM HD422), 1920×1080, **1080i25 trame haute en premier**, 16:9, BT.709, GOP fermé et constant | CST §1.4.2, §2.1.1 ; AS-10 |
| Niveaux | R, G, B (donc Y) entre **20 et 984** (10 bits ; 5–246 en 8 bits) après filtrage 1/16·[1 2 3 4 3 2 1] horizontal et 1/4·[1 2 1] vertical par trame ; hors tolérance si **plus de 1 %** des pixels de l'image active | CST §2.1.3 ; EBU R 103 |
| Audio | **8 pistes mono PCM 24 bits 48 kHz**. 1-2 : mixage principal (impaire = gauche ; mono dupliqué ; 5.1 réduit en Lo/Ro, centre et arrières à −3 dB) ; 3-8 : autres canaux de la source dans l'ordre, sinon silence | CST §2.2.5, §3.2.3 |
| Sonie (pistes 1-2) | > 2 min : **−23,0 LUFS ± 1 LU**, LRA ≤ 20 LU ; ≤ 2 min : −23,0 LUFS, court terme max ≤ −20 LUFS ; **crêtes vraies ≤ −3 dBTP** | CST §2.2.2 |
| Timecode | **10:00:00:00**, identique dans Material Package, File Source Package et System Item | CST §3.1, §3.2.1 |

### Déroulement d'un envoi

1. **Vérifications** : stockage `ply` actif, en écriture, monté ; nom libre (ou remplacement confirmé) ; dossier
   temporaire caché `.theia-send-<id>` créé sur le stockage et **écriture vérifiée** (connectivité SMB/NFS, droits) ;
   **espace libre** suffisant (source + flux intermédiaires + fichier final).
2. **Copie de l'original** dans ce dossier temporaire (rien n'est écrit sur le stockage de Theia : **aucun pivot
   intermédiaire**).
3. **Analyse** : structure (ffprobe), sonie EBU R 128 du mixage principal. Média **déjà au profil** → contrôle complet
   de la source elle-même ; conforme → publié **tel quel, sans transcodage**.
4. Sinon, **transcodage direct dans le dossier temporaire du stockage `ply`** (conteneur FFmpeg dédié : vidéo
   recopiée si elle est déjà conforme, sinon encodée ; 50p → 1080i25 par entrelacement de deux images ; 25p transporté
   en 1080i25 ; autre cadence convertie et signalée), puis encapsulation AS-10 par bmx (qui vérifie aussi les
   paramètres exigés par le shim).
5. **Contrôle complet du fichier final** : structure et métadonnées AS-10, intégrité (`mxf2raw --check-complete`),
   timecodes image par image, vidéo, 8 pistes audio, durée, niveaux EBU R 103, sonie EBU R 128.
6. **Conforme seulement** : renommage **atomique** vers le nom final (même dossier). Le dossier temporaire est
   toujours supprimé ; un fichier partiel ou non conforme n'apparaît jamais sous le nom final.

| Point | Comportement |
|---|---|
| Non-conformité | Niveaux vidéo hors tolérance : **refus** (Theia ne corrige pas l'image ; EBU R 103 déconseille les correcteurs automatiques). Sonie : **gain linéaire** pour atteindre −23 LUFS si les crêtes vraies restent ≤ −3 dBTP (et, programme court, court terme ≤ −20 LUFS) ; sinon refus (« à reprendre au mixage », aucune compression ni limiteur). LRA > 20 LU : refus. |
| Page Jobs | Type de job distinct **« Send to »** (filtre Type) : tableau « Envois vers le playout » — média, destination exacte (stockage › chemin), état, étape et avancement, conformité, dernière erreur, relance. Échecs et envois actifs d'abord ; actualisation automatique. API : `GET /sends` (médias lisibles seulement). |
| Envoyer quand même (format pivot) | Sur un envoi PAD **en échec**, bouton distinct de « Relancer » dans la page Jobs, sans avertissement : crée un **nouvel envoi** (type « Send to · format pivot ») qui livre le média au **format pivot des Paramètres** vers la même destination, sans le blocage du profil PAD. Pivot du format courant déjà prêt : simple copie. Sinon le pivot est **produit pendant l'envoi**, dans le dossier temporaire du stockage (conteneur FFmpeg dédié, une place des 8) ; original déjà conforme : livré tel quel ; aucun format pivot configuré ou média non vidéo : original tel quel. Même protection contre l'écrasement, fichier vérifié à destination ; erreurs visibles dans Jobs. L'envoi en échec est conservé ; « Relancer » refait la livraison au profil PAD. API `POST /sends/{id}/force-pivot`. |
| Rapport de conformité | Bouton **« Rapport »** dans la colonne « Conformité » de chaque envoi contrôlé (conforme ou non) : téléchargement d'un rapport texte lisible (média, destination exacte, profil, chaque contrôle avec attendu/mesuré/référence, corrections, notes, limites). API `GET /sends/{id}/report?format=txt|json` (droit de lecture sur le média ; téléchargé avec la session, jamais par lien public ; action journalisée). |
| Fin d'envoi | « Terminé » seulement après relecture du fichier **à destination** (présent, à la taille attendue) ; le message indique le chemin exact et la taille vérifiée. Chaque étape est journalisée (`send_step`), les échecs aussi (`send_failed`, avec l'action à mener). |
| Rapport | Section **Envois (Send to)** de la fiche : étape et avancement global, mode (**copie sans transcodage** ou **transcodage direct**), rapport de conformité (contrôle, attendu, mesuré, résultat, référence), corrections appliquées, notes (conversion, affectation des 8 pistes) et limites. Ouvert d'office en cas de non-conformité. |
| Destinations, droits | Stockages `ply` seulement (jamais un stockage indexé). Lecture du média **et** dépôt dans le **dossier rattaché au stockage de playout** ; token d'API : `upload`. |
| Anti-écrasement | Nom déjà présent : refus (409, code `exists`) avec un **nom libre proposé** ; remplacement uniquement sur **confirmation explicite** ; revérifié juste avant la publication. |
| Erreurs, reprise | Stockage non monté : l'envoi attend. Stockage injoignable, lecture interrompue, lanceur saturé : 3 tentatives automatiques (tout est recommencé proprement). Droits d'écriture refusés, espace insuffisant, non-conformité : échec expliqué, **Relancer** (au besoin sous un autre nom). Arrêt du service : envoi repris depuis le début, reste temporaire supprimé. Relance unique (double clic sans effet) ; envoi identique actif non dupliqué. |
| Ressources | Chaque conteneur FFmpeg/bmx d'un envoi prend **une place de la limite globale (8 au plus)** avant de démarrer (étape « en attente d'une place FFmpeg ») ; la copie n'en prend pas. Niveaux vidéo des programmes de plus de 2 min analysés sur `PAD_QC_FPS` images/s (défaut 1 ; 0 = toutes) ; programmes courts et sonie : tout le programme. |
| Conteneurs | Le lanceur monte dans le conteneur d'un envoi le **seul** dossier `.theia-send-<id>` du stockage, sur `/output` (outils `ffmpeg`, `raw2bmx`, `mxf2raw` seulement ; chemin hôte lu sur son propre montage `/storages`, jamais fourni par le worker). |
| Non vérifié automatiquement | Plage des dialogues en court terme (−30 à −16 LUFS), qualité subjective, downmix et phase, suppression verticale propre au cadrage, **fiche XML** de l'éditeur et sous-titres STL (formats propres à chaque chaîne, non produits). Ces limites figurent dans chaque rapport. |
| Outils | FFmpeg (paquet Debian) et **bmx v1.7** (EBU, BSD-3, compilé dans l'image depuis l'archive publiée, empreinte vérifiée). Hors image (développement) : `BMX_BIN_DIR`. |

**Stockage de playout (`ply`)** : jamais indexé ni surveillé, ni par l'interface, ni par l'API (scan refusé : 409 ;
surveillance ou indexation automatique refusées : 422), ni par le planificateur, les scans ou la revérification des
fichiers en attente du service indexer. Il doit être en écriture et ne peut pas recevoir un ingest (les fichiers reçus
doivent être indexés). Étiqueter `ply` un stockage existant coupe sa surveillance, annule ses scans en attente et oublie
ses fichiers en attente ; les médias déjà indexés depuis ce stockage restent dans la médiathèque. Supprimer un stockage
de playout supprime l'historique de ses envois (refusé tant qu'un envoi est actif) ; aucun fichier n'est supprimé.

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

Bruit retiré : les bibliothèques Elasticsearch et urllib3 ne journalisent plus chaque requête (avertissements et erreurs conservés) ; plus de « Connection pool is full » (pool de connexions vers le lanceur FFmpeg dimensionné à 8) ; un seul avertissement explicite au lieu d'une erreur à chaque démarrage pour l'instrumentation SQL des traces.

En local, `LOG_FORMAT=text` donne un format lisible. Aucun secret ni URL signée n'est journalisé.

### Consultation dans Grafana (Loki)

`docker-compose.logs.yml` (installé par défaut par `scripts/install.sh`) ajoute **Grafana Alloy**, qui collecte les logs des conteneurs du projet (et d'eux seuls) par l'API Docker, et **Loki**, qui les stocke. Les logs se consultent dans **Grafana** (`docker-compose.monitoring.yml`), à côté des métriques et des traces. Ils sont supprimés après `LOGS_RETENTION_DAYS` jours (7 par défaut, compacteur de Loki). Elasticsearch ne sert plus qu'à la recherche des médias.

- **Accès** : Grafana, tableau de bord **Theia — Logs** (`http://IP:3000/d/mam-logs`) : filtres Service, Niveau, Environnement et texte recherché (sans casse), période en haut à droite ; volume de logs par niveau, erreurs par service, puis les lignes. Requêtes libres : menu **Explore**, source « Logs Theia (Loki) », par ex. `{service="api", level=~"error|critical"}` ou `{service="api"} | json | status >= 500`.
- **Labels** (peu de valeurs, pour filtrer) : `service` (service Compose ou Swarm, `ffmpeg-job` pour les conteneurs FFmpeg dédiés), `level` (`debug`, `info`, `warning`, `error`, `critical`), `stream` (`stdout`/`stderr`), `environment` (`MAM_ENV`), `node` (nœud Swarm, `local` sous Compose). **Métadonnées structurées** (filtrables sans index : `| trace_id="…"`) : `trace_id`, `request_id`, `logger`, `event`. La ligne JSON complète des services Theia est conservée : `| json` donne accès à tous ses champs (`action`, `action_required`, `route`, `status`, `asset_id`, `job_id`…).
- **Niveaux uniformes** pour tous les services : ceux de Theia (logs JSON reconnus à leur forme `{"ts": …}`), et ceux extraits des logs de PostgreSQL, cAdvisor, alembic/uvicorn, des composants en logfmt (Prometheus, Alertmanager, exporters, Loki) et en JSON (Elasticsearch, Grafana, Jaeger). Redis et MinIO n'ont pas de niveau reconnu.
- **Conteneurs FFmpeg dédiés** : `service="ffmpeg-job"` (et non `transcoder`, dont ils héritent les étiquettes Compose) ; leur sortie d'erreur est au niveau `error` ; leur sortie standard, le flux d'avancement lu par le lanceur (`frame=…`), n'est pas collectée. L'identifiant du job figure dans les logs du lanceur et du transcoder (`| json | job_id="…"`).
- **Liens** : un log ouvre sa trace dans Jaeger (`trace_id`), une trace ouvre ses logs ; les tableaux de bord ouvrent les logs et les erreurs d'un service ; les alertes portent une requête LogQL (annotation `logs`).
- **Sécurité** : Loki n'est publié sur aucun port (réseau interne : Alloy écrit, Grafana lit) et n'a donc pas de secret ; la consultation passe par la connexion à Grafana. ⚠ Alloy tourne en root et lit le socket Docker (en lecture seule) : accès étendu à l'hôte. Image officielle, collecte limitée aux conteneurs de Theia.
- **Ressources** : Loki `LOKI_MEMORY` (512 Mo), Alloy `ALLOY_MEMORY` (256 Mo) ; environ 800 Mo d'images (contre 2,3 Go pour Kibana et Filebeat).
- **Tests** : `tests/test_logs_stack.py` (configuration, et pipeline réel : Loki et Alloy en conteneurs, conteneurs Theia simulés, requêtes LogQL) ; `tests/test_logs_format.py` (format, niveaux, journal d'accès, aucun mot de passe).
- **Docker Swarm** : `deploy/swarm/stack.logs.yml` (Alloy sur chaque nœud, Loki sur un nœud fixe : `MAM_LOKI_NODE`) — docs/deployment.md.
- **Ancienne pile Elastic** (Kibana, Filebeat) : retirée. Ses comptes Elasticsearch sont supprimés par `observability-setup` ; ses **données** (anciens logs `logs-mam-*`, index `.kibana*`) restent dans Elasticsearch jusqu'à `scripts/elastic-logs-cleanup.sh --apply` (sans option : inventaire et taille, aucune suppression). L'index de recherche des médias n'est jamais touché.


## Supervision (Grafana)

`docker-compose.monitoring.yml` (Docker Compose) et `deploy/swarm/stack.monitoring.yml` (Docker Swarm : Prometheus découvre chaque réplica, cAdvisor et node-exporter sur chaque nœud) supervisent tous les services et conteneurs de Theia, avec les mêmes tableaux de bord et alertes.

| Composant | Rôle |
|---|---|
| **Prometheus** | métriques `mam_*` de l'API, de l'indexer, du transcoder, de search-sync et de l'ingest (`METRICS_PORT=9100`, jamais publié) ; règles d'alerte ; rétention `PROMETHEUS_RETENTION` (15 j) et `PROMETHEUS_RETENTION_SIZE` (2 Go) |
| **cAdvisor** (≥ 0.54, nécessaire avec le stockage containerd de Docker 29) | CPU, mémoire, limites, réseau, E/S et OOM de chaque conteneur du projet `mam` et des conteneurs FFmpeg dédiés (`pod="ffmpeg-job"`) |
| **node-exporter** | CPU, mémoire et disques de l'hôte |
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
- **Tableaux de bord** : vue d'ensemble, conteneurs et hôte, API, files et workers, FFmpeg (proxys H.264, vignettes, pivot, conteneurs dédiés actifs et places réservées, 8 au plus), indexation, recherche et stockages, ingest (SRT et **MXL**), Redis/Elasticsearch/PostgreSQL/MinIO, logs, **médiathèque**.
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
- **Notifications** : copier `deploy/monitoring/alertmanager.yml` hors du dépôt, y déclarer un récepteur (e-mail, webhook…), mettre `ALERTMANAGER_CONFIG=<fichier>` dans `.env`, puis `docker compose up -d alertmanager`. Les secrets des récepteurs ne vont jamais dans Git.
- **Tests** : `tests/test_monitoring.py` vérifie que les tableaux générés sont à jour, que les cibles Swarm et Compose portent les mêmes étiquettes et que chaque requête porte sur une métrique réellement exposée (liste relevée sur la pile déployée : `tests/fixtures/compose_exporter_metrics.txt`). Il vérifie aussi les cibles Prometheus, l'absence de secrets en clair et l'absence de port publié hors de la boucle locale.

## Tests

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest
```

Les tests de migration (`tests/test_migrations.py`) nécessitent un PostgreSQL jetable ; ils sont ignorés sans `TEST_DATABASE_URL` :

```bash
docker run -d --rm --name mam-test-pg -e POSTGRES_PASSWORD=test -e POSTGRES_DB=mam_test -p 55432:5432 postgres:16-alpine
TEST_DATABASE_URL=postgresql+psycopg://postgres:test@localhost:55432/mam_test pytest
```

## Vérification de bout en bout

```bash
cp .env.example .env   # puis changer les mots de passe
scripts/verify_stack.sh
```

Le script vérifie, dans l'ordre :
1. les migrations sur un PostgreSQL jetable (aller-retour, et correspondance entre modèle et migrations) ;
2. la pile Compose : `/ready`, création d'un utilisateur, refus de `/assets` sans session, import d'une vidéo générée, indexation, puis vignette et proxy prêts ;
3. la persistance de Redis après un redémarrage ;
4. le rendu des piles Docker Swarm (`docker stack config`), si `deploy/swarm/mam.env` existe.

Il s'arrête au premier échec et indique le service à inspecter.

## Déploiement Docker Swarm

**Guide complet : [docs/deployment.md](docs/deployment.md)** — architecture, stockage et affinité de nœud, jobs
FFmpeg, initialisation du cluster, déploiement local et production (HTTPS), migration depuis Compose, mises à
jour et retour arrière, secrets et rotation, sauvegarde et restauration, supervision, logs, montée en charge,
retrait, dépannage, et comparaison Swarm / Nomad.

```bash
docker swarm init --advertise-addr <IP>                 # une fois
scripts/swarm.sh label <NŒUD> data media                # placement (volumes locaux ; fichiers médias sur le nœud média)
cp deploy/swarm/mam.env.example deploy/swarm/mam.env    # réglages non secrets
scripts/swarm.sh build && sudo -E scripts/swarm.sh secrets
scripts/swarm.sh deploy local                           # ou prod (Traefik, HTTPS) ; --no-logs / --no-monitoring
scripts/swarm.sh mounter && scripts/swarm.sh setup && scripts/swarm.sh verify http://<IP>:8000
```

```
deploy/swarm/
  stack.yml                    commun : données (nœud mam.data), application (nœud mam.media), secrets, réseau overlay
  stack.logs.yml               Loki (nœud fixe), Grafana Alloy (global)
  stack.monitoring.yml         Prometheus, Alertmanager, Grafana, Jaeger, cAdvisor et node-exporter (global), exporters
  stack.local*.yml             ports publiés directement (8000, 3000), sans TLS
  stack.prod*.yml              Traefik (80 → 443), overlay chiffré, hôtes MAM_HOST / GRAFANA_HOST
  node/storage-mounter.yml     montage SMB/NFS (Compose, nœud média : CAP_SYS_ADMIN refusé aux services Swarm)
  mam.env.example, local.env, production.env.example
```

- Jobs FFmpeg : conteneurs dédiés créés par `ffmpeg-launcher` sur le nœud média, isolés, limités, supprimés à la
  fin ; **8 au plus** (limite globale Redis).
- Mise à l'échelle : `docker service scale mam_api=3 mam_indexer=2 mam_transcoder=3` (ou `*_REPLICAS` puis
  `deploy`) ; pas d'autoscaling dans Swarm.
- PostgreSQL, Redis, MinIO et Elasticsearch restent à une instance, épinglés sur leur nœud (volumes locaux).
- État des tests : fichiers validés par `docker stack config` (Docker 29) et `tests/test_deploy_files.py` ;
  **aucun déploiement réel sur un Swarm n'a encore été fait** (docs/deployment.md, chapitre 0).

## Décisions provisoires

- Stockage S3 : MinIO, épinglé par digest. L'image `minio/minio` a été retirée de Docker Hub et de quay.io (constaté le 2026-11-25) ; le dépôt utilise `cgr.dev/chainguard/minio` (non root, uid 65532), dont seul le tag `latest` est gratuit, d'où l'épinglage par digest. Mettre à jour : `docker pull cgr.dev/chainguard/minio:latest` puis reporter le nouveau digest dans `docker-compose.yml` et `deploy/swarm/stack.yml`. À moyen terme, envisager une alternative S3 maintenue en libre (MinIO communautaire n'est plus distribué en image).
- File de tâches (`mam/queue.py`) : listes Redis, sans Celery/RQ. Une tâche = (type, asset) ; un verrou Redis empêche de la mettre deux fois en file. Une tâche prise passe dans une liste « en cours » et n'en sort qu'à la confirmation. En cas d'échec, elle est remise en file jusqu'à `TASK_MAX_RETRIES`, puis placée dans `mam:q:{file}:failed` avec l'erreur (consultable via `failed()` / `stats()`). Une tâche dont le worker s'arrête est reprise après `TASK_VISIBILITY_TIMEOUT` : une tâche peut donc s'exécuter deux fois, les traitements doivent être idempotents.
  - Les opérations sur plusieurs clés (mise en file avec verrou, confirmation, échec) sont des scripts Lua atomiques : un crash ne peut pas laisser un verrou sans tâche. La liste des échecs garde les 1000 dernières entrées.
  - Persistance : Redis en AOF (`appendfsync everysec`, donc jusqu'à environ 1 s de tâches perdues lors d'un crash), volume dédié, `maxmemory` sans éviction (Redis refuse les écritures plutôt que de supprimer des tâches).
  - Rattrapage depuis PostgreSQL (`mam/reconcile.py`, toutes les `RECONCILE_INTERVAL_SECONDS` dans l'indexer, ou `python -m mam.cli reconcile`) : remet en file les assets et dérivés `pending`/`processing` plus anciens que `RECONCILE_STALE_SECONDS`, ainsi que les dérivés attendus jamais créés. L'anti-doublon empêche toute duplication. Les éléments `failed` ne sont jamais relancés automatiquement.
- PostgreSQL, MinIO et Redis : mise à jour `stop-first` en Swarm, jamais deux conteneurs sur le même volume.
- ID des assets (migration 0029) : ID court **ajouté** à côté de l'UUID, qui reste la clé primaire et la clé des liens (dérivés, versions, audit, index, stockage `originals/{id}`) ; le remplacer aurait imposé une migration de toutes les tables et des objets stockés. Tirage aléatoire (`secrets`) plutôt qu'un compteur : 6 caractères suffisent sans révéler le volume ni l'ordre de création, et aucun compteur central n'est nécessaire avec plusieurs réplicas. Attribution par un hook SQLAlchemy `before_insert` (`mam/models.py`, vérification en base puis nouveau tirage si l'ID est pris) ; la contrainte d'unicité `assets_code_key` reste la garantie finale. Pas de liste des ID retirés : un ID d'asset supprimé peut être retiré (voir « ID des assets »).
- Migrations : `alembic upgrade head` au démarrage de l'API (idempotent) ; en Swarm, `scripts/swarm.sh migrate` (job) avant une mise à jour.
- Indexer : statut `pending` → `processing` → `indexed` ou `failed`.
  - Type MIME `video/*`, `audio/*`, `image/*` : le fichier est téléchargé dans un fichier temporaire puis lu par ffprobe (arguments séparés, sans shell, avec délai). Métadonnées stockées : type détecté, format, débit, flux (codec, dimensions, audio), durée pour la vidéo et l'audio, et `type_mismatch` si le type détecté diffère du type déclaré.
  - Autre type MIME : `indexed` avec les métadonnées de base, sans ffprobe.
  - Fichier illisible par ffprobe : `failed` immédiatement, sans nouvelle tentative, pour ne pas bloquer la file.
  - Erreur transitoire (stockage, base, délai ffprobe) : retour à `pending` et nouvelle tentative, puis `failed` après `TASK_MAX_RETRIES`. Le message est enregistré dans `error`.
  - Arrêt propre sur SIGTERM, après la tâche en cours. Le worker reprend aussi les tâches abandonnées par un autre worker (toutes les 30 s).
- Transcoder (`python -m mam.transcoder.worker`) : quand l'indexer termine, il met en file une vignette (vidéo ou image) et un proxy (vidéo seulement).
  - Vignette JPEG : image prise à 10 % de la durée d'une vidéo (repli sur la première image), ou l'image elle-même.
  - Proxy **toujours H.264 dans un MP4**, lisible par les navigateurs, **quel que soit le format pivot** choisi dans « Paramètres » (deux réglages distincts : le pivot est un fichier de travail MXF/MOV, le proxy sert à la lecture web). Paramètres FFmpeg : H.264 profil High, 4:2:0 8 bits (`yuv420p`), largeur et hauteur paires, hauteur limitée par `PROXY_MAX_HEIGHT`, désentrelacement des seules images entrelacées (sources 1080i), première piste audio en AAC stéréo 48 kHz, index en tête (`+faststart`) pour lire et se déplacer avant la fin du téléchargement.
  - **Un proxy n'est déclaré prêt (et le lecteur affiché) que s'il est réellement lisible** : après l'encodage, ffprobe vérifie le conteneur MP4, la vidéo H.264 (Baseline, Main ou High) en `yuv420p`, des dimensions paires, un audio AAC ou absent, et la place de l'index MP4 (`moov` avant `mdat`). Sinon le job passe en échec avec la raison (« proxy non lisible dans un navigateur : … »), relançable, et rien n'est publié. Tests : `tests/test_transcoder.py` (sources MXF MPEG-2 4:2:2 entrelacé + PCM 4 canaux et ProRes 10 bits réellement transcodées).
  - Chaque dérivé a sa ligne `derivatives` et une clé fixe `derivatives/{asset_id}/{thumbnail.jpg|proxy.mp4}` : un nouveau traitement écrase le même objet, sans doublon.
  - Échec FFmpeg, sortie vide ou trop volumineuse : `failed` sans nouvelle tentative. Délai dépassé, stockage ou base indisponible : nouvelle tentative, puis `failed` après `TASK_MAX_RETRIES`.
  - Type de média non pris en charge : tâche ignorée, la file n'est pas bloquée.
- Synchronisation de la recherche (préparation, migration 0003) : PostgreSQL reste la source de vérité.
  - Toute écriture ORM qui crée, modifie ou supprime un asset ou un dérivé ajoute une ligne `search_outbox(asset_id)` dans la même transaction. Un rollback n'écrit donc rien, et un changement validé ne peut pas être perdu.
  - `assets.version` est incrémentée en SQL (`version = version + 1`) à chaque modification de l'asset ou d'un de ses dérivés. Elle servira de version externe dans l'index.
  - Mécanisme : hook SQLAlchemy `before_flush` dans `mam/models.py`. Un `UPDATE`/`DELETE` SQL direct le contourne et doit ajouter lui-même sa ligne d'outbox.
  - La migration remplit l'outbox avec les assets existants, pour leur première indexation.

## Licence

Theia est distribué sous licence [Apache 2.0](LICENSE) (voir aussi [NOTICE](NOTICE)).
Contributions : [CONTRIBUTING.md](CONTRIBUTING.md). Signalement de failles : [SECURITY.md](SECURITY.md).
