# Theia — rôle de chaque service

Ce document décrit, service par service, ce que fait chaque conteneur de la pile, comment il travaille, avec qui
il échange, et ce qu'il ne fait pas. Installation et exploitation : [installation.md](installation.md). Détail
fonctionnel et API : [api.md](api.md) et les autres guides listés dans le [README](../README.md#documentation).
Schémas complets (qui parle à qui, appels exacts, vie d'un média, identifiants, machines à états) :
[Theia-services-et-cycle-de-vie.pdf](Theia-services-et-cycle-de-vie.pdf). Source : `docs/src/Theia-services-et-cycle-de-vie.html` ;
régénérer avec `uv run --no-project --with playwright python docs/src/build_pdf.py "$PWD/docs/src/Theia-services-et-cycle-de-vie.html" docs/Theia-services-et-cycle-de-vie.pdf`.

Sommaire : [Vue d'ensemble](#vue-densemble) · [Liaisons entre services](#liaisons-entre-services)
- **Application** : [api](#api) · [indexer](#indexer) · [transcoder](#transcoder) · [ffmpeg-launcher](#ffmpeg-launcher) ·
  [conteneurs de jobs FFmpeg](#conteneurs-de-jobs-ffmpeg) · [search-sync](#search-sync) · [workflow](#workflow) ·
  [script-proxy](#script-proxy) · [ingest](#ingest) · [storage-mounter](#storage-mounter) · [guardian](#guardian) · [db-backup](#db-backup)
- **Infrastructure** : [postgres](#postgres) · [postgres-replica](#postgres-replica) · [redis](#redis) · [minio](#minio) ·
  [elasticsearch](#elasticsearch) · [traefik](#traefik)
- **Facultatifs** : [logs](#logs--loki-et-grafana-alloy) · [supervision](#supervision--grafana-prometheus-et-compagnie) · [essais](#services-dessai)
- [Parcours d'un média](#parcours-dun-média-de-bout-en-bout)

---

## Vue d'ensemble

```
                     navigateur / clients API
                               │ HTTPS 443 (traefik, Swarm en production) ou HTTP 8000
                               ▼
   ┌──────────────────────────── api ────────────────────────────┐
   │ interface web, API, droits, sessions, migrations au démarrage │
   └──┬─────────────┬─────────────┬──────────────┬───────────────┘
      │             │             │              │ identifiants SMB
  PostgreSQL      Redis         MinIO      storage-mounter ──mount──▶ NAS SMB/NFS
  (vérité)    (files, places,  (fichiers)        ▼ STORAGE_HOST_ROOT/<id> (vu par api, indexer,
      │          verrous)                          transcoder, ingest, guardian)
      ├──▶ postgres-replica (Swarm avec worker : copie en continu)

  indexer ─── file « index » ──▶ ffprobe, scans des stockages, rattrapage ──▶ file « derive »
  transcoder ◀── file « derive » (vignettes, proxys, pivots) et base (travaux des workflows, envois Send to)
      │ HTTP + jeton                                     └──▶ destinations SFTP, FTP(S), S3
      ▼
  ffmpeg-launcher ──socket Docker──▶ conteneurs FFmpeg (un par job, 12 au plus, supprimés à la fin)
                                         └─ scripts « avec accès réseau » ──▶ script-proxy ──▶ Internet
  search-sync ── outbox PostgreSQL → file « search » ──▶ Elasticsearch
  workflow ──── étapes prêtes (PostgreSQL) ──▶ actions, travaux pour le transcoder, API externes, alertes
  ingest ◀───── SRT/UDP 9000-9003 (émetteurs) ; MXL (/dev/shm/mxl, même serveur) ──▶ file « index »
  guardian ──── interroge l'API, relit les originaux ──▶ message aux administrateurs
  api, indexer ──LDAPS/StartTLS──▶ annuaire AD/LDAP (facultatif)
```

| Service | Type | Image (cible Dockerfile) | Port publié | Mise à l'échelle |
|---|---|---|---|---|
| `api` | application | `runtime` | 8000/tcp | plusieurs réplicas possibles (sans état) |
| `indexer` | worker | `media` | — | plusieurs possibles (verrous Redis) |
| `transcoder` | worker | `media` | — | plusieurs possibles (limite globale de 12 jobs FFmpeg conservée) |
| `transcoder-extra` (Swarm) | worker | `media` | — | **un par worker FFmpeg sans ingest** (workers 2 à 4) ; même code que `transcoder`, sans les proxys en direct |
| `db-backup` (Swarm) | worker | `media` | — | une instance, sur le nœud de la base (Compose : ce travail est fait par `transcoder`) |
| `guardian` | worker | `runtime` | — | une instance ; nœud `mam.ingest` en Swarm |
| `ffmpeg-launcher` | service interne | `runtime` | — | **un par hôte Docker** |
| conteneurs FFmpeg | jetables | image du transcoder | — | créés à la demande, 12 au plus |
| `search-sync` | worker | `runtime` | — | plusieurs possibles |
| `workflow` | worker | `runtime` | — | plusieurs possibles (étapes prises avec SKIP LOCKED) ; Swarm : nœud media |
| `script-proxy` | service interne | `runtime` | — (3128, réseau interne) | une instance ; nœud media en Swarm |
| `ingest` | service réseau | `media-mxl` avec MXL (défaut du script), sinon `media` | 9000-9003/udp | **une seule instance** (ports d'écoute) |
| `storage-mounter` | service privilégié | `mounter` | — | **un par hôte** qui porte les montages (Swarm avec workers : manager principal + un secondaire par worker, même configuration) |
| `postgres`, `redis`, `minio`, `elasticsearch` | infrastructure | PostgreSQL, Valkey, MinIO (Chainguard), Elasticsearch | — (console MinIO 9001 en local) | une instance |
| `postgres-replica` (Swarm avec worker) | infrastructure | PostgreSQL | — | une instance, sur un worker |
| `traefik` (Swarm, production) | infrastructure | Traefik | 80, 443/tcp (et 3000, 8443 avec l'accès par adresse IP) | une instance, sur le manager |

Principes communs aux services de Theia :

- **Logs JSON sur stdout** : horodatage UTC, niveau, service, environnement, message, `request_id` et `trace_id`.
  Jamais de secret.
- **Pas d'état local durable** : les fichiers vont dans MinIO (ou restent sur leur stockage SMB/NFS d'origine),
  les états dans PostgreSQL.
- **Files Redis** avec tentatives limitées, anti-doublon et reprise des tâches abandonnées. Une tâche est
  **idempotente** : la rejouer ne crée pas de doublon.
- **Utilisateur non privilégié** (UID 10001), sauf `storage-mounter`, et limites CPU et mémoire par conteneur.
- Métriques Prometheus sur un port interne (`METRICS_PORT=9100`, jamais publié) quand la supervision est
  active.

---

## Liaisons entre services

Qui parle à qui, par quel protocole, et avec quelle authentification (relevé dans `docker-compose*.yml`,
`mam/config.py` et le code). **En dehors des appels HTTP internes ci-dessous, les services ne s'appellent
jamais directement** : ils échangent par les files Redis et par PostgreSQL (outbox de recherche, étapes et travaux des workflows).

**Entrées et sorties externes**

| De | Vers | Protocole, port | Objet | Authentification |
|---|---|---|---|---|
| navigateur, clients API | `api` | HTTP 8000/tcp (publié), ou HTTPS 443/tcp par `traefik` | interface `/ui`, API REST, médias (vignettes, proxys, originaux) | cookie de session `mam_sess_…` ou `Authorization: Bearer mam_pat_…` |
| émetteurs SRT | `ingest` | SRT, UDP 9000-9003 (publié, `INGEST_BIND`) | réception des flux en direct | phrase secrète SRT, **obligatoire** pour chaque source |
| applications MXL | `ingest` | mémoire partagée (`/dev/shm/mxl`, même serveur) | lecture des flux MXL | aucune (accès local au domaine) |
| `storage-mounter` | NAS | SMB 445/tcp, NFS 2049/tcp | montage des stockages sous `STORAGE_HOST_ROOT` | identifiants SMB (fichier 0600 du volume `mountercreds`) |
| `api`, `indexer` | annuaire AD/LDAP | LDAPS 636/tcp ou StartTLS 389/tcp | connexion des comptes de l'annuaire (`api`), synchronisation (`indexer`) | compte de service, mot de passe chiffré par `MAM_SECRET_KEY` |
| `transcoder` | stockages SMB/NFS en écriture | montage `/storages` | envoi « Send to » (`ply`), brique « Déposer sur un stockage », suppression demandée par un workflow, sauvegardes de la base | droits du partage |
| `transcoder` | destinations externes | SFTP, FTP, FTPS, S3, HTTP(S) pour TAMS | briques Livrer, Archiver, Restaurer, Envoyer vers TAMS, Importer depuis TAMS ; sauvegardes de la base | identifiants de la destination, chiffrés par `MAM_SECRET_KEY` |
| `workflow` | API déclarées, serveur de courriel, Matrix | HTTP(S), SMTP | brique « Appel d'API », notifications, alertes | identifiants chiffrés par `MAM_SECRET_KEY` |
| systèmes externes | `api` | HTTP(S), adresse signée du workflow | déclencheur « Webhook » | signature dans l'adresse, et du corps si elle est réglée |
| `script-proxy` | hôtes d'API déclarés ou Internet | HTTP, HTTPS | scripts de workflow « avec accès réseau » | identifiant signé, propre à chaque travail |
| `guardian` | serveur de courriel, Matrix | SMTP, HTTPS | Theia ne répond plus ; Theia est de retour | canal de Paramètres → Notifications |
| opérateurs | Grafana | HTTP 3000/tcp (publié, `CONSOLES_BIND`) | supervision, logs, traces | compte Grafana |

**Appels HTTP internes** (réseau Compose, jamais publiés)

| De | Vers | Port | Routes | Authentification |
|---|---|---|---|---|
| `api` | `storage-mounter` | 8091 (`MOUNTER_URL`) | `POST /test`, `PUT /credentials/{id}`, `DELETE /credentials/{id}`, `GET /health` | jeton `MOUNTER_TOKEN` |
| `transcoder` | `ffmpeg-launcher` | 8090 (`LAUNCHER_URL`) | `POST /jobs` (réponse NDJSON : `started`, `progress`, `done`), `DELETE /jobs/{id}`, `GET /capacity`, `GET /nvenc`, `GET /opencl`, `GET /health` | jeton `LAUNCHER_TOKEN` |
| `guardian` | `api` | 8000 | `GET /ready` toutes les 30 s | aucune |
| `workflow` | Alertmanager | 9093 (`ALERTMANAGER_URL`) | lecture des alertes en cours | aucune (réseau interne) |
| `ffmpeg-launcher` | Docker Engine | socket `/var/run/docker.sock` | création, suivi et suppression des conteneurs FFmpeg | accès au socket (seul service à le monter) |

**Données** (réseau interne, aucun port publié)

| Service | Port | Utilisée par |
|---|---|---|
| PostgreSQL | 5432 (`DATABASE_URL`) | tous les services applicatifs (états, droits, jobs, outbox) |
| Redis | 6379 (`REDIS_URL`) | files `index`, `derive`, `derive-live`, `search` ; places FFmpeg (`mam:ffmpeg:slots`) ; verrous, limitation des connexions |
| MinIO (S3) | 9000 (`S3_ENDPOINT_URL`) | `api` (dépôt, lecture des médias), `indexer`, `transcoder` (dérivés, fichiers des workflows), `ingest` (enregistrements finalisés), `guardian` (relecture des originaux) |
| Elasticsearch | 9200 (`ES_URL`) | `api` (recherche, repli SQL si indisponible), `search-sync` (écriture) |

**Files Redis entre services**

| File | Producteurs | Consommateur |
|---|---|---|
| `index` | `api` (dépôt, relance, nouvelle version), `ingest` (finalisation), `indexer` (scans des stockages, rattrapage), `workflow` et `transcoder` (média créé par un workflow, watch folder) | `indexer` |
| `derive` | `indexer` (après indexation, rattrapage), `api` (relance d'un job, régénération, pivot), `workflow` (brique qui refait un dérivé), `transcoder` (forme d'onde après le proxy) | `transcoder` |
| `derive-live` | `ingest` (proxy en direct pendant la réception, prioritaire) | `transcoder` |
| `search` | relais de l'outbox PostgreSQL (`search-sync`) | `search-sync` |

Les travaux média des workflows et les envois Send to n'utilisent pas ces files : ils attendent dans PostgreSQL
(`workflow_media_jobs`, envois), où le transcoder les prend par ordre de priorité.

**Supervision** (si installée)

| De | Vers | Port | Objet |
|---|---|---|---|
| Prometheus | `api`, `indexer`, `transcoder`, `search-sync`, `ingest`, `workflow` | 9100 (`/metrics`) | métriques `mam_*` |
| Prometheus | exporters Redis (9121), Elasticsearch (9114), PostgreSQL (9187), MinIO (9000), Traefik (8080), cAdvisor (8080), node-exporter (9100) | — | dépendances, conteneurs, hôte |
| Alloy | Docker Engine, puis Loki | socket Docker (lecture seule), Loki 3100 (`/loki/api/v1/push`) | logs des conteneurs |
| services | Alloy, puis Jaeger | OTLP HTTP 4318 | traces OpenTelemetry et graphe des services |
| Prometheus | Alertmanager | 9093 | alertes |
| Grafana | Prometheus, Loki, Jaeger, Alertmanager | réseau interne | consultation |

---

## Application

### api

**Rôle** : point d'entrée unique de Theia. Il sert l'**interface web** et l'**API** HTTP, et applique toutes
les règles d'accès.

| Responsabilité | Détail |
|---|---|
| Interface web | fichiers statiques sous `/ui` (JavaScript sans framework, CSP stricte) |
| Authentification | sessions révocables (expiration, inactivité), tokens d'API (hachés, expiration, permissions), limitation des échecs de connexion, page de première configuration (`/setup`) tant qu'aucun administrateur n'existe ; comptes de l'annuaire AD/LDAP : mot de passe vérifié par l'annuaire (bind chiffré), jamais stocké ; annuaire injoignable → 503, comptes locaux toujours utilisables |
| Autorisations | droits par dossier (Interdit / Lecture seule / Modification, hérités, avec exceptions), groupes, rôles ; contrôlés **côté serveur** à chaque requête |
| Subclips et projets | chaque subclip a son média enfant, qui désigne l'original du média d'origine sans le copier ; son proxy et sa vignette sont découpés dans le proxy du média d'origine, attendu s'il n'est pas prêt (repli sur l'original s'il a échoué) ; projets de montage déposés avec leur dossier et leurs LUT, rendus en ZIP ([ingest.md](ingest.md#projets-de-montage)) |
| Import | réception des fichiers (`POST /assets`), dépôt dans MinIO, création de l'asset (avec son ID court de 6 caractères) et de la tâche d'indexation |
| Consultation | fiches, métadonnées personnalisées, versions, dossiers, glisser-déposer, jobs, activité |
| Médias | vignettes, proxys, pivots et originaux servis **par l'API seulement**, après contrôle des droits ; jeton média court pour les balises `<video>` et `<img>` ; lecture par plages (`Range`) |
| Recherche | requêtes Elasticsearch filtrées par les dossiers lisibles (titre, nom de fichier, métadonnées, ID de l'asset) ; **repli automatique en SQL** si Elasticsearch est indisponible |
| Pilotage | déclaration des stockages (transmis à storage-mounter), sources d'ingest (SRT, MXL : domaines et flux, lecture seule ; domaine par défaut et domaine de chaque enregistrement, page MXL bêta), Paramètres (format pivot), relances de jobs, envois Send to, annuaire AD/LDAP (configuration, mot de passe du compte de service chiffré avec `MAM_SECRET_KEY`, test de connexion, demande de synchronisation) |
| Audit | connexions, changements de droits, dépôts, suppressions, accès refusés, téléchargements |
| Réponses | JSON de plus de 1 Ko compressé en gzip (jamais les médias, téléchargements ni réponses partielles) ; `GET /folders` avec ETag (version des droits) : `304` sans corps si rien n'a changé |
| Santé | `/health` (processus vivant), `/ready` (PostgreSQL, Redis et MinIO joignables, sinon 503 avec le détail) |

**Au démarrage** : `alembic upgrade head` (migrations), puis `uvicorn`. Les workers attendent que l'API soit
saine avant de démarrer, ce qui garantit que les tables existent.

**Échanges** : PostgreSQL (lecture et écriture), Redis (mise en file, jetons média, limitation des connexions),
MinIO (dépôt, lecture des médias), Elasticsearch (recherche), storage-mounter (identifiants SMB et tests de
connexion, par HTTP interne avec `MOUNTER_TOKEN`), annuaire AD/LDAP (si configuré : test de connexion, vérification
du mot de passe des comptes de l'annuaire). Il lit aussi les stockages montés, en **lecture seule**, pour
l'aperçu et le téléchargement des médias indexés en place, et le domaine MXL (`/mxl`, lecture seule) pour la
découverte des flux.

**Ne fait pas** : aucun traitement lourd (ffprobe, FFmpeg). Il délègue tout aux workers par les files.

**Si l'API s'arrête** : l'interface et l'API sont indisponibles, mais les traitements en cours continuent dans
les workers.

---

### indexer

**Rôle** : **analyser** les médias et **découvrir** ceux des stockages SMB/NFS.

| Tâche | Détail |
|---|---|
| Indexation (file `index`) | ffprobe sur le fichier : type réel (vidéo, audio, image, MXF), durée, dimensions, codecs. Il corrige le type MIME déclaré s'il est faux, puis met en file les dérivés (vidéo : vignette + proxy ; image : vignette ; pivot si l'option est active) et, dans la même transaction, lance les workflows « Média prêt ». Format non pris en charge : asset marqué en échec avec un message, **sans bloquer la file** |
| Scans des stockages | indexation en place : liste les dossiers et lit les attributs ; nouveau fichier → asset (clé unique stockage + chemin, aucun doublon) ; modifié → réindexé ; disparu → « absent du stockage » (jamais supprimé) |
| Surveillance (watch folder) | scans périodiques par stockage surveillé (60 s minimum) ; fichier indexé seulement si sa taille et sa date sont **stables** entre deux observations (`STORAGE_STABLE_SECONDS`) ; scan de réconciliation après une reconnexion |
| Annuaire AD/LDAP | fil `ldap-sync` : synchronisation des comptes depuis AD/LDAP si elle est activée dans l'interface (une fois par jour par défaut, ou à la demande) ; verrou Redis : une seule à la fois ; exécutions interrompues reprises sans doublon ([access-control.md](access-control.md#annuaire-adldap-synchronisation-des-comptes)) |
| Rattrapage (reconcile) | toutes les `RECONCILE_INTERVAL_SECONDS` : remet en file les assets et dérivés restés `pending` ou `processing` trop longtemps (worker arrêté, tâche perdue), et crée le média enfant d'un subclip qui n'en a pas. Verrou Redis : une seule exécution à la fois |
| Purge des anciens jobs | une fois par heure : supprime les envois Send to, les scans de stockage et les jobs de workflow **terminés** depuis plus longtemps que la durée choisie dans Paramètres → Suppression des jobs (30 jours par défaut, `JOBS_RETENTION_DAYS` ; le dernier scan de chaque stockage est gardé). Journal d'audit : au-delà de `AUDIT_RETENTION_DAYS` jours (90). Vignettes, proxys, formes d'onde et pivots terminés : retirés de la page Jobs après le même délai, fichiers gardés. Jamais : jobs en attente ou en cours. Verrou Redis : un seul réplica à la fois |

**Sécurité** : ffprobe est lancé avec une liste d'arguments (sans shell), une liste blanche de protocoles et un
délai maximal (`FFPROBE_TIMEOUT_SECONDS`). Les stockages sont montés **en lecture seule** pour l'indexer : il ne
modifie, ne déplace ni ne renomme jamais un fichier source.

**Échanges** : PostgreSQL, Redis (files `index` → `derive`, verrous du rattrapage et de la synchronisation
AD/LDAP), MinIO (fichiers importés), montages `/storages` (lecture), annuaire AD/LDAP (si activé : lecture des
comptes avec le compte de service, LDAPS ou StartTLS ; mot de passe déchiffré avec `MAM_SECRET_KEY`).

**Ne fait pas** : aucune production de fichier (vignettes, proxys) ; c'est le travail du transcoder. Il ne
scanne jamais les stockages de playout (`ply`), ni un stockage non monté (une coupure ne passe pas pour une
suppression).

---

### transcoder

**Rôle** : **produire les fichiers dérivés** et **livrer les envois Send to**. Il organise les jobs, et délègue
l'exécution de FFmpeg à des conteneurs dédiés.

| Tâche | Résultat |
|---|---|
| Vignette | JPEG (`THUMBNAIL_WIDTH`) : image d'une photo, ou image représentative d'une vidéo |
| Proxy vidéo | **toujours H.264 / MP4**, en **SD** (≤ `PROXY_MAX_HEIGHT`, 576 lignes : 1024×576 en 16:9, `PROXY_CRF`, `PROXY_PRESET`), lisible dans le navigateur ; **NVENC** si un GPU NVIDIA est réellement utilisable, sinon libx264 (mode affiché dans le job) |
| Format pivot | profil choisi dans Paramètres (aucun par défaut ; MXF XDCAM HD422 recommandé) ; décision critère par critère : aucun transcodage si l'original est déjà conforme |
| Proxy en direct (ingest) | suit l'enregistrement SRT pendant qu'il grossit et produit des segments HLS H.264 envoyés dans MinIO ; à la fin, réassemblé sans réencodage et validé, il **devient le proxy définitif** (sinon calcul habituel) ; segments supprimés une fois le proxy prêt (ou gardés quelques jours : [TAMS](api.md#tams)) |
| Travaux média des workflows | transcodage, contrôle qualité, sonie, sous-titres, transcription Whisper, incrustation, copies, dépôts… : pris en base par ordre de priorité, jusqu'à `WORKFLOW_MEDIA_CONCURRENCY` à la fois ([workflows.md](workflows.md)) |
| Transferts des workflows (Livrer, Archiver, Restaurer) | SFTP (Paramiko), FTP / FTPS (ftplib), S3 (boto3) vers les destinations de Paramètres → Destinations, depuis le nœud media |
| Texte à l'image (OCR) | images extraites par un conteneur FFmpeg, lues par Tesseract dans le transcoder (CPU, un fil par job) |
| Watch folders des workflows (fil `workflow-watch`) | surveille les dossiers SMB/NFS des déclencheurs **Watch folder** (montages du nœud media), importe chaque fichier stable et lance le workflow ([workflows.md](workflows.md#watch-folder)) ; actif si `WORKFLOW_MEDIA_CONCURRENCY` > 0 |
| Sauvegardes de la base | vers un stockage SMB/NFS ou une destination ([installation, § 14](installation.md#14-sauvegarde-et-restauration)) ; en Compose, aussi la copie locale et la restauration (en Swarm : [db-backup](#db-backup)) |
| Envois Send to (fils dédiés, `SEND_CONCURRENCY`) | copie vers le stockage `ply`, contrôle PAD (EBU R 103, EBU R 128), transcodage et encapsulation AS-10 (bmx) si nécessaire, contrôle du fichier final, renommage atomique, vérification à destination ; ou livraison au format pivot (« Envoyer quand même ») |

**Déroulement d'un job** :

```
file Redis ──▶ transcoder ──(HTTP + LAUNCHER_TOKEN)──▶ ffmpeg-launcher ──▶ conteneur FFmpeg du job
                   │
                   ├─ 1. réserve une place FFmpeg (Redis, 12 au plus, tous workers confondus)
                   ├─ 2. prépare /work/<job> (volume mam-ffmpeg-work) et y met la source (copiée une fois par nœud)
                   ├─ 3. demande l'exécution au lanceur ; suit la progression (page Jobs)
                   ├─ 4. vérifie le fichier produit, l'envoie dans MinIO
                   └─ 5. enregistre l'état, la progression et l'erreur en base ; libère la place
```

- **File d'attente** : un fil ne prend une tâche **qu'après avoir obtenu une place**. Les jobs excédentaires
  restent `pending` et démarrent dès qu'une place se libère. Si le lanceur est plein (places GPU prises, par exemple), il
  garde un tour par demande : priorité la plus haute, puis la plus ancienne (« En attente d'une place FFmpeg », page Jobs).
- **Plusieurs workers (Swarm)** : chaque nœud FFmpeg a son transcoder (`transcoder` sur le nœud d'ingest,
  `transcoder-extra` sur les autres) et son lanceur, joint par un socket Unix local (`LAUNCHER_URL=unix://…`).
  Une place est prise à la fois dans la limite du cluster (12 au plus) et dans celle du nœud (`MAM_NODE`) ; seul
  le transcoder du nœud d'ingest suit les proxys en direct (`TRANSCODER_LIVE`).
- **Limites** : vignettes, durée maximale `FFMPEG_TIMEOUT_SECONDS`. Proxys et pivots n'ont pas de durée fixe :
  arrêt si FFmpeg ne progresse plus (`FFMPEG_IDLE_TIMEOUT_SECONDS`) ou au plafond `FFMPEG_MAX_JOB_SECONDS`.
  Espace disque contrôlé avant de lancer (`PROXY_MIN_FREE_BYTES`, `PIVOT_MIN_FREE_BYTES`).
- **Échec** : message de FFmpeg conservé, tentatives limitées, puis « En échec » avec **Relancer** (page Jobs ou
  fiche du média). Une relance ne crée jamais de doublon.
- **Arrêt normal** (déploiement, redémarrage) : les travaux de workflow et les envois en cours sont rendus, le nouveau
  transcoder les reprend aussitôt. **Job de workflow annulé** : son conteneur est arrêté en quelques secondes.
- **Plantage** : ses places reviennent seules à l'expiration du bail (60 s) et la tâche est reprise
  par la file (`TASK_VISIBILITY_TIMEOUT`). Un envoi Send to interrompu recommence depuis le début, et son dossier
  temporaire est supprimé.

**Échanges** : Redis, PostgreSQL, MinIO, ffmpeg-launcher, montages `/storages`, destinations externes. Il n'écrit sur un
stockage que pour un envoi (`ply`), un dépôt ou une sauvegarde, toujours sous un nom temporaire puis renommé. Un original
indexé n'est jamais modifié ; il n'est supprimé que par une action explicite d'un workflow (brique Supprimer « L'asset et ses
fichiers », option « supprimer la source » d'un watch folder), jamais sur un stockage en lecture seule.

**Ne fait pas** : aucun accès au socket Docker (seul le lanceur l'a), aucune indexation, aucune réception de
flux.

---

### ffmpeg-launcher

**Rôle** : **seul service autorisé à créer des conteneurs**. Il exécute un job FFmpeg à la demande du
transcoder, dans un conteneur jetable et restreint.

| Point | Détail |
|---|---|
| API interne | `POST /jobs` (exécuter un job, progression en flux), `GET /capacity` (places), `GET /nvenc` et `GET /opencl` (GPU utilisable pour NVENC / pour l'analyse EBU R 103 ? essai réel), `GET /health` ; jeton `LAUNCHER_TOKEN` comparé à temps constant ; **aucun port publié** |
| Validation | outils autorisés : `ffmpeg`, `raw2bmx`, `mxf2raw`, et `python3` (brique Script, arguments fixés) ; nombre et taille des arguments bornés ; chemins limités à `/work/<job>/` (et `/output` pour un envoi) ; montages choisis **par le lanceur**, jamais fournis par l'appelant |
| Conteneur créé | image fixe (`FFMPEG_JOB_IMAGE`), **aucun réseau** (seule exception : un script « avec accès réseau », relié au seul [script-proxy](#script-proxy)), système de fichiers en lecture seule, UID 10001, toutes capacités retirées, `no-new-privileges`, limites `FFMPEG_CONTAINER_CPUS` / `_MEMORY` / `_PIDS` ; GPU attribué si NVENC (encodage), OpenCL (contrôle PAD) ou CUDA (transcription) est utilisable |
| Limite | 12 conteneurs au maximum, ramenée selon le CPU et la mémoire de l'hôte (valeur journalisée `launcher_ready`) ; refus (429) au-delà, en seconde barrière après les places Redis |
| Fiabilité | appels Docker courts limités à 30 s ; flux de journaux et attentes de fin sur une connexion Docker propre à chaque job ; verrou interne attendu 30 s au plus (sinon **503**, que le transcoder traite comme un lanceur plein : attente sans consommer les tentatives) ; `/health` en **échec si le verrou est tenu plus de 2 min** (Swarm remplace le lanceur en 4 min environ) ; lanceur injoignable pendant un redémarrage : jobs, dérivés et proxys en attente, jamais en échec (constat du test de charge de 2 h, 22/12/2026) |
| Nettoyage | conteneur **toujours supprimé** à la fin (succès, échec, délai, appelant déconnecté) ; au démarrage, suppression des conteneurs de jobs restants ; toutes les 30 s, suppression des orphelins |

**Pourquoi un service séparé** : le socket Docker équivaut à un accès root sur l'hôte. Il est isolé dans un
petit service à l'API très étroite, plutôt que donné au transcoder, qui manipule des fichiers non fiables.

**Ne fait pas** : il ne lit pas la base et n'a pas d'identifiants S3 ; il ne décide pas des jobs à lancer.

---

### Conteneurs de jobs FFmpeg

**Rôle** : exécuter **un seul** traitement (FFmpeg, bmx pour un envoi PAD, Whisper, script d'un workflow), puis disparaître.

- Ils sont créés par ffmpeg-launcher, avec l'étiquette `mam.ffmpeg-job`, et visibles pendant le job avec
  `docker ps --filter label=mam.ffmpeg-job`.
- Ils ne voient que le dossier de leur job : `/work/<job>`, ou `/output` (le dossier temporaire d'un envoi sur
  le stockage `ply`).
- Sans réseau (sauf script autorisé, voir [script-proxy](#script-proxy)), ils ne peuvent ni joindre la base, ni MinIO, ni Internet, même si un fichier piégé exploitait une
  faille de FFmpeg.
- Leurs logs (stderr de FFmpeg) sont collectés sous `service="ffmpeg-job"` (Loki, niveau error). Le statut
  et l'erreur restent en base après leur suppression.

---

### search-sync

**Rôle** : tenir l'**index de recherche Elasticsearch** à jour à partir de PostgreSQL.

| Étape | Détail |
|---|---|
| Relais (outbox) | chaque modification d'un asset écrit, dans la même transaction, une ligne dans une table outbox de PostgreSQL ; le relais la lit par lots (`SYNC_BATCH_SIZE`, toutes les `SYNC_POLL_INTERVAL_SECONDS`) et la place dans la file `search`. Aucun changement ne se perd, même si Redis ou Elasticsearch sont arrêtés |
| Synchronisation | chaque tâche **relit l'asset** dans PostgreSQL : présent → document indexé (ID, nom, titre, description, type, tags, dates, durée, dimensions, dossier) ; absent → document supprimé. Rejouer une tâche est sans risque |
| Démarrage | crée l'index et ses mappings (analyse française, préfixes) s'ils n'existent pas ; redémarre si Elasticsearch est injoignable |

**Principe** : PostgreSQL est la source de vérité, et Elasticsearch n'est qu'un **index reconstructible**. En cas
d'écart, `python -m mam.cli reindex` le reconstruit ; `reindex --repair` le répare en place (conseillé chaque
nuit).

**Ne fait pas** : il ne répond pas aux recherches (c'est l'API) et n'indexe jamais le contenu binaire des
fichiers.

---

### workflow

**Rôle** : exécuter les **workflows** (briques : [workflows.md](workflows.md)) : faire avancer chaque job de brique en brique sur le graphe, branches parallèles comprises.

| Étape | Détail |
|---|---|
| Déclenchement | dans ce service : « Recherche enregistrée » et « Planifié ». Ailleurs : **indexer** (« Média prêt », dans la transaction qui marque le média indexé), **api** (lancement manuel, « Webhook »), **transcoder** (« Watch folder ») |
| Exécution | `WORKFLOW_CONCURRENCY` fils prennent chacun une étape prête (`FOR UPDATE SKIP LOCKED`), exécutent l'action avec les droits du propriétaire du workflow, puis valident en une transaction « action faite + étape terminée + briques suivantes prêtes » (une étape par brique et par job : jonction exécutée une fois) |
| Échec | transaction annulée, échec noté ; nouvel essai avec délai croissant pour une erreur passagère, échec définitif sinon (relance depuis la page Workflows) |
| Abandon | un job annulé arrête ses travaux en attente ou en cours, et les sous-workflows qu'il attendait |
| Alertes | lit Alertmanager et prévient les administrateurs ; prévient l'utilisateur dont le workflow ou le proxy a échoué ([observability.md](observability.md#alertes)) |

**Ne fait pas** : aucun traitement de fichier ; travaux média et envois Send to sont confiés au [transcoder](#transcoder).
Sans état local : plusieurs réplicas possibles. Les jobs terminés, leurs travaux et leurs fichiers sont purgés après
la durée choisie dans Paramètres → Suppression des jobs (30 jours par défaut).

---

### script-proxy

**Rôle** : seul passage vers l'extérieur des scripts de workflow « avec accès réseau » (brique Script). Leur conteneur
est placé sur un réseau interne sans sortie (`mam-script-egress` en Swarm, `mam_script-egress` en Compose) où seul ce
proxy est joignable ; il n'autorise que les hôtes d'API déclarés ou Internet selon la brique, jamais les services de
Theia, et journalise chaque connexion (`mam/script_proxy.py`).

---

### ingest

**Rôle** : **recevoir des flux vidéo en direct (SRT, et MXL si activé)** et les enregistrer dans la médiathèque.

| Point | Détail |
|---|---|
| Réception | un fil par source active : FFmpeg en mode *listener* sur un port de la plage `INGEST_PORT_MIN`–`INGEST_PORT_MAX` ; chiffrement obligatoire (phrase secrète) ; flux MPEG-TS enregistré **sans réencodage** dans `/ingest` (volume `mam_ingestwork`) |
| Proxy en direct | pendant la réception, proxy HLS H.264 lisible dans le navigateur (6 à 10 s de retard) : job confié au **transcoder**, qui suit le fichier en cours d'écriture dans un conteneur FFmpeg prioritaire (dans la limite des 12) et envoie les segments dans MinIO (`live/…`) |
| Fin d'enregistrement | émetteur déconnecté, durée maximale (`INGEST_MAX_DURATION_SECONDS`, 12 h), taille maximale si elle est fixée, ou espace disque sous `INGEST_MIN_FREE_BYTES` (arrêt propre) |
| Finalisation | fichier déposé dans MinIO ou sur un stockage SMB/NFS en écriture (non `ply`, droits `rw` constatés) sous un nom caché puis renommé ; asset créé dans le dossier cible, puis file `index`. Identifiant réservé dès le début : une finalisation relancée ne crée pas de doublon |
| MXL (bêta, activé par défaut par le script) | lecture de flux MXL en mémoire partagée du même serveur (racine des domaines montée sur `/mxl`, lecture seule) : GStreamer `mxlsrc` → H.264/AAC → FFmpeg, mêmes limites et finalisation que SRT ; fin aussi quand le flux ne produit plus rien (`MXL_STALL_SECONDS`). **Domaine actif** demandé par l'API (page MXL) et appliqué à chaque boucle, sans redémarrage ; domaine utilisé publié dans Redis (`mam:ingest:mxl`) avec les mesures en direct des flux (`mxl-info`, toutes les 5 s, `mam:ingest:mxl:flowinfo`) ; application auditée. Montage dont la source a disparu sur l'hôte : MXL signalé indisponible. Débit mesuré (index de tête entre deux relevés × taille d'un grain) et historique de 2 min ; lecture vidéo en direct d'un flux à la demande (« Regarder en direct » : GStreamer → H.264 288 lignes 12,5 i/s → HLS fMP4 dans `live/mxl-<session>/`, 2 au plus, arrêtée 30 s après le dernier spectateur ou au bout de 10 min ; `mam:mxl:live:*`). Enregistrements démarrés et arrêtés depuis la page MXL (source activée / désactivée). Image `media-mxl`, `docker-compose.mxl.yml` |
| Suivi | battement de cœur Redis (`mam:ingest:heartbeat`) ; l'interface affiche « Service d'enregistrement injoignable » s'il s'arrête ; capacités par protocole (`mam:ingest:capabilities` : MXL disponible ou raison) |

**Indépendance** : l'enregistrement n'utilise **pas** de place FFmpeg de transcodage. Une file de transcodage
saturée n'interrompt donc ni la réception ni l'enregistrement.

**Architecture** : couche à connecteurs (`mam/ingest/connectors.py`) : SRT (`srt.py`) et MXL (`mxl.py`) ; un
nouveau protocole s'ajoute sans toucher au cœur.

**Ressources** : au repos, aucun processus en plus avec MXL ; pendant un enregistrement MXL, l'encodage temps réel
H.264 demande plusieurs cœurs (`INGEST_CPUS` 4 et `INGEST_MEMORY` 2g par défaut avec MXL ; Full HD 50p : 4 à 8
cœurs). Domaine absent au démarrage (tmpfs vidé au redémarrage) : recréé vide, le service démarre quand même.

**Ne fait pas** : il ne transcode pas les enregistrements (le transcoder s'en charge ensuite, comme pour un
import) ; il n'écrit jamais dans le domaine MXL ; il ne lit pas de flux MXL d'un autre serveur (API « Fabrics » du
SDK non intégrée).

---

### storage-mounter

**Rôle** : **monter les partages SMB et NFS** déclarés dans le menu Stockage, et en surveiller l'état.

| Point | Détail |
|---|---|
| Boucle | toutes les 10 s, lit la configuration voulue en base et monte, remonte ou démonte sous `STORAGE_HOST_ROOT/<id>` ; les montages sont propagés (`rshared` → `rslave`) aux autres services |
| Options | construites à partir de champs validés : `nosuid,nodev,noexec`, `soft`, **lecture seule par défaut** ; aucune option libre |
| État | vérifie que le stockage répond (délai borné : un NAS tombé ne bloque rien) ; écrit l'état, l'espace libre et une erreur compréhensible (identifiants refusés, serveur injoignable, partage introuvable…) |
| Droits constatés | mesure les droits réels de l'UID 10001 (`rw`, `ro`, `wo`, `none`) avec un fichier témoin caché, à chaque montage puis toutes les heures |
| Identifiants SMB | reçus de l'API (`PUT /credentials/{id}`, jeton `MOUNTER_TOKEN`) et écrits dans son volume privé (`mountercreds`, fichier 0600) ; **jamais en base, dans les logs ni sur une ligne de commande** |
| Test | `POST /test` : monte le partage dans un dossier temporaire privé, vérifie la lecture (et l'écriture), puis démonte ; rien n'est enregistré |
| Robustesse | au démarrage, refait les montages hérités d'un conteneur précédent (sinon les accès se figent) ; remonte un montage figé |

**Privilèges** : seul service avec `CAP_SYS_ADMIN` et le profil AppArmor levé (il en a besoin pour `mount`).
Sans port publié, son API ne sert qu'aux identifiants et aux tests.

**Ne fait pas** : il ne lit ni n'indexe les fichiers (c'est l'indexer) et ne supprime jamais rien sur un
partage.

---

### guardian

**Rôle** : deux tâches légères, sur le worker en Swarm.

- **Guetteur** : interroge `http://api:8000/ready` toutes les 30 s ; après 5 minutes sans réponse, un message aux administrateurs, puis
  un seul au retour. Ses réglages sont gardés dans son volume (`/data/guardian.json`) : il prévient même manager éteint.
- **Intégrité des médias** (`mam/fixity.py`) : empreinte SHA-256 de chaque original, relue lentement (table `file_checks`). Lecture seule.

Réglages : Paramètres → Notifications (alertes) et Paramètres → Intégrité des médias. Détails :
[observability.md](observability.md).

**Ne fait pas** : il ne répare rien et ne copie rien. Arrêté lui-même (worker éteint), il ne peut prévenir personne.

---

### db-backup

**Rôle** (Swarm) : copie locale planifiée de la base, dans `/srv/DB_PGSQL/BACKUP` sur le nœud de la base, et restauration
demandée dans Paramètres → Sauvegardes de la base. Il lit la base par `pg_dump` et n'a accès à aucun stockage SMB/NFS : les
sauvegardes vers un stockage ou une destination partent du [transcoder](#transcoder).

En Compose, le transcoder fait aussi ce travail ; `db-backup-init` prépare seulement le dossier au démarrage, puis s'arrête.
Réglages, contenu et restauration : [installation, § 14](installation.md#14-sauvegarde-et-restauration).

---

## Infrastructure

### postgres

**Rôle** : **source de vérité** de Theia.

- Contenu : utilisateurs, sessions, tokens (hachés), groupes, droits, dossiers, assets, versions, métadonnées,
  dérivés et jobs (états, progression, erreurs), stockages, scans, sources d'ingest, envois Send to, journal
  d'audit, outbox de synchronisation.
- **PostgreSQL 18** (`postgres:18-alpine`, volume monté sur `/var/lib/postgresql`). Passage depuis la 16 :
  `scripts/upgrade-datastores.sh` ([déploiement](deployment.md)).
- Schéma géré par **Alembic** (`migrations/`), appliqué par l'API au démarrage.
- Table `rights_version` : version du cache des droits, incrémentée à chaque changement de droits.
- Volume `mam_pgdata`. C'est la donnée la plus critique : elle est sauvegardée ([installation, § 14](installation.md#14-sauvegarde-et-restauration)).
- Aucun port publié.

### postgres-replica

**Rôle** (Swarm avec au moins un worker) : seconde base PostgreSQL, qui recopie la première en continu (réplication
asynchrone).

- PostgreSQL en panne sur le manager : la réplique devient seule la base principale, et l'application s'y reconnecte.
- **Machine** du manager perdue ou en veille : pas de bascule automatique, la promotion est une décision humaine.
- Les deux bases sont pilotées par `deploy/postgres/ha.sh`. Pannes, commandes et retour :
  [déploiement, chapitre 9](deployment.md#9-réplique-sauvegarde-et-restauration).
- Ce n'est pas une sauvegarde : une suppression par erreur y est recopiée aussitôt.

### redis

**Rôle** : **coordination** entre les services. Ce n'est pas une base de données. Le service s'appelle `redis`
(adresse `REDIS_URL`), mais l'image est **Valkey 9** (`valkey/valkey:9-alpine`, licence BSD), qui parle le même
protocole ; Redis 7.4 (RSALv2/SSPL) a été remplacé. Valkey ne lit pas les données de Redis 7.4 : migration par
`scripts/upgrade-datastores.sh`.

| Clé | Usage |
|---|---|
| `mam:q:*` | files de tâches `index`, `derive`, `search` : tentatives limitées, reprise des tâches abandonnées, liste des échecs |
| `mam:dedup:*` | anti-doublon : une même tâche n'est pas mise deux fois en file |
| `mam:ffmpeg:slots` | places FFmpeg (12 au plus, tous workers confondus), avec bail renouvelé |
| `mam:lock:*`, `mam:ldap:sync:*`, `mam:retention:lock` | verrous (rattrapage, reconstruction de l'index, synchronisation AD/LDAP, purge) |
| `mam:alerts`, `mam:db-restore` | alertes déjà envoyées ; restauration de la base en cours |
| `mam:media:*` | jetons média (courts, hachés) |
| `mam:login:*` | compteurs d'échecs de connexion |
| `mam:rights:{compte}` | cache des droits par dossier d'un compte : une seule entrée par compte, réécrite à chaque recalcul (15 min au plus, 1 Mo au plus), valable pour la version de `rights_version` qu'elle porte |
| `mam:*:heartbeat` | battements de cœur d'ingest, de storage-mounter et de workflow |
| `mam:worker:{service}:{instance}` | battement de cœur de chaque instance d'indexer, de transcoder et de search-sync (toutes les 15 s, expire après 60 s, retiré à l'arrêt propre) : fils, fils occupés, heure de démarrage ; identifiant aléatoire, sans nom d'hôte. Lu par `GET /system/workers` (page Activité) |

- Persistance AOF (`appendonly yes`), sans éviction silencieuse (`noeviction`, `REDIS_MAXMEMORY`).
- Pas de sauvegarde nécessaire : en cas de perte, le rattrapage depuis PostgreSQL remet en file ce qui était en
  cours.

### minio

**Rôle** : **stockage objet compatible S3** des fichiers.

- Contenu : originaux importés (par l'interface ou l'ingest), vignettes, proxys, pivots, segments du proxy en
  direct. Les médias indexés en place restent sur leur stockage SMB/NFS ; seuls leurs dérivés vont dans MinIO.
- Bucket `S3_BUCKET` (défaut `media`), créé automatiquement par l'application.
- Jamais public : les fichiers sont servis **par l'API**, après contrôle des droits.
- Volume `mam_miniodata`, sauvegardé par `scripts/backup.sh --with-media`. Console d'administration sur 9001
  (boucle locale).

### elasticsearch

**Rôle** : **moteur de recherche** des médias (les logs sont dans Loki).

- Index des assets derrière l'alias `ES_INDEX_ALIAS`, avec mappings et analyseurs explicites (français, préfixe
  sur le titre et le nom de fichier, accents et casse ignorés ; ID de l'asset en égalité exacte).
- Alimenté uniquement par search-sync, interrogé uniquement par l'API, jamais directement par le navigateur.
- Reconstructible depuis PostgreSQL : pas de sauvegarde.
- ⚠ Seuils de disque : à 90 %, il n'alloue plus de nouveaux index ; à 95 %, il passe ses index **en lecture
  seule**. L'API se replie alors sur la recherche SQL et le signale.

### traefik

**Rôle** (Swarm, production) : entrée HTTPS. Il redirige HTTP vers HTTPS, porte le certificat et répartit les requêtes entre
les réplicas de l'API et Grafana.

- Délais longs (1 h) pour les dépôts volumineux ; journal d'accès dans Loki, métriques et date d'expiration du certificat dans
  Grafana. Tableau de bord derrière un mot de passe.
- Il lit le socket Docker en lecture seule pour découvrir les services. Certificat et accès par adresse IP :
  [déploiement, chapitre 10](deployment.md#10-supervision-logs-routage).

---

## Facultatifs

### Logs : Loki et Grafana Alloy

Fichier `docker-compose.logs.yml` (installé par défaut).

- **Alloy** : collecte les logs des conteneurs du projet (et d'eux seuls) par l'API Docker, en déduit les labels
  `service`, `level`, `stream`, `environment` (niveaux uniformes) et les métadonnées `trace_id`, `request_id`,
  `logger`, `event`, puis les envoie à Loki. Il tourne en root et lit le socket Docker en lecture seule.
- **Loki** : stocke les logs (volume `lokidata`), les supprime après `LOGS_RETENTION_DAYS` jours (compacteur) ; journal d'audit (`category="audit"`) après `AUDIT_RETENTION_DAYS` jours (90).
  Publié sur aucun port, sans compte ni secret : seuls Alloy et Grafana le joignent par le réseau interne.
- **Consultation** : dans Grafana (connexion obligatoire), tableau de bord « Theia — Logs » (filtres service,
  niveau, environnement, texte et période ; volume par niveau ; erreurs par service) et menu Explore (LogQL).

### Supervision : Grafana, Prometheus et compagnie

Fichier `docker-compose.monitoring.yml`.

| Service | Rôle |
|---|---|
| Prometheus | collecte les métriques `mam_*` des services et celles des exporters ; règles d'alerte |
| Alertmanager | regroupe les alertes, affichées dans Grafana ; Theia les y lit pour prévenir les administrateurs (Paramètres → Notifications) |
| cAdvisor | CPU, mémoire, réseau et OOM de chaque conteneur, conteneurs FFmpeg compris |
| node-exporter | CPU, mémoire et disques de l'hôte |
| exporters Redis, Elasticsearch, PostgreSQL | état des dépendances (comptes de lecture seule) |
| Jaeger | traces OpenTelemetry (échantillonnage `OTEL_SAMPLE_RATIO`) |
| Grafana | 12 tableaux de bord provisionnés (vue d'ensemble, FFmpeg, files, indexation, ingest, stockages, médiathèque, logs, traces et graphe des services…), liens vers les logs et les traces ; annotations « Alertes Theia » désactivées par défaut (bouton en haut de chaque tableau) ; port 3000 |
| observability-setup | job ponctuel : crée les comptes de supervision dans Elasticsearch et PostgreSQL |

### Services d'essai

Jamais démarrés en production : `samba-test` et `nfs-test` (partages SMB et NFS d'essai), `mxl-demo-generator` (flux MXL de
démonstration, [installation, § 10 bis](installation.md#10-bis-ingest-mxl-activé-par-défaut-bêta)).

---

## Parcours d'un média de bout en bout

**Import par l'interface** :

1. **api** : contrôle du droit de dépôt sur le dossier, fichier envoyé dans **MinIO**, asset `pending` dans
   **PostgreSQL**, tâche dans la file `index` (**Redis**) et ligne outbox.
2. **search-sync** : l'asset apparaît dans la recherche (**Elasticsearch**).
3. **indexer** : ffprobe, métadonnées et durée enregistrées, asset `indexed` ; tâches vignette, proxy (et pivot)
   dans la file `derive`.
4. **transcoder** : pour chaque dérivé, il obtient une place et délègue à **ffmpeg-launcher**, qui crée un
   **conteneur FFmpeg**, le supprime à la fin, puis le dérivé est rangé dans MinIO. État et progression sont
   visibles dans la page Jobs.
5. **api** : la fiche affiche la vignette et lit le proxy H.264, servis après contrôle des droits.

**Fichier copié sur un NAS surveillé** : **storage-mounter** maintient le montage ; **indexer** détecte le
fichier, attend la fin de la copie, crée l'asset sans doublon. La suite est identique (étapes 2 à 5), et
l'original reste sur le NAS.

**Flux SRT** : **ingest** reçoit et enregistre (proxy en direct pendant la réception), dépose le fichier, crée
l'asset, puis étapes 2 à 5.

**Send to** : depuis la fiche (**api**), l'envoi est confié au **transcoder**. Il copie l'original dans le
dossier temporaire du stockage `ply`, contrôle, transcode si nécessaire dans un **conteneur FFmpeg/bmx**,
contrôle le résultat, publie par renommage atomique et vérifie le fichier à destination.

**Workflow** : le job créé par son déclencheur est avancé par **workflow** ; les briques qui traitent un fichier passent par le
**transcoder** et un **conteneur FFmpeg**, puis **workflow** passe à la brique suivante.
